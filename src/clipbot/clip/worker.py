"""ClipWorker: raw window → ASR → frames → judge (budget-guarded) → post-validate → render → store."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from pathlib import Path

from ..gpu import pick_asr
from ..logs import event
from ..store import Store, atomic_write_json, local_dt
from .asr import AsrPool, all_words
from .frames import sample_frames
from .judge import (BudgetGuard, JudgeError, JudgeInput, RateLimited, Refused, make_judge, stratified_chat,
                    truncate_fields)
from .methods import clip_len, method_of

log = logging.getLogger(__name__)


def platform_of(video_id) -> str:
    """Source platform from a session/cache key: kick-<id>, twitch-<stream id> / twitch-v<vod id>, else YouTube."""
    v = str(video_id)
    if v.startswith("kick-"):
        return "kick"
    if v.startswith("twitch-"):
        return "twitch"
    return "youtube"


def overlapping(spans: list[tuple[float, float, str]], f0: float, f1: float, min_overlap: float) -> str | None:
    """id of an accepted span sharing >= min_overlap seconds with [f0, f1], else None. Back-to-back clips
    (continuations) and short overlaps are kept."""
    return next((cid for a, b, cid in spans if min(b, f1) - max(a, f0) >= min_overlap), None)


class SharedResources:
    """Process-wide resources for concurrent live sessions (`clipbot watch`): one ASR pool (one Whisper
    model in VRAM; GPU work serializes anyway) and one judge BudgetGuard, so max_calls_per_hour /
    max_usd_per_day cap all streams together and a subscription rate limit pauses every session."""

    def __init__(self, s):
        self.s = s
        self.budget = BudgetGuard(s.judge)  # live: wall clock
        self._asr: AsrPool | None = None
        self._lock = asyncio.Lock()

    async def asr(self) -> AsrPool:
        async with self._lock:
            if self._asr is None:
                model, device, ct = pick_asr(self.s.asr.model, self.s.asr.device, self.s.asr.compute_type)
                self._asr = AsrPool(model, device, ct, self.s.n_workers)
                event(log, f"shared ASR {self._asr.desc}, judge backend {self.s.judge.backend}, budget "
                           f"{self.s.judge.max_calls_per_hour} calls/h across all streams", console=True)
            return self._asr

    def close(self) -> None:
        if self._asr:
            self._asr.close()
            self._asr = None


class ClipWorker:
    def __init__(self, sess):
        self.sess = sess
        self.s = sess.s
        self.asr: AsrPool | None = None
        self.method = method_of(self.s)  # clip method (clip/methods.py): judge prompt, decision, post-validation
        self.judge = make_judge(self.s.judge, sess.store.raw_dir / "_judge_tmp",
                                None if self.method.name == "moment" else self.method)
        clk = getattr(sess, "clock", None)  # replay: content clock; live: wall clock
        self.shared: SharedResources | None = getattr(sess, "shared", None)
        self.budget = (self.shared.budget if self.shared else
                       BudgetGuard(self.s.judge, clock=clk.now if clk else time.time))
        self.recent_titles: list[str] = []
        self.accepted_spans: list[tuple[float, float, str]] = []  # (start_utc, end_utc, candidate_id)
        self.render_enabled = sess.render_enabled

    async def start(self) -> None:
        if self.shared:
            self.asr = await self.shared.asr()
            return
        model, device, ct = pick_asr(self.s.asr.model, self.s.asr.device, self.s.asr.compute_type)
        self.asr = AsrPool(model, device, ct, self.s.n_workers)
        event(log, f"clip workers: {self.s.n_workers}, ASR {self.asr.desc}, judge backend {self.s.judge.backend}",
              console=True)

    async def close(self) -> None:
        if self.asr and not self.shared:  # the shared pool is closed by its owner
            self.asr.close()

    # ------------------------------------------------------------------ input
    def build_input(self, job, asr: dict, frames) -> JudgeInput:
        sess, c = self.sess, job.cand
        w0, w1 = c.window_start_utc, c.window_end_utc
        L = w1 - w0
        lag = float(c.features_snapshot.get("lag_s", sess.s.detect.reaction_prior_s))
        msgs = [(e.ts_utc - lag - w0, e.text) for e in sess.chat_between(w0 + lag, w1 + lag) if e.text.strip()]
        chat = [f"[t={t:.0f}s] {x[:200]}" for t, x in stratified_chat(msgs, self.s.judge.max_chat_msgs)]
        n_auth = [int(v) for v in sess.chat.shifted("n_authors", w0, w1, lag)]
        loud = [(-96.0 if math.isnan(v) else float(v)) for v in sess.audio.loud.range(math.floor(w0), math.floor(w1))]
        tr = [f"[t={g['start']:.1f}s] {g['text']}" for g in asr.get("segments", [])]
        return JudgeInput(
            candidate_id=c.id, channel=sess.channel, stream_title=sess.title, window_len_s=round(L, 2),
            trigger_s=round(c.peak_utc - w0, 1), onset_s=round(c.onset_utc - w0, 1), transcript_lines=tr,
            chat_lines=chat, n_authors=n_auth, loud=loud, recent_titles=self.recent_titles[-self.s.judge.recent_titles:],
            min_len_s=self.s.judge.min_len_s, max_len_s=self.s.judge.max_len_s, frames=frames)

    # ------------------------------------------------------------------ main
    async def process(self, job) -> dict:
        s, sess, c = self.s, self.sess, job.cand
        t_start = time.time()
        L = c.window_end_utc - c.window_start_utc
        ft0 = c.window_start_utc - job.raw_start_utc + job.raw_video_offset
        tm = job.timings
        t = time.time()
        asr = await self._window_asr(job, ft0, L)
        tm["asr_s"] = round(time.time() - t, 2)
        t = time.time()
        frames = await sample_frames(job.raw_path, ft0, L, s.judge.n_frames, s.judge.frame_width, s.judge.frame_quality)
        tm["frames_s"] = round(time.time() - t, 2)
        build = self.method.build_input or ClipWorker.build_input
        inp = build(self, job, asr, frames)
        return await self.judge_and_render(job, inp, asr, t_start)

    async def _window_asr(self, job, ft0: float, L: float) -> dict:
        """The window's transcript. A finder that already transcribes the stream (rounds) hands over its lines,
        and only the window's tail it hasn't reached yet is transcribed here; otherwise the whole window."""
        c = job.cand
        get = getattr(getattr(self.sess, "detector", None), "transcript_for", None)
        got = get(c.window_start_utc, c.window_end_utc) if get else None
        if got is None:
            return await self.asr.transcribe(job.raw_path, ft0, L)
        asr, done = got
        off = done - c.window_start_utc
        if L - off > 0.5:
            tail = await self.asr.transcribe(job.raw_path, ft0 + off, L - off)
            for g in tail.get("segments", []):
                if g["start"] < 0.3 and asr["segments"] and g["end"] <= 1.0:
                    continue  # a word the finder already has, cut at the seam
                asr["segments"].append({**g, "start": round(g["start"] + off, 3), "end": round(g["end"] + off, 3),
                                        "words": [{**w, "start": round(w["start"] + off, 3),
                                                   "end": round(w["end"] + off, 3)} for w in g.get("words", [])]})
            asr["language"] = tail.get("language")
            asr["model"] = tail.get("model")
        job.timings["asr_reused_s"] = round(off, 1)
        return asr

    async def judge_and_render(self, job, inp: JudgeInput, asr: dict, t_start: float | None = None,
                               base_path: Path | None = None) -> dict:
        """Budget check → judge → post-validate → render → sidecar. Shared by the live/replay worker and
        `clipbot render --judge`. `base_path` re-renders onto existing clip paths."""
        s, sess, c = self.s, self.sess, job.cand
        t_start = t_start or time.time()
        L = c.window_end_utc - c.window_start_utc
        tm = job.timings
        base = {"asr_language": asr.get("language"), "transcript_words": len(all_words(asr))}

        blocked = self.budget.check()
        if blocked:
            self._save_pending(job, inp, asr, blocked)
            return {**base, "status": blocked, "note": "judge budget/limit; raw window kept for `clipbot render --judge`"}
        t = time.time()
        try:
            res = await self.judge.decide(inp)
        except RateLimited as e:
            self.budget.rate_limited(e.resets_at)
            self._save_pending(job, inp, asr, "deferred:rate_limited")
            event(log, f"judge rate-limited until {e.resets_at}: deferring", console=True, level=logging.WARNING)
            return {**base, "status": "deferred:rate_limited", "note": str(e)}
        except Refused as e:
            self.budget.record_call(0.0)
            return {**base, "status": "rejected:refusal", "note": str(e)}
        except JudgeError as e:
            tm["judge_s"] = round(time.time() - t, 2)
            return {**base, "status": "rejected:judge_error", "note": str(e)}
        tm["judge_s"] = round(time.time() - t, 2)
        self.budget.record_call(res.cost_usd)
        dec = truncate_fields(res.decision)
        fin = self.method.post_validate(dec, L, all_words(asr), s.judge, asr.get("segments"))
        judge_rec = {**dec.model_dump(), "method": self.method.name, "model": res.model, "usage": res.usage, "cost_usd": res.cost_usd,
                     "notional_cost_usd": res.notional_cost_usd, "attempts": res.attempts,
                     "duration_s": round(res.duration_s, 2), "final": fin.__dict__}
        rec = {**base, "judge": judge_rec, "cost_usd": res.cost_usd,
               "final_start_utc": c.window_start_utc + fin.start_s, "final_end_utc": c.window_start_utc + fin.end_s,
               "vod_t": None}
        if getattr(sess, "replay_info", None):
            rec["vod_t"] = c.window_start_utc + fin.start_s - sess.replay_info["start_utc"]
        ts = local_dt(c.peak_utc).strftime("%H:%M:%S")
        if not fin.accept:
            if self._is_near_miss(dec, rec):
                return await self._render_near_miss(job, dec, fin, asr, rec, res, ts, t_start)
            tm["worker_s"] = round(time.time() - t_start, 2)
            event(log, f"[{sess.channel.lstrip('@')} {ts}] {c.id} S={c.score_max:.1f} → REJECT {dec.score}/10 "
                       f"({fin.reason}) \"{dec.title}\" judge {res.duration_s:.0f}s", console=True)
            return {**rec, "status": "rejected:judge", "note": fin.reason, "console_logged": True}
        # parallel workers can't see each other's titles in `recent_titles`: catch the same moment by time.
        # Check + register happen with no await in between, so concurrent accepts can't both pass.
        f0, f1 = rec["final_start_utc"], rec["final_end_utc"]
        dup = overlapping(self.accepted_spans, f0, f1, s.judge.dedupe_min_overlap_s)
        if dup:
            tm["worker_s"] = round(time.time() - t_start, 2)
            event(log, f"[{sess.channel.lstrip('@')} {ts}] {c.id} S={c.score_max:.1f} → DUPLICATE of {dup} "
                       f"{dec.score}/10 \"{dec.title}\"", console=True)
            return {**rec, "status": "rejected:duplicate", "note": f"overlaps accepted {dup}", "console_logged": True}
        self.accepted_spans.append((f0, f1, c.id))
        layout = s.render.layout
        if layout != "auto" and dec.layout != layout:
            dec = dec.model_copy(update={"layout": layout})
            judge_rec["layout_suggested"] = judge_rec["layout"]
            judge_rec["layout"] = layout
        self.recent_titles.append(dec.title)
        self._save_pending(job, inp, asr, "accepted", suffix="job", judge=judge_rec)
        if self.render_enabled:
            from .render import render_clip

            t = time.time()
            out = await render_clip(sess, job, dec, fin, asr, base_path)
            tm["render_s"] = round(time.time() - t, 2)
            rec.update(out)
        tm["worker_s"] = round(time.time() - t_start, 2)
        rec["latency"] = self._latency(job)
        if rec.get("sidecar_path"):
            self._finish_sidecar(rec, job, dec, fin, asr)
            if s.queue.auto_queue and base_path is None and self._main_output():
                await self._enqueue(Path(rec["clip_path"]), "cleared the bar (auto-approved)")
        ready = rec["latency"].get("total_from_peak_s")
        event(log, f"[{sess.channel.lstrip('@')} {ts}] {c.id} S={c.score_max:.1f} → ACCEPT {dec.score}/10 "
                   f"\"{dec.title}\" {clip_len(fin):.1f}s"
                   + (f" ready in {ready:.0f}s" if ready is not None and sess.mode == 'live' else "")
                   + f" (${res.cost_usd:.2f})", console=True)
        return {**rec, "status": "accepted", "console_logged": True}

    # ------------------------------------------------------------------ post queue hand-off

    def _main_output(self) -> bool:
        """Only clips rendered into the configured output dir go to the post queue (not eval runs or `--out`)."""
        try:
            return Path(self.sess.store.out_root).resolve() == self.s.resolve(self.s.output_dir).resolve()
        except (AttributeError, OSError):
            return False

    def _is_near_miss(self, dec, rec: dict) -> bool:
        lo = self.s.queue.review_min_score
        if lo is None or not self.render_enabled or dec.duplicate_of_recent or dec.gambling or not self._main_output():
            return False
        if not lo <= dec.score < self.s.judge.min_score:
            return False
        return not overlapping(self.accepted_spans, rec["final_start_utc"], rec["final_end_utc"],
                               self.s.judge.dedupe_min_overlap_s)

    async def _render_near_miss(self, job, dec, fin, asr, rec: dict, res, ts: str, t_start: float) -> dict:
        """Render a clip that scored just under the bar into review_dir, for the user to rate (a 👍 queues it)."""
        from .render import render_clip

        s, sess, c, tm = self.s, self.sess, job.cand, job.timings
        layout = s.render.layout
        if layout != "auto" and dec.layout != layout:
            dec = dec.model_copy(update={"layout": layout})
        review = Store(s.resolve(s.queue.review_dir), sess.channel, sess.video_id, sess.session_start_utc)
        t = time.time()
        rec.update(await render_clip(sess, job, dec, fin, asr, review.clip_base(c.peak_utc, dec.title)))
        tm["render_s"] = round(time.time() - t, 2)
        tm["worker_s"] = round(time.time() - t_start, 2)
        rec["latency"] = self._latency(job)
        self._finish_sidecar(rec, job, dec, fin, asr)
        event(log, f"[{sess.channel.lstrip('@')} {ts}] {c.id} S={c.score_max:.1f} → NEAR MISS {dec.score}/10 "
                   f"\"{dec.title}\" → {s.queue.review_dir}/ for review (${res.cost_usd:.2f})", console=True)
        return {**rec, "status": "near_miss", "note": f"score {dec.score} < {s.judge.min_score}; rendered for review",
                "console_logged": True}

    async def _enqueue(self, clip: Path, origin: str) -> None:
        from ..post_queue import enqueue

        try:
            # live clips (campaign or not) and non-campaign replays: the live queue, posted at once;
            # campaign clips cut from a VOD: the main queue's nightly peak-hour runs (post_queue.queue_for)
            it = await asyncio.to_thread(enqueue, clip, approved=True, origin=origin, queue=None,
                                         live=self.sess.mode == "live")
            if it:
                event(log, f"  post queue #{it['id']} ({it['queue']}) [{it['campaign'] or 'no campaign'}]: {it['title']}",
                      console=True)
        except Exception as e:  # noqa: BLE001 — the clip is rendered; queueing can be redone by hand
            event(log, f"  post queue failed for {clip.name}: {e}  (queue it with scripts/post_queue.py add)",
                  console=True, level=logging.WARNING)

    def _latency(self, job) -> dict:
        c, tm = job.cand, job.timings
        lat = {"judge_s": tm.get("judge_s"), "render_s": tm.get("render_s"), "worker_s": tm.get("worker_s")}
        if self.sess.mode == "live":
            emitted = c.features_snapshot.get("emitted_at_utc")
            lat["trigger_s"] = round(emitted - c.peak_utc, 2) if emitted else None
            lat["ready_s"] = round((job.ready_wall or 0) - job.emitted_wall, 2)
            lat["total_from_peak_s"] = round(time.time() - c.peak_utc, 2)
        return lat

    def _finish_sidecar(self, rec, job, dec, fin, asr) -> None:
        c, sess = job.cand, self.sess
        vid = sess.video_id
        t_link = int(rec["vod_t"]) if rec.get("vod_t") is not None else None
        link_fn = getattr(sess, "stream_link", None)  # set by non-YouTube live sessions (Kick, Twitch)
        platform = platform_of(vid)
        if callable(link_fn):
            url = link_fn(rec)
        elif platform == "kick":  # Kick clip re-rendered later: no live session to ask
            url = f"https://kick.com/{str(sess.channel).lstrip('@')}"
        elif platform == "twitch":
            from ..twitch import channel_url, twitch_vod_id, vod_url

            tv = twitch_vod_id(str(vid))  # replay of a VOD (twitch-v<id>) → VOD at t; live re-render → channel
            url = vod_url(tv, t_link) if tv else channel_url(str(sess.channel).lstrip("@"))
        else:
            url = f"https://youtu.be/{vid}?t={t_link}" if t_link is not None else f"https://youtu.be/{vid}"
        side = {
            "candidate_id": c.id, "video_id": vid, "platform": platform,
            "stream_url_at_t": url,
            "onset_utc": c.onset_utc, "peak_utc": c.peak_utc, "window": [c.window_start_utc, c.window_end_utc],
            "final_start_utc": rec["final_start_utc"], "final_end_utc": rec["final_end_utc"],
            "duration": round(clip_len(fin), 3), "score_max": c.score_max, "method": rec["judge"].get("method", "moment"),
            "judge": rec["judge"], "transcript_words": rec.get("final_words", []), "latency": rec["latency"],
            "render": rec.get("render", {}), "features": c.features_snapshot,
            "mode": sess.mode,  # "live" or a replay: picks the post queue for near misses rated later
        }
        atomic_write_json(Path(rec["sidecar_path"]), side)

    def _save_pending(self, job, inp: JudgeInput, asr: dict, status: str, suffix: str = "pending",
                      judge: dict | None = None) -> None:
        """Everything `clipbot render [--judge]` needs later (the raw window is kept alongside).
        <cid>.pending.json for budget/rate-limited candidates, <cid>.job.json for accepted ones."""
        c = job.cand
        p = self.sess.store.raw_dir / f"{c.id}.{suffix}.json"
        atomic_write_json(p, {
            "judge": judge,
            "status": status, "candidate": c.to_dict(), "raw_path": str(job.raw_path),
            "raw_start_utc": job.raw_start_utc, "raw_video_offset": job.raw_video_offset,
            "judge_input": inp.to_json(), "asr": asr, "channel": self.sess.channel, "title": self.sess.title,
            "video_id": self.sess.video_id, "store_dir": str(self.sess.store.dir), "method": self.method.name,
            "replay_start_utc": (getattr(self.sess, "replay_info", None) or {}).get("start_utc"),
        })
