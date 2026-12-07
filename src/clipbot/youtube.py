"""yt-dlp wrappers shared by watcher, ingest, eval, doctor."""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

BOT_CHECK_MARKERS = ("confirm you", "not a bot", "sign in to confirm")


class BotCheckError(RuntimeError):
    """YouTube asked to confirm we're not a bot: cookies (secrets/cookies.txt) needed."""


class NotLiveError(RuntimeError):
    pass


def is_bot_check(e: BaseException) -> bool:
    s = str(e).lower()
    return any(m in s for m in BOT_CHECK_MARKERS)


def ydl_opts(cookies_file: Path | None = None, proxy: str | None = None, **extra: Any) -> dict[str, Any]:
    o: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "socket_timeout": 20,
        "logger": _YdlLogger(),
    }
    if cookies_file is not None and Path(cookies_file).is_file():
        o["cookiefile"] = str(cookies_file)  # contents are never logged
    if proxy:
        o["proxy"] = proxy
    from .media import find_tool

    ff = find_tool("ffmpeg")
    if ff:  # don't depend on PATH (winget installs only reach PATH in new shells)
        o["ffmpeg_location"] = str(ff.parent)
    js = js_runtimes()
    if js:
        o["js_runtimes"] = {name: {} for name in js}
    o.update(extra)
    return o


def js_runtimes() -> list[str]:
    return [n for n in ("deno", "node", "bun") if shutil.which(n)]


class _YdlLogger:
    def debug(self, msg: str) -> None:
        if not msg.startswith("[debug] "):
            log.debug("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        log.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        log.debug("yt-dlp error: %s", msg)


def extract(url: str, opts: dict[str, Any], process: bool = True) -> dict[str, Any]:
    import yt_dlp

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False, process=process)
            return ydl.sanitize_info(info) if process else info
    except yt_dlp.utils.DownloadError as e:
        if is_bot_check(e):
            raise BotCheckError(str(e)) from e
        msg = str(e).lower()
        if "not currently live" in msg or "will begin" in msg or "premieres in" in msg:
            raise NotLiveError(str(e)) from e
        raise


def channel_live_video(handle: str, opts: dict[str, Any]) -> tuple[str, dict] | None:
    """Return (video_id, info) if the channel is live right now, else None."""
    url = f"https://www.youtube.com/{handle}/live"
    try:
        info = extract(url, opts, process=False)
    except NotLiveError:
        return None
    if info.get("_type") == "url" and info.get("url"):
        try:
            info = extract(info["url"], opts, process=False)
        except NotLiveError:  # /live resolves to an upcoming scheduled event
            return None
        except BotCheckError:
            # /live still names the stream, only the video lookup is bot-checked (it comes and goes): report
            # it unverified and let the session's own resolve retry. The caller avoids restarting a session
            # on an unverified id that just ended (an ended or upcoming stream).
            m = re.search(r"[?&]v=([\w-]{11})", info["url"])
            vid = info.get("id") or (m.group(1) if m else None)
            if not vid:
                raise
            return vid, {"title": info.get("title") or "", "_unverified": True}
    if info.get("live_status") == "is_live" and info.get("id"):
        return info["id"], info
    return None
