"""Clip methods (docs/clip-methods.md): how a stream gets cut into clips.

A method bundles:
- `defaults`: settings overrides applied to every session that runs it (config.settings_for);
- the finder the stream session gets (`attach_finder`): what emits candidate windows;
- the judge's system prompt, decision model and input type;
- `post_validate`: decision → Finalized (accept/reason + the segments to keep, window-relative).
Rendering, the post-queue hand-off and sidecars are shared by every method."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from ..config import PROMPTS_DIR, JudgeCfg
from .judge import (Category, ClipDecision, Finalized, JudgeInput, Layout, post_validate, stratified_chat)


# ----------------------------------------------------------------------------- rounds: decision + input

class Seg(BaseModel):
    start_s: float = Field(description="seconds relative to window start")
    end_s: float


class RoundDecision(BaseModel):
    clip_worthy: bool
    score: int = Field(description="0-10; 7+ means post it")
    category: Category
    round_start_s: float = Field(description="where the customer's round begins (greeting), relative to window start")
    round_end_s: float = Field(description="where it ends (goodbye / her 'next')")
    peak_s: float = Field(description="the funniest instant")
    segments: list[Seg] = Field(description="the parts of the round to keep, in chronological order, inside the round")
    cold_open: list[Seg] = Field(default_factory=list,
                                 description="0 or 1 short segment (1.5-5 s): the funniest line, played first as the hook")
    title: str = Field(description="<= 70 chars posting title in meme lingo, names the streamer, no hashtags, no clickbait lies")
    hashtags: list[str] = Field(default_factory=list,
                                description="2-3 lowercase hashtags: the streamer's fan tag first, then 1-2 for what happens; "
                                            "no generic tags (#fyp, #viral)")
    hook_text: str = Field(description="<= 32 chars, punchy, uppercase-friendly")
    layout: Layout
    duplicate_of_recent: bool
    gambling: bool = Field(default=False, description="true when the round is about gambling")
    reason: str = Field(description="<= 300 chars")


@dataclass
class RoundsJudgeInput(JudgeInput):
    edge_kind: str = ""

    def text_header(self) -> str:
        recent = "\n".join(f"- {t}" for t in self.recent_titles) or "(none yet)"
        return (
            f"Channel: {self.channel}\nStream title: {self.stream_title}\n"
            f"Window length: {self.window_len_s:.1f} s. The previous round edge the detector found is near "
            f"t={self.onset_s:.1f}s and this one ({self.edge_kind}) near t={self.trigger_s:.1f}s: the customer round "
            f"between them is the one to clip. The edges are rough; find the exact start and end yourself.\n"
            f"Kept segments must add up to between {self.min_len_s:.0f} and {self.max_len_s:.0f} seconds "
            f"(a cold open counts too).\n"
            f"Recently accepted clips from this stream (for duplicate detection):\n{recent}\n"
        )


# ----------------------------------------------------------------------------- rounds: post-validation

def _snap(t: float, words: list[dict], back: bool, within: float = 0.6) -> float:
    """Start edges back / end edges forward to a word boundary: out of a word they're inside, else to the
    nearest boundary within `within` seconds."""
    for w in words:
        if w["start"] < t < w["end"]:
            return w["start"] if back else w["end"]
    if back:
        c = [w["start"] for w in words if t - within <= w["start"] <= t]
        return max(c) if c else t
    c = [w["end"] for w in words if t <= w["end"] <= t + within]
    return min(c) if c else t


def _clean(segs: list[tuple[float, float]], W: float, words: list[dict], min_seg: float) -> list[tuple[float, float]]:
    out = []
    for a, b in sorted(segs):
        a, b = min(max(0.0, a), W), min(max(0.0, b), W)
        if b <= a:
            continue
        a, b = max(0.0, _snap(a, words, True)), min(W, _snap(b, words, False))
        if out and a - out[-1][1] < 0.5:  # overlapping or a tiny gap: one segment
            out[-1] = (out[-1][0], max(out[-1][1], b))
        elif b - a >= min_seg:
            out.append((a, b))
    return out


def _total(segs) -> float:
    return sum(b - a for a, b in segs)


def post_validate_rounds(dec: RoundDecision, window_len: float, words: list[dict], cfg: JudgeCfg,
                         segments: list[dict] | None = None) -> Finalized:
    adj: list[str] = []
    accept = dec.clip_worthy and dec.score >= cfg.min_score and not dec.duplicate_of_recent and not dec.gambling
    why = "accepted" if accept else ("duplicate" if dec.duplicate_of_recent else "gambling" if dec.gambling else
                                     f"score {dec.score} < {cfg.min_score}" if dec.clip_worthy else "not clip-worthy")
    W = window_len
    lo, hi = cfg.min_len_s, cfg.max_len_s
    r0, r1 = sorted((min(max(0.0, dec.round_start_s), W), min(max(0.0, dec.round_end_s), W)))
    segs = _clean([(x.start_s, x.end_s) for x in dec.segments], W, words, 0.8)
    if not segs:
        segs = [(r0, r1)] if r1 - r0 >= 1 else [(0.0, W)]
        adj.append("no usable segments: kept the whole round")
    co = _clean([(x.start_s, x.end_s) for x in dec.cold_open[:1]], W, words, 1.0)
    co = [(a, min(b, a + 6.0)) for a, b in co]
    if co and _total(segs) + _total(co) > hi:
        co = []
        adj.append("dropped the cold open (over the length limit)")
    # too long: drop the shortest middle segments, then trim the longest one's end
    while _total(segs) + _total(co) > hi + 1e-6 and len(segs) > 2:
        i = min(range(1, len(segs) - 1), key=lambda k: segs[k][1] - segs[k][0])
        segs.pop(i)
        adj.append("dropped a middle segment (too long)")
    over = _total(segs) + _total(co) - hi
    if over > 1e-6:
        i = max(range(len(segs)), key=lambda k: segs[k][1] - segs[k][0])
        a, b = segs[i]
        segs[i] = (a, max(a + 1.0, b - over))
        adj.append(f"trimmed {over:.1f}s off the longest segment")
    short = lo - _total(segs) - _total(co)
    if short > 1e-6:  # too short: let the last segment run on
        a, b = segs[-1]
        segs[-1] = (a, min(W, b + short))
        adj.append(f"extended the last segment by {short:.1f}s")
    out = [*co, *segs]
    s0, e0 = min(a for a, _ in out), max(b for _, b in out)
    p = min(max(dec.peak_s, s0), e0)
    return Finalized(accept, why, round(s0, 3), round(e0, 3), round(p, 3), adj,
                     segments=[(round(a, 3), round(b, 3)) for a, b in out])


def build_rounds_input(worker, job, asr: dict, frames) -> RoundsJudgeInput:
    sess, c, s = worker.sess, job.cand, worker.s
    w0, w1 = c.window_start_utc, c.window_end_utc
    lag = float(c.features_snapshot.get("lag_s", s.detect.reaction_prior_s))
    msgs = [(e.ts_utc - lag - w0, e.text) for e in sess.chat_between(w0 + lag, w1 + lag) if e.text.strip()]
    chat = [f"[t={t:.0f}s] {x[:200]}" for t, x in stratified_chat(msgs, s.judge.max_chat_msgs)]
    tr = [f"[t={g['start']:.1f}s] {g['text']}" for g in asr.get("segments", [])]
    return RoundsJudgeInput(
        candidate_id=c.id, channel=sess.channel, stream_title=sess.title, window_len_s=round(w1 - w0, 2),
        trigger_s=round(c.peak_utc - w0, 1), onset_s=round(c.onset_utc - w0, 1), transcript_lines=tr,
        chat_lines=chat, n_authors=[], loud=[], recent_titles=worker.recent_titles[-s.judge.recent_titles:],
        min_len_s=s.judge.min_len_s, max_len_s=s.judge.max_len_s, frames=frames,
        edge_kind=str(c.features_snapshot.get("edge_kind", "")))


# ----------------------------------------------------------------------------- registry

@dataclass
class ClipMethod:
    name: str
    defaults: dict[str, Any]
    prompt_file: str
    decision_model: type[BaseModel]
    input_cls: type[JudgeInput]
    post_validate: Any
    build_input: Any = None  # None: ClipWorker.build_input (moment)
    finder: str = "detector"  # "detector" (chat/audio spikes) | "rounds"
    _prompt: str | None = field(default=None, repr=False)

    @property
    def system_prompt(self) -> str:
        if self._prompt is None:
            self._prompt = (PROMPTS_DIR / self.prompt_file).read_text(encoding="utf-8")
        return self._prompt

    def schema(self) -> dict:
        sch = self.decision_model.model_json_schema()
        for d in [sch, *sch.get("$defs", {}).values()]:
            d["additionalProperties"] = False
            d.pop("title", None)
            for p in d.get("properties", {}).values():
                p.pop("title", None)
            if "properties" in d:
                d["required"] = list(d["properties"])  # defaults exist only so older stored decisions load
        return sch

    def attach_finder(self, sess, replay: bool, ingest_latency_s: float = 0.0):
        if self.finder == "rounds":
            from ..detect.rounds import RoundFinder

            return RoundFinder(sess, replay, ingest_latency_s)
        from ..detect.session import Detector

        return Detector(sess, replay, ingest_latency_s)


METHODS: dict[str, ClipMethod] = {
    "moment": ClipMethod("moment", {}, "judge_system.md", ClipDecision, JudgeInput, post_validate),
    "rounds": ClipMethod(
        "rounds",
        defaults={
            "buffer": {"retain_s": 1200.0},
            "judge": {"min_len_s": 45.0, "max_len_s": 120.0, "n_frames": 16, "sdk_timeout_s": 420.0,
                      "max_chat_msgs": 200, "dedupe_min_overlap_s": 60.0},
            # the chat/audio spike detector isn't used; its queue cap still bounds waiting rounds
            "detect": {"max_queue": 3},
        },
        prompt_file="rounds_system.md", decision_model=RoundDecision, input_cls=RoundsJudgeInput,
        post_validate=post_validate_rounds, build_input=build_rounds_input, finder="rounds"),
}


def method_of(s) -> ClipMethod:
    return METHODS.get(getattr(s, "method", "moment"), METHODS["moment"])


def segments_of(fin: Finalized) -> list[tuple[float, float]]:
    return [tuple(x) for x in (fin.segments or [(fin.start_s, fin.end_s)])]


def clip_len(fin: Finalized) -> float:
    return sum(b - a for a, b in segments_of(fin))


__all__ = ["METHODS", "ClipMethod", "RoundDecision", "RoundsJudgeInput", "method_of", "segments_of", "clip_len",
           "post_validate_rounds"]
