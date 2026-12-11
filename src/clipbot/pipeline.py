"""StreamSession (per stream, mode-agnostic) + replay driver."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import shutil
import time
from collections import deque
from pathlib import Path

import numpy as np

from .clock import VirtualClock
from .config import Settings
from .features.audio import WIN_S, AudioFeatures
from .features.chat import ChatFeatures
from .ingest.chat import ChatEvent, ReplayChatSource, chat_cache_path, download_chat_replay, load_chat_cache
from .ingest.ringbuffer import RingBuffer, Segment
from .ingest.video import ReplayFileSource, rms_index_offset
from .ingest.vod import fetch_meta, fetch_video, parse_video_id
from .logs import event

log = logging.getLogger(__name__)
CHAT_KEEP_S = 1800.0  # raw chat kept for judge context


class StreamSession:
    """Everything downstream of the sources. Identical for live and replay."""

    def __init__(self, s: Settings, *, video_id: str, channel: str, title: str, mode: str, buffer_dir: Path,
                 out_root: Path, session_start_utc: float, judge: bool = True, render: bool = True):
        self.s = s
        self.video_id = video_id
        self.channel = channel
        self.title = title
        self.mode = mode
        self.session_start_utc = session_start_utc
        self.ring = RingBuffer(buffer_dir, s.buffer.retain_s, s.buffer.min_coverage)
        self.audio = AudioFeatures()
        self.chat = ChatFeatures()
        self.recent_chat: deque[ChatEvent] = deque()
        self.chat_available = True
        self.last_chat_wall: float | None = None
        self.out_root = out_root
        self.judge_enabled = judge
        self.render_enabled = render
        self.detector = None  # set by attach_detection() (M2)
        self.t_now: float = session_start_utc

    # ---------------------------------------------------------------- inputs
    def on_segment(self, seg: Segment) -> None:
        self.ring.add(seg)

    def on_chat(self, ev: ChatEvent) -> None:
        self.chat.add(ev)
        rc = self.recent_chat
        rc.append(ev)
        horizon = ev.ts_utc - CHAT_KEEP_S
        while rc and rc[0].ts_utc < horizon:
            rc.popleft()

    def chat_between(self, t0: float, t1: float) -> list[ChatEvent]:
        """Raw chat events with chat-UTC in [t0, t1)."""
        return [e for e in self.recent_chat if t0 <= e.ts_utc < t1]

    # ---------------------------------------------------------------- clock
    def tick(self, now: float) -> list:
        """Called once per content second. Returns emitted candidates (if detection attached)."""
        self.t_now = now
        self.ring.evict(now)
        if self.detector is None:
            return []
        return self.detector.tick(now)


# ==================================================================== replay

def _resolve_source(s: Settings, source: str, chat_path: Path | None):
    cache = s.resolve(s.cache_dir)
    p = Path(source)
    if p.exists() and p.is_file():
        key = ReplayFileSource.key_for_file(p)
        events: list[ChatEvent] = []
        if chat_path:
            events = load_chat_cache(chat_path, 0.0)
        return dict(video_id=key, channel="local", channel_handle="@local", title=p.stem, start_utc=0.0,
                    video=p, key=key, chat_events=events, heatmap=[], duration=None)
    from .twitch import twitch_vod_id

    tv = twitch_vod_id(source)
    if tv:
        return _resolve_twitch_vod(s, tv, chat_path)
    vid = parse_video_id(source)
    if not vid:
        raise SystemExit(f"not a file, YouTube video or Twitch VOD: {source}")
    ck = s.ingest.cookies_file
    meta = fetch_meta(vid, cache, ck, s.ingest.proxy)
    video = fetch_video(vid, cache, s.ingest.max_height, ck, s.ingest.proxy)
    cp = chat_path or chat_cache_path(cache, vid)
    if not cp.exists():
        try:
            cp = download_chat_replay(vid, cache, meta.duration, ck, s.ingest.proxy)
        except Exception as e:  # noqa: BLE001
            log.warning("chat replay unavailable for %s: %s (audio-only)", vid, e)
            cp = None
    events = load_chat_cache(cp, meta.start_utc) if cp else []
    return dict(video_id=vid, channel=meta.channel, channel_handle=meta.channel_handle, title=meta.title,
                start_utc=meta.start_utc, video=video, key=vid, chat_events=events, heatmap=meta.heatmap,
                duration=meta.duration)


def _resolve_twitch_vod(s: Settings, vod_id: str, chat_path: Path | None):
    from .ingest import twitch_vod
    from .twitch import vod_key

    cache = s.resolve(s.cache_dir)
    key = vod_key(vod_id)
    meta = twitch_vod.fetch_meta(vod_id, cache, s.ingest.proxy)
    video = twitch_vod.fetch_vod_video(vod_id, cache, s.ingest.max_height, s.ingest.proxy)
    cp = chat_path or chat_cache_path(cache, key)
    if not cp.exists():
        try:
            cp = twitch_vod.download_chat_replay(vod_id, cache, meta.duration, s.ingest.proxy)
        except Exception as e:  # noqa: BLE001
            log.warning("twitch chat replay unavailable for v%s: %s (audio-only)", vod_id, e)
            cp = None
    events = load_chat_cache(cp, meta.start_utc) if cp else []
    return dict(video_id=key, channel=meta.channel, channel_handle=meta.channel_handle, title=meta.title,
                start_utc=meta.start_utc, video=video, key=key, chat_events=events, heatmap=[],
                duration=meta.duration, platform="twitch")


async def drive_replay(sess: StreamSession, src: ReplayFileSource, chat: ReplayChatSource, rms: tuple[int, np.ndarray],
                       t0: float, t1: float, clock: VirtualClock, on_tick=None) -> dict:
    """Advance content time second by second; release only data with content UTC <= now."""
    i0, db = rms
    shift = rms_index_offset(src.start_utc)
    src.seek(t0 - src.start_utc)
    chat.seek(t0 - 60)  # chat lag: messages up to ~60s before t0 belong to the window start
    w_next = math.floor(t0 / WIN_S)
    n_segs = n_chat = 0
    t = math.floor(t0)
    wall = time.time()
    while t < t1:
        t += 1
        await clock.advance_to(t)
        for seg in src.emit_until(t, sess.ring.root):
            sess.on_segment(seg)
            n_segs += 1
        # audio windows fully elapsed by t
        w_end = math.floor(t / WIN_S)
        while w_next < w_end:
            j = w_next - shift - i0
            if 0 <= j < len(db):
                sess.audio.add_rms05(w_next, float(db[j]))
            w_next += 1
        for ev in chat.until(t):
            sess.on_chat(ev)
            n_chat += 1
        cands = sess.tick(t)
        if on_tick:
            await on_tick(t, cands)
    return {"segments": n_segs, "chat_msgs": n_chat, "content_s": t1 - t0, "wall_s": round(time.time() - wall, 2)}


def run_replay(s: Settings, source: str, **kw) -> int:
    replay_session(s, source, **kw)
    return 0


def replay_session(s: Settings, source: str, *, speed: str = "max", start_s: float | None = None,
                   end_s: float | None = None, chat_path: Path | None = None, judge: bool = True,
                   render: bool = True, out_dir: Path | None = None, features_png: Path | None = None,
                   quiet: bool = False, mark_clipped: bool = True,
                   method: str | None = None) -> tuple["StreamSession", dict]:
    """`mark_clipped`: a finished run starts the VOD's cache retention clock (off for eval runs, whose VODs stay)."""
    from . import cache as vod_cache

    cache = s.resolve(s.cache_dir)
    _prune_cache(s)
    info = _resolve_source(s, source, chat_path)
    vod_cache.mark_inuse(cache, info["key"])
    done = False
    try:
        sess, stats = _replay(s, info, cache, speed=speed, start_s=start_s, end_s=end_s, judge=judge, render=render,
                              out_dir=out_dir, features_png=features_png, method=method)
        done = True
    finally:
        vod_cache.release(cache, info["key"], clipped=done and mark_clipped)
    return sess, stats


