"""Picture/time effects on top of the beats (beats.py):

- speed span: one stretch of the clip (usually a sentence) played slowed + deep ("slow_deep") or sped up +
  chipmunk ("chipmunk"), tape-style (speed and pitch change together). The judge marks it; it is snapped to
  word boundaries here. It changes the clip's length, so everything timed after it (captions, beats, fades,
  thumbnail) goes through `TimeMap.out`.
- zoom punch: a quick push-in on every beat, easing back out; during a slow_deep span, a slow zoom-in.

The warp runs first on the raw input, so every later stage of the render works in output time."""
from __future__ import annotations

from dataclasses import dataclass

from ..config import EffectsCfg

KINDS = ("slow_deep", "chipmunk")


@dataclass
class SpeedSpan:
    start: float  # clip time (before the warp)
    end: float
    kind: str
    factor: float  # playback speed: < 1 slower and deeper, > 1 faster and higher

    @property
    def out_len(self) -> float:
        return (self.end - self.start) / self.factor

    def to_json(self) -> dict:
        return {"kind": self.kind, "start": round(self.start, 3), "end": round(self.end, 3),
                "factor": self.factor, "out_len": round(self.out_len, 3)}


@dataclass
class TimeMap:
    """Clip time → output time for an optional speed span."""
    span: SpeedSpan | None = None

    def out(self, t: float) -> float:
        sp = self.span
        if sp is None or t <= sp.start:
            return t
        if t <= sp.end:
            return sp.start + (t - sp.start) / sp.factor
        return t - (sp.end - sp.start) + sp.out_len

    def duration(self, dur: float) -> float:
        return self.out(dur)


def plan_speed(marks: list, start_s: float, dur: float, words: list[dict], cfg: EffectsCfg) -> SpeedSpan | None:
    """The judge's first speed mark (window time) → a span in clip time snapped to word boundaries, or None
    when it is off, too short, or would push the clip past the Shorts limit. `words` are clip-relative."""
    if not (cfg.speed_enabled and marks):
        return None
    m = marks[0]
    a, b = sorted((m.start_s - start_s, m.end_s - start_s))
    a, b = max(a, cfg.edge_margin_s), min(b, dur - cfg.edge_margin_s)
    if b - a < cfg.min_span_s * 0.5:
        return None
    snap = cfg.snap_s
    for w in words:  # start back to the start of the word it falls in or just after; end forward likewise
        if w["start"] - snap <= a <= w["end"] and w["start"] >= cfg.edge_margin_s - 1e-9:
            a = min(a, w["start"])
            break
    for w in reversed(words):
        if w["start"] <= b <= w["end"] + snap and w["end"] <= dur - cfg.edge_margin_s + 1e-9:
            b = max(b, w["end"])
            break
    if b - a > cfg.max_span_s:  # too long: end at the last word boundary inside the limit
        ends = [w["end"] for w in words if a < w["end"] <= a + cfg.max_span_s]
        b = max(ends) if ends else a + cfg.max_span_s
    if b - a < cfg.min_span_s:
        return None
    f = cfg.slow_factor if m.kind == "slow_deep" else cfg.fast_factor
    sp = SpeedSpan(round(a, 3), round(b, 3), m.kind, f)
    if TimeMap(sp).duration(dur) > cfg.max_clip_s:
        return None
    return sp


def warp_video(sp: SpeedSpan, src: str, dst: str, fps: float) -> str:
    a, b, f = sp.start, sp.end, sp.factor
    return (f"[{src}]split=3[wv1][wv2][wv3];"
            f"[wv1]trim=end={a:.3f},setpts=PTS-STARTPTS[wp1];"
            f"[wv2]trim=start={a:.3f}:end={b:.3f},setpts=(PTS-STARTPTS)/{f}[wp2];"
            f"[wv3]trim=start={b:.3f},setpts=PTS-STARTPTS[wp3];"
            f"[wp1][wp2][wp3]concat=n=3:v=1:a=0,fps={fps:.3f}[{dst}]")


def warp_audio(sp: SpeedSpan, src: str, dst: str, sr: int = 48000) -> str:
    """Tape-style: resampling the span at factor× the rate changes speed and pitch together."""
    a, b, f = sp.start, sp.end, sp.factor
    n = (b - a) / f
    edge = min(0.01, n / 4)
    return (f"[{src}]aresample={sr},asplit=3[wa1][wa2][wa3];"
            f"[wa1]atrim=end={a:.3f},asetpts=PTS-STARTPTS[wq1];"
            f"[wa2]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,asetrate={round(sr * f)},aresample={sr},"
            f"afade=t=in:d={edge:.3f},afade=t=out:st={n - edge:.3f}:d={edge:.3f}[wq2];"
            f"[wa3]atrim=start={b:.3f},asetpts=PTS-STARTPTS[wq3];"
            f"[wq1][wq2][wq3]concat=n=3:v=0:a=1[{dst}]")


def zoom_expr(beat_times: list[float], span: tuple[float, float, str] | None, cfg: EffectsCfg) -> str:
    """zoompan zoom expression over output time `it`: a punch per beat (linear attack, exponential decay),
    plus a linear slow zoom-in across a slow_deep span."""
    terms = []
    att, dec, amt = cfg.zoom_attack_s, cfg.zoom_decay_s, cfg.zoom_amount
    for t in beat_times if cfg.zoom_enabled else []:
        terms.append(f"{amt}*if(between(it,{t:.3f},{t + att:.3f}),(it-{t:.3f})/{att},"
                     f"if(between(it,{t + att:.3f},{t + att + 5 * dec:.3f}),exp(-(it-{t + att:.3f})/{dec}),0))")
    if span and span[2] == "slow_deep" and cfg.slow_zoom > 0:
        a, b = span[0], span[1]
        terms.append(f"{cfg.slow_zoom}*between(it,{a:.3f},{b:.3f})*(it-{a:.3f})/{max(0.01, b - a):.3f}")
    return "1+" + "+".join(terms) if terms else ""


def zoom_filter(expr: str, src: str, dst: str, w: int, h: int, fps: float, center_y: float) -> str:
    """zoompan over [src] → [dst]: one output frame per input frame, zoomed around (w/2, center_y*h)."""
    return (f"[{src}]zoompan=z='{expr}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)*{center_y}'"
            f":d=1:s={w}x{h}:fps={fps:.3f}[{dst}]")
