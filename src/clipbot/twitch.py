"""Twitch (twitch.tv) helpers shared by the watcher, Twitch HLS ingest, Twitch chat and Twitch VOD replay.

No login, cookies or developer app: plain HTTP to Twitch's web GraphQL endpoint with the web player's public
Client-ID, the same route yt-dlp and streamlink use (verified 2026-12-06):
- `users(logins:[..]) { stream { id createdAt title viewersCount archiveVideo { id recordedAt } } }` →
  live check (stream is null when offline); archiveVideo is the VOD being recorded (null if VODs are off).
- `streamPlaybackAccessToken(channelName, params:{platform:"web",playerBackend:"mediaplayer",playerType:"site"})`
  → {value, signature} (valid ~20 min), then `usher.ttvnw.net/api/channel/hls/<login>.m3u8` → master playlist
  with up to 1080p60 H.264 + AAC renditions (anonymous viewers are capped at FULL_HD).
- `video(id) { recordedAt lengthSeconds title owner { login } }` → VOD metadata; offset 0 = recordedAt.
- `video(id) { comments(contentOffsetSeconds) }` → a page of ~50–60 chat messages starting at/just before
  the offset. Cursor paging fails Twitch's integrity check without a browser token, offset paging does not.

Config / CLI spelling: `twitch:<login>` in `channels`, `https://www.twitch.tv/<login>` for `watch --video`,
`https://www.twitch.tv/videos/<id>` (or `twitch:v<id>`) for `replay`.
"""
from __future__ import annotations

import datetime as dt
import logging
import random
import re
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/140.0 Safari/537.36")
CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # Twitch web player's public Client-ID
GQL = "https://gql.twitch.tv/gql"
USHER = "https://usher.ttvnw.net/api/channel/hls/{login}.m3u8"
PREFIX = "twitch:"
_LOGIN = r"[A-Za-z0-9_]{2,25}"
_URL_RE = re.compile(rf"^(?:https?://)?(?:www\.|m\.)?twitch\.tv/({_LOGIN})/?(?:[?#].*)?$", re.I)
_VOD_RE = re.compile(r"^(?:https?://)?(?:www\.|m\.)?twitch\.tv/(?:[A-Za-z0-9_]+/)?(?:videos?|v)/(\d+)(?:[/?#].*)?$", re.I)
_RESERVED = {"directory", "videos", "settings", "subscriptions", "inventory", "wallet", "search", "downloads",
             "jobs", "p", "turbo", "friends", "messages", "drops", "following", "login", "signup"}


class TwitchError(RuntimeError):
    pass


# ------------------------------------------------------------------ spec parsing

def twitch_login(spec: str) -> str | None:
    """`twitch:<login>` or a twitch.tv channel URL → lower-case login; anything else → None."""
    s = spec.strip()
    if s.lower().startswith(PREFIX):
        login = s[len(PREFIX):].strip().lstrip("@")
        return login.lower() if re.fullmatch(_LOGIN, login) else None
    m = _URL_RE.match(s)
    if m and m.group(1).lower() not in _RESERVED:
        return m.group(1).lower()
    return None


def is_twitch(spec: str) -> bool:
    return twitch_login(spec) is not None


def twitch_vod_id(spec: str) -> str | None:
    """`https://www.twitch.tv/videos/<id>`, `twitch:v<id>` or a `twitch-v<id>` cache key → the numeric VOD id."""
    s = spec.strip()
    m = re.fullmatch(r"(?:twitch:|twitch-)v(\d+)", s, re.I)
    if m:
        return m.group(1)
    m = _VOD_RE.match(s)
    return m.group(1) if m else None


def vod_key(vod_id: str) -> str:
    """Cache key / output dir name of a Twitch VOD replay."""
    return f"twitch-v{vod_id}"


def channel_url(login: str) -> str:
    return f"https://www.twitch.tv/{login}"