def _prune_cache(s: Settings) -> None:
    from . import cache as vod_cache

    try:
        freed = vod_cache.prune(s.resolve(s.cache_dir), s.cache_retention_days)
    except Exception:  # retention must never stop a replay or a watch
        log.exception("cache prune failed")
        return
    if freed:
        event(log, f"cache: deleted {len(freed)} VOD(s) clipped over {s.cache_retention_days:g} days ago, "
                   f"{sum(n for _, n in freed) / 2**30:.1f} GB freed ({', '.join(k for k, _ in freed)})", console=True)


def _replay(s: Settings, info: dict, cache: Path, *, speed: str, start_s: float | None, end_s: float | None,
            judge: bool, render: bool, out_dir: Path | None, features_png: Path | None,
            method: str | None = None) -> tuple["StreamSession", dict]:
    from .config import settings_for

    # the channel's clip method and overrides (docs/clip-methods.md); `method` forces one
    s = settings_for(s, info["channel_handle"], info["title"], method)
    src = ReplayFileSource(info["video"], cache, info["key"], info["start_utc"], s.buffer.segment_s).prepare()
    rms = src.rms05()
    dur = src.duration
    a = max(0.0, start_s or 0.0)
    b = min(dur, end_s if end_s is not None else dur)
    t0, t1 = info["start_utc"] + a, info["start_utc"] + b
    buf = s.resolve(s.buffer.dir) / f"replay_{info['video_id']}_{int(time.time())}"
    out_root = s.resolve(out_dir or s.output_dir)
    sess = StreamSession(s, video_id=info["video_id"], channel=info["channel_handle"], title=info["title"],
                         mode="replay", buffer_dir=buf, out_root=out_root, session_start_utc=t0,
                         judge=judge, render=render)
    sess.replay_info = info  # type: ignore[attr-defined]
    from .detect.session import attach_detection

    attach_detection(sess, replay=True)
    clock = VirtualClock(t0, None if speed == "max" else float(speed))
    sess.clock = clock  # type: ignore[attr-defined]  # judge budget window runs on content time
    chat = ReplayChatSource(info["chat_events"])
    if not info["chat_events"]:
        sess.chat_available = False
    event(log, f"replay {info['video_id']} [{a:.0f}s, {b:.0f}s] method={s.method} chat={len(info['chat_events'])} msgs "
               f"segments={len(src.segs)}", console=True)

    async def main():
        runner = getattr(sess, "runner", None)
        if runner:
            await runner.start()
        stats = await drive_replay(sess, src, chat, rms, t0, t1, clock,
                                   on_tick=getattr(sess, "on_tick", None))
        if runner:
            await runner.drain()
        return stats

    try:
        stats = asyncio.run(main())
    finally:
        cont = sess.ring.continuity()
        idx_path = buf / "index.jsonl"
        sess.ring.write_index(idx_path)
    stats.update(continuity_breaks=len(cont["breaks"]), buffer_segments=cont["segments"],
                 buffer_span_s=cont["span_s"], gaps=len(sess.ring.gaps))
    det = getattr(sess, "detector", None)
    if det is not None:
        stats.update(det.summary())
    event(log, "replay done " + json.dumps(stats), console=True, **stats)
    if features_png:
        plot_features(sess, t0, t1, features_png, heatmap=info.get("heatmap"), start_utc=info["start_utc"])
        event(log, f"features plot: {features_png}", console=True)
    final = getattr(sess, "finalize", None)
    if final:
        final(stats)
    shutil.rmtree(buf, ignore_errors=True)
    stats["range_s"] = [a, b]
    stats["start_utc"] = info["start_utc"]
    return sess, stats


