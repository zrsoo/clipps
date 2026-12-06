"""VOD cache for replay/eval: video (<=1080p H.264 + AAC) + metadata + chat replay, downloaded once."""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from ..youtube import extract, ydl_opts

log = logging.getLogger(__name__)

VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|/live/|/shorts/)([A-Za-z0-9_-]{11})|^([A-Za-z0-9_-]{11})$")
# MPEG-TS ring buffer → need H.264 for stream copy; AAC audio.
FORMAT = ("bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/"
          "b[height<={h}][vcodec^=avc1]/"
          "bv*[height<={h}]+ba/b[height<={h}]")


def parse_video_id(s: str) -> str | None:
    m = VIDEO_ID_RE.search(s.strip())
    return (m.group(1) or m.group(2)) if m else None


@dataclass
class VodMeta:
    video_id: str
    title: str
    channel: str
    channel_handle: str
    start_utc: float  # release_timestamp (actual stream start) else 0
    duration: float
    heatmap: list[dict]
    live_status: str | None

    @staticmethod
    def from_info(info: dict) -> "VodMeta":
        handle = info.get("uploader_id") or info.get("channel") or "unknown"
        if handle and not handle.startswith("@"):
            handle = "@" + handle.replace(" ", "")
        return VodMeta(
            video_id=info["id"], title=info.get("title") or "", channel=info.get("channel") or "",
            channel_handle=handle, start_utc=float(info.get("release_timestamp") or 0.0),
            duration=float(info.get("duration") or 0.0), heatmap=info.get("heatmap") or [],
            live_status=info.get("live_status"),
        )


def meta_path(cache: Path, vid: str) -> Path:
    return cache / f"{vid}.meta.json"


def video_path(cache: Path, vid: str) -> Path:
    return cache / f"{vid}.mp4"


def fetch_meta(vid: str, cache: Path, cookies: Path | None = None, proxy: str | None = None) -> VodMeta:
    p = meta_path(cache, vid)
    if p.exists():
        return VodMeta(**json.loads(p.read_text(encoding="utf-8")))
    info = extract(f"https://www.youtube.com/watch?v={vid}", ydl_opts(cookies, proxy))
    m = VodMeta.from_info(info)
    cache.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(m.__dict__, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return m


def fetch_video(vid: str, cache: Path, max_height: int = 1080, cookies: Path | None = None,
                proxy: str | None = None, url: str | None = None) -> Path:
    """Download the VOD once to cache/<vid>.mp4. `url` overrides the YouTube watch URL (Twitch VODs)."""
    import yt_dlp

    out = video_path(cache, vid)
    if out.exists():
        return out
    cache.mkdir(parents=True, exist_ok=True)
    opts = ydl_opts(cookies, proxy, skip_download=False,
                    format=FORMAT.format(h=max_height),
                    merge_output_format="mp4",
                    outtmpl=str(cache / f"{vid}.dl.%(ext)s"),
                    concurrent_fragment_downloads=8,
                    http_chunk_size=10 * 1024 * 1024,
                    retries=20, fragment_retries=50, continuedl=True)
    t = time.time()
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url or f"https://www.youtube.com/watch?v={vid}"])
    dl = cache / f"{vid}.dl.mp4"
    if not dl.exists():
        cands = sorted(cache.glob(f"{vid}.dl.*"))
        raise RuntimeError(f"download produced no mp4 for {vid}: {cands}")
    dl.replace(out)
    log.info("video %s: %.1f GB in %.0fs", vid, out.stat().st_size / 1e9, time.time() - t)
    return out


def main(argv: list[str] | None = None) -> int:
    from ..config import load_settings
    from ..logs import setup_logging
    from .chat import download_chat_replay

    ap = argparse.ArgumentParser(description="pre-fetch VOD video + chat replay into the cache")
    ap.add_argument("what", choices=["fetch", "chat", "video", "meta"])
    ap.add_argument("ids", nargs="+")
    a = ap.parse_args(argv)
    s = load_settings()
    setup_logging(s.resolve(s.logs_dir), verbose=True)
    cache = s.resolve(s.cache_dir)
    ck = s.ingest.cookies_file
    rc = 0
    for raw in a.ids:
        vid = parse_video_id(raw) or raw
        try:
            m = fetch_meta(vid, cache, ck, s.ingest.proxy)
            log.info("%s: %s | %.0f min | start_utc=%s", vid, m.title[:60], m.duration / 60, m.start_utc)
            if a.what in ("fetch", "chat"):
                download_chat_replay(vid, cache, m.duration, cookies=ck, proxy=s.ingest.proxy)
            if a.what in ("fetch", "video"):
                fetch_video(vid, cache, s.ingest.max_height, ck, s.ingest.proxy)
        except Exception as e:  # noqa: BLE001
            log.error("%s failed: %s: %s", vid, type(e).__name__, e)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
