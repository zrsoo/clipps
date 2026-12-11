"""Judge (SPEC §6): JudgeInput → ClipDecision via a pluggable backend, post-validation, budget guard.

Backends:
  claude_code  Claude Agent SDK query() on this machine's Claude Code login (subscription); frames are
               inline image blocks via streaming input; output via the SDK's JSON-schema output.
  api          anthropic SDK beta.messages.parse (per-token billing), server-side refusal fallback."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from ..config import PROMPTS_DIR, JudgeCfg
from .beats import BeatTag

log = logging.getLogger(__name__)

Category = Literal["funny", "hype", "rage", "fail", "skill", "shocking", "wholesome", "other"]
Layout = Literal["center_crop", "fill_blur"]


class Beat(BaseModel):
    t_s: float = Field(description="seconds relative to window start: the instant the reaction lands")
    tag: BeatTag


class SpeedFx(BaseModel):
    start_s: float = Field(description="seconds relative to window start")
    end_s: float
    kind: Literal["slow_deep", "chipmunk"]


class ClipDecision(BaseModel):
    clip_worthy: bool
    score: int = Field(description="0-10; 7+ means post it")
    category: Category
    start_s: float = Field(description="seconds relative to window start")
    end_s: float
    peak_s: float
    title: str = Field(description="<= 70 chars posting title in meme lingo, names the streamer, no hashtags, no clickbait lies")
    hashtags: list[str] = Field(default_factory=list,
                                description="2-3 lowercase hashtags: the streamer's fan tag first, then 1-2 for what happens; "
                                            "no generic tags (#fyp, #viral)")
    hook_text: str = Field(description="<= 32 chars, punchy, uppercase-friendly")
    layout: Layout
    duplicate_of_recent: bool
    gambling: bool = Field(default=False,
                           description="true when the clip is about gambling: slots, casino games, roulette, blackjack, "
                                       "sports bets, a gambling site (Stake, Roobet...), or a win/loss/bonus from one")
    reason: str = Field(description="<= 300 chars")
    beats: list[Beat] = Field(default_factory=list,
                              description="0-5 meme beats inside [start_s, end_s], at least 1.5 s apart")
    speed_fx: list[SpeedFx] = Field(default_factory=list,
                                    description="0 or 1 span (a phrase, 0.8-3.5 s) played slowed+deep or sped-up")


def decision_schema() -> dict:
    sch = ClipDecision.model_json_schema()
    for d in [sch, *sch.get("$defs", {}).values()]:
        d["additionalProperties"] = False
        d.pop("title", None)
        for p in d.get("properties", {}).values():
            p.pop("title", None)
    sch["required"] = list(sch["properties"])  # beats/speed_fx default only so older stored decisions still load
    return sch


SYSTEM_PROMPT = (PROMPTS_DIR / "judge_system.md").read_text(encoding="utf-8")


@dataclass
class JudgeInput:
    candidate_id: str
    channel: str
    stream_title: str
    window_len_s: float
    trigger_s: float  # score peak, relative to window start
    onset_s: float
    transcript_lines: list[str]
    chat_lines: list[str]
    n_authors: list[int]
    loud: list[float]
    recent_titles: list[str]
    min_len_s: float
    max_len_s: float
    frames: list[tuple[float, bytes]] = field(default_factory=list)  # (t, jpeg)

    def text_header(self) -> str:
        recent = "\n".join(f"- {t}" for t in self.recent_titles) or "(none yet)"
        return (
            f"Channel: {self.channel}\nStream title: {self.stream_title}\n"
            f"Window length: {self.window_len_s:.1f} s. Detector onset at t={self.onset_s:.1f}s, "
            f"score peak (trigger) at t={self.trigger_s:.1f}s.\n"
            f"Clip length must be between {self.min_len_s:.0f} and {self.max_len_s:.0f} seconds.\n"
            f"Recently accepted clips from this stream (for duplicate detection):\n{recent}\n"
        )

    def text_body(self) -> str:
        tr = "\n".join(self.transcript_lines) or "(no speech detected)"
        ch = "\n".join(self.chat_lines) or "(no chat)"
        return (
            f"## Transcript (segment start times, relative to window start)\n{tr}\n\n"
            f"## Chat in window (lag-corrected, relative time)\n{ch}\n\n"
            f"## Unique chat authors per second (t=0..)\n{json.dumps(self.n_authors)}\n\n"
            f"## Audio loudness per second, dBFS (t=0..)\n{json.dumps([round(v, 1) for v in self.loud])}\n"
        )

    def to_json(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "frames"}
        d["frame_times"] = [t for t, _ in self.frames]
        return d


class RateLimited(RuntimeError):
    def __init__(self, msg: str, resets_at: float | None = None):
        super().__init__(msg)
        self.resets_at = resets_at


class Refused(RuntimeError):
    pass


class JudgeError(RuntimeError):
    pass


@dataclass
class JudgeResult:
    decision: ClipDecision
    model: str
    usage: dict
    cost_usd: float  # actual spend (0 on subscription backend)
    duration_s: float
    notional_cost_usd: float | None = None
    attempts: int = 1


def _method(judge):
    """The judge's clip method (None = moment; judges built without __init__ in tests have none)."""
    return getattr(judge, "method", None)