def plot_features(sess: StreamSession, t0: float, t1: float, png: Path, heatmap=None, start_utc: float = 0.0) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    lag = sess.detector.lag.lag_s if sess.detector is not None else sess.s.detect.reaction_prior_s
    x = (np.arange(math.floor(t0), math.floor(t1)) - start_utc) / 60.0
    rows = [
        ("n_msgs (chat/s)", sess.chat.shifted("n_msgs", t0, t1, lag)),
        ("n_authors (chat/s)", sess.chat.shifted("n_authors", t0, t1, lag)),
        ("react (lexicon/s)", sess.chat.shifted("react", t0, t1, lag)),
        ("loud (dBFS, max/1s)", sess.audio.loud.range(math.floor(t0), math.floor(t1))),
        ("sc_usd", sess.chat.shifted("sc_usd", t0, t1, lag)),
    ]
    S = None
    if sess.detector is not None:
        S = sess.detector.scorer.S.range(math.floor(t0), math.floor(t1))
        rows.append(("S (composite z)", S))
    fig, axes = plt.subplots(len(rows) + (1 if heatmap else 0), 1, figsize=(16, 2.1 * (len(rows) + 1)), sharex=True)
    for ax, (name, y) in zip(axes, rows):
        ax.plot(x, y, lw=0.6)
        ax.set_ylabel(name, fontsize=8)
        ax.grid(alpha=0.3)
    if sess.detector is not None:
        for c in sess.detector.candidates:
            for ax in axes:
                ax.axvline((c.peak_utc - start_utc) / 60.0, color="red", alpha=0.35, lw=0.8)
    if heatmap:
        ax = axes[-1]
        hx = [((h["start_time"] + h["end_time"]) / 2) / 60.0 for h in heatmap]
        hy = [h["value"] for h in heatmap]
        ax.plot(hx, hy, color="purple")
        ax.set_xlim(x[0], x[-1])
        ax.set_ylabel("yt heatmap", fontsize=8)
    axes[-1].set_xlabel("minutes from stream start")
    title = "".join(ch for ch in sess.title if ord(ch) < 0x2190)[:80].strip()  # DejaVu lacks emoji
    fig.suptitle(f"{sess.video_id} features (chat lag {lag:.1f}s)  {title}", fontsize=10)
    fig.tight_layout()
    png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(png, dpi=110)
    plt.close(fig)
