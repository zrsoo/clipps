"""Kick (kick.com) API helpers shared by the watcher, Kick HLS ingest and Kick chat.

Plain HTTP with a browser User-Agent, no login or cookies (verified 2026-12-06):
- `GET https://kick.com/api/v2/channels/<slug>` → channel id, chatroom.id, playback_url (AWS IVS master
  m3u8, per channel), livestream (null when offline; id, session_title, start_time UTC, is_live).
- `GET https://kick.com/api/v2/channels/<slug>/videos` → recent streams incl. the live one, each with
  `video.uuid` (the VOD at https://kick.com/<slug>/videos/<uuid>).

Config / CLI spelling: `kick:<slug>` in `channels`, `https://kick.com/<slug>` for `watch --video`.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/140.0 Safari/537.36")
API = "https://kick.com/api/v2"
WEB_API = "https://web.kick.com/api/v1"
PREFIX = "kick:"
_SLUG = r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}"
_URL_RE = re.compile(rf"^(?:https?://)?(?:www\.)?kick\.com/({_SLUG})/?(?:[?#].*)?$", re.I)
_RESERVED = {"api", "categories", "category", "browse", "following", "search", "video", "videos", "clips",
             "dashboard", "settings", "terms-of-service", "privacy-policy"}


class KickError(RuntimeError):
    pass


def kick_slug(spec: str) -> str | None:
    """`kick:<slug>` or a kick.com channel URL → lower-case slug; anything else → None."""
    s = spec.strip()
    if s.lower().startswith(PREFIX):
        slug = s[len(PREFIX):].strip().lstrip("@")
        return slug.lower() if re.fullmatch(_SLUG, slug) else None
    m = _URL_RE.match(s)
    if m and m.group(1).lower() not in _RESERVED:
        return m.group(1).lower()
    return None


def is_kick(spec: str) -> bool:
    return kick_slug(spec) is not None


def channel_url(slug: str) -> str:
    return f"https://kick.com/{slug}"


def vod_url(slug: str, video_uuid: str | None, t: int | None = None) -> str:
    """Kick VOD link at offset t (s from stream start); the channel page while the VOD id is unknown."""
    if not video_uuid:
        return channel_url(slug)
    return f"https://kick.com/{slug}/videos/{video_uuid}" + (f"?t={t}" if t is not None and t >= 0 else "")


def _utc(s: str | None) -> float | None:
    """Kick timestamps: '2026-12-05 19:52:34' (UTC, no zone) or ISO with Z / +00:00."""
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


@dataclass(slots=True)
class KickLive:
    slug: str
    channel_id: int
    chatroom_id: int
    livestream_id: int
    title: str
    start_utc: float | None
    playback_url: str
    viewers: int | None = None

    @property
    def video_id(self) -> str:
        """Session key / output dir name: one per Kick livestream."""
        return f"kick-{self.livestream_id}"


def client(proxy: str | None = None, timeout: float = 20) -> httpx.Client:
    return httpx.Client(headers={"User-Agent": UA, "Accept": "application/json"}, proxy=proxy,
                        timeout=timeout, follow_redirects=True)


def get_channel(slug: str, proxy: str | None = None) -> dict:
    with client(proxy) as c:
        r = c.get(f"{API}/channels/{slug}")
    if r.status_code == 404:
        raise KickError(f"kick channel {slug!r} not found")
    if r.status_code != 200:
        raise KickError(f"kick channel {slug!r}: HTTP {r.status_code}")
    return r.json()


def parse_live(slug: str, ch: dict) -> KickLive | None:
    ls = ch.get("livestream")
    if not ls or ls.get("is_live") is False or not ch.get("playback_url"):
        return None
    return KickLive(slug=slug, channel_id=int(ch["id"]), chatroom_id=int((ch.get("chatroom") or {}).get("id") or ch["id"]),
                    livestream_id=int(ls["id"]), title=ls.get("session_title") or "", start_utc=_utc(ls.get("start_time")),
                    playback_url=ch["playback_url"], viewers=ls.get("viewer_count"))


def channel_live(slug: str, proxy: str | None = None) -> KickLive | None:
    """The channel's current livestream, or None when offline."""
    return parse_live(slug, get_channel(slug, proxy))


def live_video_uuid(slug: str, livestream_id: int, proxy: str | None = None) -> str | None:
    """VOD uuid Kick assigns to a livestream (listed while still live). None if not found."""
    try:
        with client(proxy) as c:
            r = c.get(f"{API}/channels/{slug}/videos")
        if r.status_code != 200:
            return None
        for v in r.json() or []:
            if int(v.get("id") or 0) == int(livestream_id):
                return (v.get("video") or {}).get("uuid")
    except (httpx.HTTPError, ValueError, TypeError) as e:
        log.debug("kick videos %s: %s", slug, e)
    return None