# ----------------------------------------------------------------------------- claude_code backend

class ClaudeCodeJudge:
    name = "claude_code"

    def __init__(self, cfg: JudgeCfg, workdir: Path, method=None):
        self.cfg = cfg
        self.workdir = workdir
        self.method = method  # clip method (clip/methods.py): prompt, decision model; None = moment
        workdir.mkdir(parents=True, exist_ok=True)

    async def decide(self, inp: JudgeInput) -> JudgeResult:
        last_err: Exception | None = None
        for attempt in (1, 2):  # retry once on invalid output
            try:
                r = await asyncio.wait_for(self._once(inp), self.cfg.sdk_timeout_s)
                r.attempts = attempt
                return r
            except (RateLimited, Refused):
                raise
            except asyncio.TimeoutError as e:
                raise JudgeError(f"timeout after {self.cfg.sdk_timeout_s:.0f}s") from e
            except (ValidationError, JudgeError, json.JSONDecodeError) as e:
                last_err = e
                log.warning("judge %s attempt %d invalid output: %s", inp.candidate_id, attempt, str(e)[:300])
        raise JudgeError(f"invalid output after retry: {last_err}")

    async def _once(self, inp: JudgeInput) -> JudgeResult:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, RateLimitEvent, ResultMessage,
                                      TextBlock, query)

        content: list[dict] = [{"type": "text", "text": inp.text_header() + "\n" + inp.text_body()}]
        for t, jpg in inp.frames:
            content.append({"type": "text", "text": f"frame @ t={t:.1f}s"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                         "data": base64.b64encode(jpg).decode()}})
        content.append({"type": "text", "text": "Return the decision JSON for this window."})

        async def prompt():
            yield {"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None,
                   "session_id": inp.candidate_id}

        opts = ClaudeAgentOptions(
            model=self.cfg.sdk_model, system_prompt=_method(self).system_prompt if _method(self) else SYSTEM_PROMPT,
            tools=[], allowed_tools=[], max_turns=3, setting_sources=[], cwd=str(self.workdir), effort=self.cfg.effort,
            output_format={"type": "json_schema", "schema": _method(self).schema() if _method(self) else decision_schema()},
        )
        t = time.time()
        result: ResultMessage | None = None
        text_parts: list[str] = []
        model = self.cfg.sdk_model
        async for m in query(prompt=prompt(), options=opts):
            if isinstance(m, RateLimitEvent):
                info = m.rate_limit_info
                log.info("claude rate limit: %s %s util=%s", info.status, info.rate_limit_type, info.utilization,
                         extra={"data": {"rate_limit": info.raw}})
                if info.status == "rejected":
                    raise RateLimited(f"subscription limit ({info.rate_limit_type})", info.resets_at)
            elif isinstance(m, AssistantMessage):
                model = m.model or model
                for b in m.content:
                    if isinstance(b, TextBlock):
                        text_parts.append(b.text)
            elif isinstance(m, ResultMessage):
                result = m
        dur = time.time() - t
        if result is None:
            raise JudgeError("no result message")
        if result.is_error:
            if result.api_error_status == 429:
                raise RateLimited(f"429 from CLI: {result.errors}")
            if result.stop_reason == "refusal":
                raise Refused(str(result.errors))
            raise JudgeError(f"{result.subtype}: {result.errors} status={result.api_error_status}")
        raw = result.structured_output
        if raw is None:  # fall back to parsing the text answer
            txt = (result.result or "".join(text_parts)).strip()
            raw = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
        dec = (_method(self).decision_model if _method(self) else ClipDecision).model_validate(raw)
        mu = result.model_usage or {}
        main = max(mu.items(), key=lambda kv: kv[1].get("outputTokens", 0))[0] if mu else model
        return JudgeResult(dec, main, result.usage or {}, 0.0, dur, notional_cost_usd=result.total_cost_usd)


