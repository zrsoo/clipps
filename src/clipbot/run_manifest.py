"""run.json: config hash, versions, encoder, lag history, totals."""
from __future__ import annotations

import importlib.metadata as md
import platform
import sys
import time

from . import __version__


def _v(p: str) -> str:
    try:
        return md.version(p)
    except md.PackageNotFoundError:
        return "missing"


def write_manifest(sess, stats: dict) -> None:
    from .media import detect_encoder, ffmpeg_version

    try:
        enc = detect_encoder(sess.s.render.encoder)[0].name if sess.render_enabled and sess.judge_enabled else None
    except Exception:  # noqa: BLE001
        enc = None
    try:
        ffv = ffmpeg_version()[0]
    except Exception:  # noqa: BLE001
        ffv = None
    det = sess.detector
    runner = getattr(sess, "runner", None)
    m = {
        "video_id": sess.video_id, "channel": sess.channel, "title": sess.title, "mode": sess.mode,
        "session_start_utc": sess.session_start_utc, "session_end_utc": sess.t_now,
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "config_hash": sess.s.config_hash(), "config": sess.s.model_dump(mode="json"),
        "versions": {"clipbot": __version__, "python": platform.python_version(), "platform": sys.platform,
                     "yt-dlp": _v("yt-dlp"), "faster-whisper": _v("faster-whisper"),
                     "claude-agent-sdk": _v("claude-agent-sdk"), "anthropic": _v("anthropic"), "ffmpeg": ffv},
        "encoder": enc, "judge_backend": sess.s.judge.backend if sess.judge_enabled else None,
        "lag_history": det.lag.history if det else [], "stats": stats,
        "totals": runner.totals if runner else {}, "rss": getattr(sess, "rss_history", []),
    }
    sess.store.write_run(m)
