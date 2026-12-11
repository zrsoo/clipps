"""RoundFinder: the `rounds` clip method's finder (docs/clip-methods.md).

Keeps a rolling transcript of the stream (the ring buffer, transcribed in ~30 s chunks) and looks for the
edges of customer rounds in a store roleplay: her "next!" (a round just ended) or a greeting ("welcome to…",
"hi, welcome") far enough from the previous edge. Each round, from the previous edge to this one plus margins,
becomes one candidate window; the judge finds the exact round inside it and picks what to keep. A stretch with
no edge for rounds.max_round_s is emitted anyway (the judge rejects it unless it holds a whole round).

Same interface as Detector (lag calibration for the judge's chat lines, `candidates`, `summary()`); its
candidates come from `pump()`, which the clip runner awaits every tick (transcription is async)."""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from ..ingest.ringbuffer import GapError
from ..logs import event
from ..store import local_dt
from .scorer import Candidate
from .session import Detector

log = logging.getLogger(__name__)


_PUNCT_END = re.compile(r"[.!?]$")
_NEXT_TAIL = {"customer", "person", "please", "in", "up"}
_GREET = {"hello", "hi", "hey", "hiya", "welcome"}
_NEXT_AFTER = {"is", "the", "be", "comes", "come", "what's", "whats", "who's", "whos", "you're", "youre", "i'm", "im",
               "go", "goes", "was", "are", "a", "up", "my", "your", "our", "his", "her", "their", "be", "you", "were"}


def _norm(w: str) -> str:
    return re.sub(r"[^\w']", "", w.lower())


def find_edges(segs: list[dict], end_re: re.Pattern, start_re: re.Pattern) -> list[tuple[float, str]]:
    """Round edges in transcript segments (content-time words): her standalone "next" (a round ended; edge at
    the word's end) and greetings ("hi, welcome", "welcome to…"; edge 2 s before). Works on words, not on
    segments: Whisper often merges "…take his pie. Next. Hello?" into one run-on segment without punctuation,
    so a standalone "next" is one with a sentence break or a pause on both sides."""
    words = [w for g in segs for w in g.get("words", [])]
    out: list[tuple[float, str]] = []
    for i, w in enumerate(words):
        raw = w["word"].strip()
        if _norm(raw) != "next":
            continue
        prev = words[i - 1] if i else None
        nxt = words[i + 1] if i + 1 < len(words) else None
        # a stop after it: punctuation, a pause, a stretched word (Whisper folds the silence after it into the
        # word: "anniversary next(1.8 s) hello"), or the next customer's greeting right after
        stop = (bool(_PUNCT_END.search(raw)) or nxt is None or nxt["start"] - w["end"] >= 0.8
                or w["end"] - w["start"] >= 0.9 or _norm(nxt["word"]) in _GREET)
        after = stop or nxt["start"] - w["end"] >= 0.35 or _norm(nxt["word"]) in _NEXT_TAIL
        # Whisper's word times often leave no gap before it ("…his pie next [pause] hello"): a clear stop after
        # "next" is enough, unless the word before makes it part of a sentence ("green is next.", "you're next")
        before = (prev is None or bool(_PUNCT_END.search(prev["word"].strip().rstrip('"')))
                  or w["start"] - prev["end"] >= 0.25 or (stop and _norm(prev["word"]) not in _NEXT_AFTER))
        if before and after:
            out.append((w["end"], "next"))
    if not words:  # no word timings: whole-segment matches only
        for g in segs:
            txt = g["text"].strip()
            if end_re.match(txt):
                out.append((g["end"], "next"))
            elif start_re.search(txt):
                out.append((g["start"] - 2.0, "greeting"))
        return sorted(out)
    # greetings: match the joined words, then map the match back to its first word's start
    text, starts = "", []
    for w in words:
        starts.append((len(text), w["start"]))
        text += w["word"].lower() if text else w["word"].lower().lstrip()
    for m in start_re.finditer(text):
        t = next((st for off, st in reversed(starts) if off <= m.start()), words[0]["start"])
        if not any(abs(t - x) < 5 for x, k in out if k == "greeting"):
            out.append((t - 2.0, "greeting"))
    return sorted(out)


