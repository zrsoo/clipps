"""Twitch VOD cache for replay: metadata (GQL), video (yt-dlp) and chat replay (GQL), downloaded once.

Cache layout matches the YouTube one (ingest/vod.py, ingest/chat.py) under the key `twitch-v<id>`:
`<key>.meta.json`, `<key>.mp4`, `<key>.chat.jsonl` (ts = seconds from VOD start). VOD offset 0 is the
video's recordedAt, so content UTC = recordedAt + offset, the same axis live chat timestamps use.

Chat replay: `video.comments(contentOffsetSeconds)` returns a page of ~50–60 messages starting at or just
before the offset; cursor paging needs a browser integrity token, so pages are chained by offset (next
offset = the last offset seen; +1 s when a page doesn't advance) and de-duplicated by message id. Chained
paging matched a second-by-second sweep exactly, and 617 of 624 messages seen live on a 130k-viewer stream
were in the VOD replay (2026-12-06). Twitch's pages vary a little between runs (a 5.6 h VOD gave 50.3k and
48.5k messages; per-minute counts differ both ways), which is noise for rate-based detection features.
Measured: ~1.4k requests and ~3 min with 2 workers for 5.6 h of a 45k-viewer stream. The VOD is split into shards fetched in parallel; each shard keeps only
messages inside its own [start, end) so shard edges neither drop nor duplicate messages.

Throttling: under load Twitch answers comment queries with an *empty* page instead of an error (8 parallel
workers lost ~85% of a 5.6 h VOD's chat that way). An empty page is therefore retried with backoff and
only taken as "no more chat" once EMPTY_RETRIES retries in a row stay empty; parallelism is kept low.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from .. import twitch
from .chat import ChatEvent, chat_cache_path
from .vod import VodMeta, fetch_video, meta_path

log = logging.getLogger(__name__)
_CHEER = re.compile(r"(?i)(?:^|\s)cheer(\d{1,6})(?=\s|$)")
SHARD_S = 900.0
WORKERS = 2
EMPTY_RETRIES = 4  # empty-page retries (backoff 1, 2, 4, 8 s) before concluding the chat has ended there


def fetch_meta(vod_id: str, cache: Path, proxy: str | None = None) -> VodMeta:
    key = twitch.vod_key(vod_id)
    p = meta_path(cache, key)
    if p.exists():
        return VodMeta(**json.loads(p.read_text(encoding="utf-8")))
    v = twitch.video_meta(vod_id, proxy)
    if v.status == "RECORDING":
        log.warning("twitch VOD %s is still recording: replaying what exists so far", vod_id)
    m = VodMeta(video_id=key, title=v.title, channel=v.display_name, channel_handle=v.login or "twitch",
                start_utc=v.start_utc, duration=v.duration, heatmap=[], live_status=v.status)
    if v.status != "RECORDING":  # a recording VOD keeps growing: don't cache its length
        cache.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(m.__dict__, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
    return m


def fetch_vod_video(vod_id: str, cache: Path, max_height: int = 1080, proxy: str | None = None) -> Path:
    return fetch_video(twitch.vod_key(vod_id), cache, max_height, None, proxy,
                       url=f"https://www.twitch.tv/videos/{vod_id}")


def comment_event(node: dict) -> ChatEvent | None:
    """A GQL comment node → ChatEvent with ts = seconds from VOD start. `cheerN` → superchat at $0.01/bit."""
    if not isinstance(node, dict) or node.get("contentOffsetSeconds") is None:
        return None
    frags = ((node.get("message") or {}).get("fragments")) or []
    text = "".join(str(f.get("text") or "") for f in frags if isinstance(f, dict))
    author = (node.get("commenter") or {}).get("id") or (node.get("commenter") or {}).get("login") or "?"
    ts = float(node["contentOffsetSeconds"])
    bits = sum(int(b) for b in _CHEER.findall(text))
    if bits:
        return ChatEvent(ts, str(author), text, "superchat", round(bits * 0.01, 2))
    return ChatEvent(ts, str(author), text, "text")


class _Pager:
    def __init__(self, vod_id: str, proxy: str | None):
        self.vod_id = vod_id
        self.proxy = proxy
        self._local = threading.local()
        self.requests = 0
        self.stalls = 0  # pages that didn't advance (a single second with more messages than a page)
        self.throttled = 0  # empty pages retried
        self.empty_retries = EMPTY_RETRIES
        self._lock = threading.Lock()

    def _client(self) -> httpx.Client:
        c = getattr(self._local, "c", None)
        if c is None:
            c = self._local.c = twitch.client(self.proxy)
        return c

    def page(self, offset: int) -> list[dict]:
        """One page; an empty page (Twitch's throttling answer) is retried with backoff before it counts."""
        for k in range(self.empty_retries + 1):
            nodes = self._page_once(offset)
            if nodes or k == self.empty_retries:
                return nodes
            with self._lock:
                self.throttled += 1
            time.sleep(2 ** k)
        return []

    def _page_once(self, offset: int) -> list[dict]:
        for attempt in range(6):
            try:
                data = twitch.gql(twitch.COMMENTS_Q, {"id": self.vod_id, "o": int(offset)}, c=self._client())
                with self._lock:
                    self.requests += 1
                video = data.get("video")
                if video is None:
                    raise twitch.TwitchError(f"twitch VOD {self.vod_id} not found")
                return [e["node"] for e in ((video.get("comments") or {}).get("edges") or []) if e.get("node")]
            except (httpx.HTTPError, twitch.TwitchError, ValueError) as e:
                if "not found" in str(e) or attempt == 5:
                    raise
                time.sleep(min(30.0, 1.5 * 2 ** attempt))
        return []

    def shard(self, a: float, b: float) -> list[dict]:
        """All comments with a <= offset < b."""
        got: dict[str, dict] = {}
        o = int(a)
        while o < b:
            nodes = self.page(o)
            if not nodes:
                break
            for n in nodes:
                off = n.get("contentOffsetSeconds")
                if off is not None and a <= off < b and n.get("id"):
                    got[n["id"]] = n
            last = max(int(n.get("contentOffsetSeconds") or 0) for n in nodes)
            if last > o:
                o = last
            elif last < o:  # the page ends before o: no messages after it (end of the chat)
                break
            else:
                with self._lock:
                    self.stalls += 1
                o += 1
        return list(got.values())


def download_chat_replay(vod_id: str, cache: Path, duration_s: float, proxy: str | None = None,
                         workers: int = WORKERS, shard_s: float = SHARD_S) -> Path:
    """Fetch the full chat replay once into cache/twitch-v<id>.chat.jsonl (ts = seconds from VOD start)."""
    key = twitch.vod_key(vod_id)
    out = chat_cache_path(cache, key)
    if out.exists():
        return out
    cache.mkdir(parents=True, exist_ok=True)
    dur = max(float(duration_s or 0), 1.0)
    bounds = [(a, min(a + shard_s, dur + 1)) for a in _frange(0.0, dur + 1, shard_s)]
    pager = _Pager(vod_id, proxy)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="twitch-chat") as ex:
        parts = list(ex.map(lambda ab: pager.shard(*ab), bounds))
    evs = [e for nodes in parts for n in nodes if (e := comment_event(n)) is not None]
    evs.sort(key=lambda e: e.ts_utc)
    tmp = out.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for e in evs:
            f.write(e.to_json() + "\n")
    tmp.replace(out)
    log.info("twitch chat v%s: %d msgs, %d requests, %d stalled pages, %d throttled retries, %.0fs", vod_id,
             len(evs), pager.requests, pager.stalls, pager.throttled, time.time() - t0)
    return out


def _frange(a: float, b: float, step: float):
    x = a
    while x < b:
        yield x
        x += step