def fmt_t(seconds: int) -> str:
    """Twitch's `?t=` format: 1h02m03s → '1h2m3s'."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return (f"{h}h" if h else "") + (f"{m}m" if h or m else "") + f"{s}s"


def vod_url(vod_id: str | None, t: int | None = None, login: str | None = None) -> str:
    """Twitch VOD link at offset t (s from VOD start); the channel page when there is no VOD."""
    if not vod_id:
        return channel_url(login) if login else "https://www.twitch.tv"
    return f"https://www.twitch.tv/videos/{vod_id}" + (f"?t={fmt_t(t)}" if t is not None and t >= 0 else "")


def utc(s: str | None) -> float | None:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


# ------------------------------------------------------------------ GraphQL

def client(proxy: str | None = None, timeout: float = 20) -> httpx.Client:
    return httpx.Client(headers={"Client-ID": CLIENT_ID, "User-Agent": UA}, proxy=proxy, timeout=timeout,
                        follow_redirects=True)


def gql(query: str, variables: dict | None = None, proxy: str | None = None, c: httpx.Client | None = None) -> dict:
    """POST one GraphQL query; returns `data`. Raises TwitchError on HTTP or GraphQL errors."""
    own = c is None
    c = c or client(proxy)
    try:
        r = c.post(GQL, json={"query": query, "variables": variables or {}})
    finally:
        if own:
            c.close()
    if r.status_code != 200:
        raise TwitchError(f"twitch gql HTTP {r.status_code}")
    j = r.json()
    if j.get("errors"):
        raise TwitchError(f"twitch gql: {'; '.join(str(e.get('message')) for e in j['errors'])[:300]}")
    return j.get("data") or {}


LIVE_Q = ("query($l:[String!]){users(logins:$l){id login displayName stream{id createdAt title viewersCount "
          "archiveVideo{id recordedAt}}}}")
TOKEN_Q = ('query($l:String!){streamPlaybackAccessToken(channelName:$l,params:{platform:"web",'
           'playerBackend:"mediaplayer",playerType:"site"}){value signature}}')
VIDEO_Q = ("query($id:ID!){video(id:$id){id title lengthSeconds recordedAt createdAt broadcastType status "
           "owner{id login displayName}}}")
COMMENTS_Q = ("query($id:ID!,$o:Int){video(id:$id){comments(contentOffsetSeconds:$o){edges{node{id "
              "contentOffsetSeconds createdAt commenter{id login} message{fragments{text}}}}}}}")


@dataclass(slots=True)
class TwitchLive:
    login: str
    user_id: str
    stream_id: str
    title: str
    start_utc: float | None
    viewers: int | None = None
    vod_id: str | None = None  # archive VOD being recorded (None when the channel doesn't save VODs)
    vod_start_utc: float | None = None  # its recordedAt = VOD offset 0

    @property
    def video_id(self) -> str:
        """Session key / output dir name: one per Twitch stream (broadcast)."""
        return f"twitch-{self.stream_id}"


def parse_live(login: str, user: dict | None) -> TwitchLive | None:
    """One `users[]` entry of LIVE_Q → TwitchLive, or None when the user is unknown/offline."""
    if not user or not user.get("stream"):
        return None
    st = user["stream"]
    av = st.get("archiveVideo") or {}
    return TwitchLive(login=(user.get("login") or login).lower(), user_id=str(user.get("id") or ""),
                      stream_id=str(st["id"]), title=st.get("title") or "", start_utc=utc(st.get("createdAt")),
                      viewers=st.get("viewersCount"), vod_id=str(av["id"]) if av.get("id") else None,
                      vod_start_utc=utc(av.get("recordedAt")))


def channels_live(logins: list[str], proxy: str | None = None) -> dict[str, TwitchLive | None]:
    """Live status of up to ~100 channels in one request: {login: TwitchLive | None}."""
    if not logins:
        return {}
    data = gql(LIVE_Q, {"l": logins}, proxy)
    users = data.get("users") or []
    out: dict[str, TwitchLive | None] = {}
    for login, u in zip(logins, users):  # users[] is parallel to logins (null for unknown logins)
        out[login] = parse_live(login, u)
    return out


def channel_live(login: str, proxy: str | None = None) -> TwitchLive | None:
    """The channel's current stream, or None when offline. TwitchError if the login doesn't exist."""
    data = gql(LIVE_Q, {"l": [login]}, proxy)
    users = data.get("users") or [None]
    if users[0] is None:
        raise TwitchError(f"twitch channel {login!r} not found")
    return parse_live(login, users[0])


def playback_url(login: str, proxy: str | None = None) -> str:
    """Tokenized usher master playlist URL for a live channel (H.264 renditions only)."""
    data = gql(TOKEN_Q, {"l": login}, proxy)
    tok = data.get("streamPlaybackAccessToken")
    if not tok or not tok.get("value"):
        raise TwitchError(f"no playback token for {login!r} (offline?)")
    params = {"sig": tok["signature"], "token": tok["value"], "allow_source": "true", "allow_audio_only": "true",
              "fast_bread": "true", "player_backend": "mediaplayer", "playlist_include_framerate": "true",
              "supported_codecs": "h264", "p": str(random.randint(1_000_000, 9_999_999))}
    return str(httpx.URL(USHER.format(login=login), params=params))


@dataclass(slots=True)
class TwitchVideo:
    vod_id: str
    title: str
    login: str
    display_name: str
    start_utc: float  # recordedAt (offset 0)
    duration: float
    status: str | None
    broadcast_type: str | None


def video_meta(vod_id: str, proxy: str | None = None) -> TwitchVideo:
    v = gql(VIDEO_Q, {"id": vod_id}, proxy).get("video")
    if not v:
        raise TwitchError(f"twitch VOD {vod_id} not found (deleted, expired or subscriber-only)")
    owner = v.get("owner") or {}
    return TwitchVideo(vod_id=str(v["id"]), title=v.get("title") or "", login=(owner.get("login") or "").lower(),
                       display_name=owner.get("displayName") or owner.get("login") or "",
                       start_utc=utc(v.get("recordedAt") or v.get("createdAt")) or 0.0,
                       duration=float(v.get("lengthSeconds") or 0), status=v.get("status"),
                       broadcast_type=v.get("broadcastType"))