class RoundFinder(Detector):
    def __init__(self, sess, replay: bool, ingest_latency_s: float = 0.0):
        super().__init__(sess, replay, ingest_latency_s)
        self.cfg = sess.s.rounds
        self.replay = replay
        self.end_re = re.compile(self.cfg.end_re, re.I)
        self.start_re = re.compile(self.cfg.start_re, re.I)
        self.transcript: list[dict] = []  # {start, end, text}, content UTC
        self.asr_done = sess.session_start_utc  # transcript is complete up to here
        self.last_edge: float | None = None
        self.edges: list[tuple[float, str]] = []
        self._task: asyncio.Task | None = None
        self._found: list[Candidate] = []
        self._own_asr = None
        self.chunks = 0
        self.first_t0: float | None = None  # content time the transcript starts at
        self.skipped: list[tuple[float, float]] = []  # spans never transcribed (no audio, or ASR failed twice)

    # Detector.tick → lag only; candidates come from pump()
    def tick(self, now: float) -> list[Candidate]:
        sess = self.sess
        self.lag.maybe_refine(now, sess.chat, sess.audio, self.ingest_latency_s)
        return []

    async def pump(self, now: float) -> list[Candidate]:
        """Transcribe the next chunk when one is ready (inline in replay, so a fast replay waits for it; in the
        background live, so the ticker never stalls) and return the rounds found since the last call."""
        head = self.sess.ring.head_utc
        if head is not None and head - self.asr_done >= self.cfg.asr_chunk_s:
            if self.replay:
                await self._step(head)
            elif self._task is None or self._task.done():
                if self._task is not None and not self._task.cancelled() and self._task.exception():
                    log.error("round finder chunk failed: %r", self._task.exception())
                self._task = asyncio.create_task(self._step(head))
        out, self._found = self._found, []
        return out

    async def _asr(self):
        w = getattr(getattr(self.sess, "runner", None), "worker", None)
        if w is not None and w.asr is not None:
            return w.asr
        shared = getattr(self.sess, "shared", None)
        if shared is not None:  # live: the watcher's one ASR model
            return await shared.asr()
        if self._own_asr is None:  # judge off (--no-judge): no worker, so no shared pool
            from ..clip.asr import AsrPool
            from ..gpu import pick_asr

            s = self.sess.s
            self._own_asr = AsrPool(*pick_asr(s.asr.model, s.asr.device, s.asr.compute_type), 1)
        return self._own_asr

    async def _step(self, head: float) -> None:
        cfg, ring = self.cfg, self.sess.ring
        t0 = max(self.asr_done - cfg.asr_overlap_s, ring.tail_utc or self.asr_done)
        t1 = head
        path = Path(self.sess.store.raw_dir) / f"_asr_{int(t0 * 1000)}.mp4"
        try:
            res = ring.cut(t0, t1, path)
        except GapError as e:
            log.info("round finder: no audio for [%.0f, %.0f]: %s", t0, t1, e)
            self._skip(t0, t1 - cfg.asr_tail_s)
            return
        try:
            asr = None
            for attempt in (1, 2):
                try:
                    asr = await (await self._asr()).transcribe(res.path, res.file_time(t0), t1 - t0)
                    break
                except Exception as e:  # noqa: BLE001 — 2026-12-11: a CUDA OOM here ended a whole replay
                    event(log, f"round finder: transcribing [{t0:.0f}, {t1:.0f}] failed (try {attempt}/2): {e!r}",
                          console=True, level=logging.ERROR)
                    await asyncio.sleep(3.0)
        finally:
            Path(res.path).unlink(missing_ok=True)
        if asr is None:  # move on: this stretch stays untranscribed (its round falls back to its own ASR)
            self._skip(t0, t1 - cfg.asr_tail_s)
            return
        self.chunks += 1
        if self.first_t0 is None:
            self.first_t0 = t0
        kept, straddle = [], None
        for g in asr.get("segments", []):
            a, b = t0 + g["start"], t0 + g["end"]
            if a < self.asr_done - 0.3:
                continue  # already in the transcript (the overlap)
            if b > t1 - cfg.asr_tail_s:
                straddle = a  # may be cut at the chunk's end: wait for the next chunk
                break
            kept.append({"start": a, "end": b, "text": g["text"],
                         "words": [{**w, "start": t0 + w["start"], "end": t0 + w["end"]} for w in g.get("words", [])]})
        self.transcript += kept
        if kept:
            self.asr_done = kept[-1]["end"]
        elif straddle is not None:
            self.asr_done = max(self.asr_done, straddle - 0.3)
        else:
            self.asr_done = max(self.asr_done, t1 - cfg.asr_tail_s)
        for t, kind in find_edges(kept, self.end_re, self.start_re):
            self._edge(t, kind)
        ref = self.last_edge if self.last_edge is not None else self.sess.session_start_utc
        if self.asr_done - ref > cfg.max_round_s:
            self._emit(ref, self.asr_done, "timeout")
            self.last_edge = self.asr_done
        if ring.tail_utc is not None and len(self.transcript) > 400:  # keep what the buffer still holds
            keep = ring.tail_utc - 60.0
            self.transcript = [g for g in self.transcript if g["end"] >= keep]

    def _skip(self, a: float, b: float) -> None:
        if b > a:
            self.skipped.append((a, b))
        self.asr_done = max(self.asr_done, b)

    def transcript_for(self, w0: float, w1: float) -> tuple[dict, float] | None:
        """The window [w0, w1] of the rolling transcript, window-relative, in transcribe_file's format, and the
        content time it's complete up to (the worker transcribes only the rest). None when the transcript
        doesn't cover the window's start or skipped part of it: the worker then transcribes the whole window."""
        done = min(self.asr_done, w1)
        if self.first_t0 is None or self.first_t0 > w0 + 1.0 or done <= w0:
            return None
        if any(a < done and b > w0 for a, b in self.skipped):
            return None
        segs = []
        for g in self.transcript:
            if g["end"] <= w0 or g["start"] >= done:
                continue
            words = [{**w, "start": round(w["start"] - w0, 3), "end": round(w["end"] - w0, 3)}
                     for w in g.get("words", []) if w["start"] >= w0 - 0.05 and w["end"] <= done + 0.05]
            if not words:
                continue
            segs.append({"start": max(0.0, round(g["start"] - w0, 3)), "end": round(min(g["end"], done) - w0, 3),
                         "text": "".join(w["word"] for w in words).strip(), "words": words})
        return {"language": None, "segments": segs, "model": None, "source": "round_finder"}, done

    def _edge(self, t: float, kind: str) -> None:
        self.edges.append((t, kind))
        prev = self.last_edge
        if prev is None:  # first edge: the round before it may have started before we joined
            if kind == "next":
                self._emit(max(self.sess.session_start_utc, t - self.cfg.max_round_s), t, kind)
            self.last_edge = t
            return
        if t - prev < self.cfg.min_round_s:  # "next" then the greeting a few seconds later: one edge
            if kind == "greeting":
                self.last_edge = max(prev, t)
            return
        self._emit(prev, t, kind)
        self.last_edge = t

    def _emit(self, r0: float, r1: float, kind: str) -> None:
        sess, cfg, s = self.sess, self.cfg, self.sess.s
        ws = max(sess.session_start_utc, r0 - cfg.pre_s, (sess.ring.tail_utc or 0.0) + 0.5)
        we = r1 + cfg.post_s
        if we - ws > cfg.max_window_s:
            ws = we - cfg.max_window_s
        c = Candidate(id=f"{sess.video_id}_{int(r1)}", video_id=str(sess.video_id), onset_utc=r0, peak_utc=r1,
                      score_max=0.0, window_start_utc=ws, window_end_utc=we, ready_utc=we + s.detect.ready_margin_s,
                      features_snapshot={"edge_kind": kind, "lag_s": round(self.lag.lag_s, 2),
                                         "emitted_at_utc": self.asr_done, "round_s": round(r1 - r0, 1)})
        self.candidates.append(c)
        self._found.append(c)
        ts = local_dt(r1).strftime("%H:%M:%S")
        event(log, f"[{str(sess.channel).lstrip('@')} {ts}] round#{len(self.candidates)} ({kind}) "
                   f"{(r1 - r0) / 60:.1f} min, window={we - ws:.0f}s", console=True, candidate=c.to_dict())

    def summary(self) -> dict:
        d = super().summary()
        d.update(rounds_chunks=self.chunks, rounds_edges=len(self.edges),
                 transcript_segments=len(self.transcript))
        return d