# ----------------------------------------------------------------------------- api backend

class ApiJudge:
    name = "api"

    def __init__(self, cfg: JudgeCfg, method=None):
        import anthropic

        self.cfg = cfg
        self.method = method
        self.client = anthropic.AsyncAnthropic(timeout=cfg.timeout_s)

    async def decide(self, inp: JudgeInput) -> JudgeResult:
        content: list[dict] = [{"type": "text", "text": inp.text_header() + "\n" + inp.text_body()}]
        for t, jpg in inp.frames:
            content.append({"type": "text", "text": f"frame @ t={t:.1f}s"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                         "data": base64.b64encode(jpg).decode()}})
        t = time.time()
        try:
            resp = await self.client.beta.messages.parse(
                model=self.cfg.model, max_tokens=16000,
                system=[{"type": "text", "text": _method(self).system_prompt if _method(self) else SYSTEM_PROMPT,
                         "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": content}],
                output_config={"effort": self.cfg.effort},
                output_format=_method(self).decision_model if _method(self) else ClipDecision,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            )
        except Exception as e:  # noqa: BLE001
            import anthropic

            if isinstance(e, anthropic.RateLimitError):
                raise RateLimited(str(e)) from e
            raise JudgeError(f"{type(e).__name__}: {e}") from e
        if resp.stop_reason == "refusal":
            raise Refused("refusal")
        dec = resp.parsed_output
        if dec is None:
            raise JudgeError(f"no parsed output (stop_reason={resp.stop_reason})")
        u = resp.usage
        usage = {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                 "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
                 "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0}
        p = self.cfg.price_per_mtok
        cost = (usage["input_tokens"] + usage["cache_creation_input_tokens"]) * p.input / 1e6 \
            + usage["output_tokens"] * p.output / 1e6 + usage["cache_read_input_tokens"] * p.cache_read / 1e6
        return JudgeResult(dec, resp.model, usage, round(cost, 5), time.time() - t)


def make_judge(cfg: JudgeCfg, workdir: Path, method=None):
    """`method`: the clip method (clip/methods.py) whose prompt and decision model to use; None = moment."""
    return ApiJudge(cfg, method) if cfg.backend == "api" else ClaudeCodeJudge(cfg, workdir, method)


# ----------------------------------------------------------------------------- budget guard

class BudgetGuard:
    """claude_code: max_calls_per_hour (+ rate-limit deferral state). api: also max_usd_per_day.
    `clock` measures the call-rate window: wall time live; the session's content clock in replay, so the
    cap means "calls per hour of stream" in both. Rate-limit deferral always uses wall time
    (`resets_at` is wall time)."""

    def __init__(self, cfg: JudgeCfg, clock=time.time, wall=time.time):
        self.cfg = cfg
        self.clock = clock
        self.wall = wall
        self.calls: list[float] = []
        self.spend: list[tuple[float, float]] = []
        self.rate_limited_until: float | None = None

    def check(self) -> str | None:
        now = self.clock()
        if self.rate_limited_until and self.wall() < self.rate_limited_until:
            return "deferred:rate_limited"
        self.calls = [t for t in self.calls if t > now - 3600]
        if len(self.calls) >= self.cfg.max_calls_per_hour:
            return "rejected:budget"
        if self.cfg.backend == "api":
            day = time.localtime(now)[:3]
            spent = sum(c for t, c in self.spend if time.localtime(t)[:3] == day)
            if spent >= self.cfg.max_usd_per_day:
                return "rejected:budget"
        return None

    def record_call(self, cost_usd: float) -> None:
        now = self.clock()
        self.calls.append(now)
        self.spend.append((now, cost_usd))

    def rate_limited(self, resets_at: float | None) -> None:
        self.rate_limited_until = resets_at or (self.wall() + 15 * 60)

    def spent_today(self) -> float:
        day = time.localtime(self.clock())[:3]
        return sum(c for t, c in self.spend if time.localtime(t)[:3] == day)


# ----------------------------------------------------------------------------- post-validation

@dataclass
class Finalized:
    accept: bool
    reason: str
    start_s: float
    end_s: float
    peak_s: float
    adjustments: list[str]
    # window-relative (start, end) pairs to keep, in output order (a cold open may come first); None or one
    # pair = the single span [start_s, end_s]
    segments: list | None = None


def post_validate(dec: ClipDecision, window_len: float, words: list[dict], cfg: JudgeCfg,
                  segments: list[dict] | None = None) -> Finalized:
    adj: list[str] = []
    # gambling clips: TikTok bans accounts for them and YouTube/Instagram cut their reach (user, 2026-12-10)
    accept = dec.clip_worthy and dec.score >= cfg.min_score and not dec.duplicate_of_recent and not dec.gambling
    why = "accepted" if accept else ("duplicate" if dec.duplicate_of_recent else "gambling" if dec.gambling else
                                     f"score {dec.score} < {cfg.min_score}" if dec.clip_worthy else "not clip-worthy")
    W = window_len
    lo_len, hi_len = cfg.min_len_s, min(cfg.max_len_s, W)
    s, e, p = (min(max(0.0, x), W) for x in (dec.start_s, dec.end_s, dec.peak_s))
    if (s, e, p) != (dec.start_s, dec.end_s, dec.peak_s):
        adj.append("clamped to window")
    if e < s:
        s, e = e, s
        adj.append("swapped start/end")
    p = min(max(p, s), e) if e > s else p
    L = e - s
    if L < lo_len:
        need = lo_len - L
        s, e = s - need / 2, e + need / 2
        adj.append(f"extended {L:.1f}s→{lo_len:.0f}s around peak")
    elif L > hi_len:
        s, e = p - 0.7 * hi_len, p + 0.3 * hi_len
        adj.append(f"trimmed {L:.1f}s→{hi_len:.0f}s as [peak-0.7L, peak+0.3L]")
    s, e = _fit(s, e, W)
    # snap start back / end forward to ASR word or segment boundaries within 1.0s (never cut mid-word)
    starts = sorted({w["start"] for w in words} | {g["start"] for g in (segments or [])})
    ends = sorted({w["end"] for w in words} | {g["end"] for g in (segments or [])})
    s2, e2 = s, e
    for w in words:  # inside a word → its start/end
        if w["start"] < s2 < w["end"] and s2 - w["start"] <= 1.0:
            s2 = w["start"]
        if w["start"] < e2 < w["end"] and w["end"] - e2 <= 1.0:
            e2 = w["end"]
    if s2 == s:
        back = [b for b in starts if s - 1.0 <= b <= s]
        if back:
            s2 = max(back)
    if e2 == e:
        fwd = [b for b in ends if e <= b <= e + 1.0]
        if fwd:
            e2 = min(fwd)
    s2, e2 = max(0.0, s2), min(W, e2)
    # snapping must keep lo <= L <= hi: prefer both snaps, then start-only, end-only, none
    for cs, ce in ((s2, e2), (s2, e), (s, e2)):
        if lo_len - 1e-6 <= ce - cs <= hi_len + 1e-6 and (cs, ce) != (s, e):
            adj.append(f"snapped to word boundaries ({cs - s:+.2f}s, {ce - e:+.2f}s)")
            s, e = cs, ce
            break
    p = min(max(p, s), e)
    return Finalized(accept, why, round(s, 3), round(e, 3), round(p, 3), adj, segments=[(round(s, 3), round(e, 3))])


def _fit(s: float, e: float, W: float) -> tuple[float, float]:
    L = e - s
    if L >= W:
        return 0.0, W
    if s < 0:
        s, e = 0.0, L
    if e > W:
        s, e = W - L, W
    return s, e


# Titles and hook banners never name drugs or sexual things outright (user 2026-12-11; TikTok removed posts for
# crude clips, docs/open-gaps.md gap 1): the judge is told to use Gen Z stand-ins, and this catches what it misses.
SLANG = [
    (r"penis(es)?|dicks?|cocks?", "dih"), (r"vaginas?|puss(y|ies)", "kitty"), (r"sex", "seggs"),
    (r"sexual", "seggsual"), (r"sexually", "seggsually"),
    (r"porn(o|ography)?", "corn"), (r"horny", "down bad"), (r"boobs|tits|titties|breasts", "badonkers"),
    (r"condoms?", "raincoat"), (r"cocaine", "sneeze powder"), (r"marijuana|weed", "devil's lettuce"),
    (r"meth(amphetamine)?", "spicy rocks"), (r"drugs?", "zaza"), (r"heroin", "zaza"),
]
_SLANG_RE = [(re.compile(r"\b(?:" + p + r")\b", re.I), r) for p, r in SLANG]


def soften(text: str) -> str:
    """Replace drug and sexual words with their Gen Z stand-ins, keeping ALL-CAPS words in caps."""
    for rx, rep in _SLANG_RE:
        text = rx.sub(lambda m: rep.upper() if m.group(0).isupper() and len(m.group(0)) > 1 else rep, text)
    return text


_DANGLING = {"a", "an", "the", "and", "or", "but", "to", "of", "for", "with", "at", "in", "on", "his", "her",
             "their", "my", "your", "then", "so", "as", "by", "from", "that", "is", "was", "when", "while", "after"}


_CLAUSE = (" then ", " and ", " but ", " so ", ", ", " after ", " when ", " while ", " that ", " who ", " until ",
           " because ", " — ", " - ")


def fit_title(t: str, n: int = 70) -> str:
    """Shorten a title to `n` characters at a word boundary (no "…" mid-word: it's the post title and the
    file name), dropping dangling small words and keeping a trailing emoji."""
    if len(t) <= n:
        return t
    m = re.search(r"\s*([^\w\s'\"!?.,)(]+)\s*$", t)
    emo = m.group(1) if m else ""
    body = t[:m.start()] if m else t
    room = n - (len(emo) + 1 if emo else 0)
    cut = body[:room + 1]
    if len(body) > room and " " in cut:
        cut = cut[:cut.rfind(" ")]
    # end on a whole clause: cut before the last "then / and / that / …" or comma that leaves 25+ characters
    low = cut.lower()
    k = max((low.rfind(b) for b in _CLAUSE), default=-1)
    if k >= 25:
        cut = cut[:k]
    words = cut.rstrip(" ,;:-").split()
    while len(words) > 3 and words[-1].lower().strip(",.") in _DANGLING:
        words.pop()
    out = " ".join(words).rstrip(" ,;:-")[:room]
    return f"{out} {emo}" if emo else out


def truncate_fields(dec: ClipDecision) -> ClipDecision:
    t = fit_title(soften(dec.title.strip().replace("#", "")))
    h = soften(dec.hook_text.strip())
    if len(h) > 32:
        h = h[:32].rstrip()
    r = dec.reason.strip()[:300]
    return dec.model_copy(update={"title": t, "hook_text": h, "reason": r, "score": int(min(10, max(0, dec.score)))})


def stratified_chat(lines: list[tuple[float, str]], limit: int) -> list[tuple[float, str]]:
    """Up to `limit` messages, round-robin across seconds so bursts don't crowd out the rest."""
    by_sec: dict[int, list[tuple[float, str]]] = {}
    for t, x in lines:
        by_sec.setdefault(math.floor(t), []).append((t, x))
    out: list[tuple[float, str]] = []
    k = 0
    while len(out) < limit:
        secs = [sec for sec in sorted(by_sec) if k < len(by_sec[sec])]
        if not secs:
            break
        room = limit - len(out)
        if len(secs) > room:  # spread this round's picks evenly over the window, not just the earliest seconds
            idx = sorted({round(i * (len(secs) - 1) / max(1, room - 1)) for i in range(room)})
            secs = [secs[i] for i in idx]
        out += [by_sec[sec][k] for sec in secs]
        k += 1
    return sorted(out)[:limit]
