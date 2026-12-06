"""KickChatSource: Kick live chat over Centrifugo (websocket, JSON protocol), emitting ChatEvents.

Same surface as LiveChatSource (events(), stop(), connected, last_ok, n_events, reconnects, backend).
Kick dropped Pusher; the guest flow (no login, verified 2026-12-06):
1. POST web.kick.com/api/v1/realtime/auth/connection {"client_id": uuid4} → data.token (guest JWT).
2. POST web.kick.com/api/v1/realtime/channels/<channel_id>/chat/connection → websocket URL (region varies;
   the default below is only a fallback).
3. ws: {"id":1,"connect":{"token":..,"name":"js"}} → reply has ttl/ping/pong. The server pings with `{}`
   (answered with `{}`); several replies/pushes may share one frame, newline-separated.
4. {"id":N,"subscribe":{"channel":"chatrooms.<chatroom_id>.v2"}} (chat) and "chatroom_<id>" /
   "chatrooms.<id>" (subscription / gift / Kicks events). Pushes arrive as push.pub.data =
   {"event": "App\\Events\\ChatMessageEvent", "data": "<json string>"}.
Before the connection ttl runs out a fresh token is sent with a `refresh` command; any failure closes the
socket and reconnects with exponential backoff. After a reconnect the last ~25 messages from
/api/v1/chat/<channel_id>/history are replayed (deduplicated by message id) to cover the hole.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
import uuid
from collections import OrderedDict
from typing import AsyncIterator

import httpx

from .. import kick
from .chat import ChatEvent, _put_nowait

log = logging.getLogger(__name__)

DEFAULT_WS = "wss://realtime.us-west-2.platform.kick.com/connection/websocket"
CHAT_EVENT = "ChatMessageEvent"
SUB_USD = 5.0  # rough USD per Kick subscription (sc_usd is 5% of the score; precision is not critical)
KICK_USD = 0.01  # 1 Kick ≈ 1 US cent


def _utc(s) -> float | None:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def _json(x):
    if isinstance(x, (str, bytes)):
        try:
            return json.loads(x)
        except ValueError:
            return None
    return x


def message_event(d: dict, now: float | None = None) -> ChatEvent | None:
    """A Kick chat message dict (websocket ChatMessageEvent payload or a /history item) → ChatEvent."""
    if not isinstance(d, dict):
        return None
    sender = d.get("sender") or {}
    text = d.get("content")
    if text is None or not sender:
        return None
    author = sender.get("id") or sender.get("slug") or sender.get("username") or "?"
    ts = _utc(d.get("created_at")) or (now if now is not None else time.time())
    return ChatEvent(ts, str(author), str(text), "text")


def paid_event(name: str, d: dict, now: float | None = None) -> ChatEvent | None:
    """Subscription / gifted subs / Kicks gifts → membership / superchat ChatEvents with a rough USD amount."""
    if not isinstance(d, dict):
        return None
    now = now if now is not None else time.time()
    ts = _utc(d.get("created_at")) or now
    if name.endswith("GiftedSubscriptionsEvent"):
        n = len(d.get("gifted_usernames") or []) or int(d.get("gifted_count") or 1)
        who = d.get("gifter_username") or "?"
        return ChatEvent(ts, str(who), f"gifted {n} subs", "membership", round(n * SUB_USD, 2))
    if name.endswith("SubscriptionEvent") or name.endswith("ChannelSubscriptionEvent"):
        who = d.get("username") or (d.get("user") or {}).get("username") or "?"
        return ChatEvent(ts, str(who), "subscribed", "membership", SUB_USD)
    if "Kicks" in name or name.endswith("KicksGifted"):
        g = d.get("gift") or {}
        amt = g.get("amount") or d.get("amount")
        who = (d.get("sender") or {}).get("id") or (d.get("sender") or {}).get("username") or "?"
        try:
            usd = round(float(amt) * KICK_USD, 2)
        except (TypeError, ValueError):
            usd = None
        return ChatEvent(ts, str(who), d.get("message") or g.get("name") or "kicks", "superchat", usd)
    return None


def parse_frame(raw: str, now: float | None = None) -> tuple[list[ChatEvent], list[str | None], list[dict], bool]:
    """One websocket frame → (events, message ids parallel to events, command replies, server ping?)."""
    evs: list[ChatEvent] = []
    ids: list[str | None] = []
    replies: list[dict] = []
    ping = False
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _json(line)
        if m == {}:
            ping = True
            continue
        if not isinstance(m, dict):
            continue
        if "id" in m:
            replies.append(m)
            continue
        pub = (m.get("push") or {}).get("pub")
        if not pub:
            continue
        d = _json(pub.get("data"))
        if not isinstance(d, dict):
            continue
        name = str(d.get("event") or (pub.get("tags") or {}).get("event") or "")
        payload = _json(d.get("data")) if "data" in d else d
        if name.endswith(CHAT_EVENT):
            ev = message_event(payload, now)
            mid = payload.get("id") if isinstance(payload, dict) else None
        else:
            ev = paid_event(name, payload, now)
            mid = None
        if ev is not None:
            evs.append(ev)
            ids.append(str(mid) if mid else None)
    return evs, ids, replies, ping


def _refresh_at(res: dict) -> float | None:
    """When to refresh the connection token: 2 min before ttl (at half-life for short ttls)."""
    if not res.get("expires") or not res.get("ttl"):
        return None
    ttl = float(res["ttl"])
    return time.time() + max(ttl - 120, ttl / 2)


class _Seen:
    """Bounded set of recent message ids (dedupes the history backfill against live pushes)."""

    def __init__(self, n: int = 2000):
        self.n = n
        self._d: OrderedDict[str, None] = OrderedDict()

    def add(self, k: str | None) -> bool:
        """True if new."""
        if not k:
            return True
        if k in self._d:
            return False
        self._d[k] = None
        if len(self._d) > self.n:
            self._d.popitem(last=False)
        return True


class _Closed(Exception):
    pass


class KickChatSource:
    def __init__(self, slug: str, channel_id: int, chatroom_id: int, proxy: str | None = None,
                 backoff_min: float = 2, backoff_max: float = 60):
        self.slug = slug
        self.channel_id = int(channel_id)
        self.chatroom_id = int(chatroom_id)
        self.proxy = proxy
        self.backoff = (backoff_min, backoff_max)
        self.last_ok = time.time()
        self.connected = False
        self.backend = "kick-centrifugo"
        self.n_events = 0
        self.reconnects = 0
        self.backfilled = 0
        self._stop = asyncio.Event()
        self._seen = _Seen()
        self._client_id = str(uuid.uuid4())
        self._last_frame = time.time()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------ http
    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers={"User-Agent": kick.UA, "Accept": "application/json",
                                          "Origin": "https://kick.com", "Referer": "https://kick.com/"},
                                 proxy=self.proxy, timeout=20, follow_redirects=True)

    async def _token(self, http: httpx.AsyncClient) -> str:
        r = await http.post(f"{kick.WEB_API}/realtime/auth/connection", json={"client_id": self._client_id})
        r.raise_for_status()
        return r.json()["data"]["token"]

    async def _ws_url(self, http: httpx.AsyncClient) -> str:
        try:
            r = await http.post(f"{kick.WEB_API}/realtime/channels/{self.channel_id}/chat/connection",
                                json={"client": {"id": self._client_id, "type": "web"},
                                      "capabilities": {"accepted_providers": [{"provider": "pusher"},
                                                                              {"provider": "centrifugo"}]}})
            r.raise_for_status()
            for c in (r.json().get("data") or {}).get("connections") or []:
                url = (c.get("credentials") or {}).get("url")
                if c.get("provider") == "centrifugo" and url:
                    return url
        except (httpx.HTTPError, ValueError, KeyError) as e:
            log.debug("kick chat %s: chat/connection failed (%s); using default ws", self.slug, e)
        return DEFAULT_WS

    async def _history(self, http: httpx.AsyncClient) -> list[tuple[ChatEvent, str | None]]:
        try:
            r = await http.get(f"{kick.WEB_API}/chat/{self.channel_id}/history")
            r.raise_for_status()
            msgs = (r.json().get("data") or {}).get("messages") or []
        except (httpx.HTTPError, ValueError) as e:
            log.debug("kick chat %s: history failed: %s", self.slug, e)
            return []
        out = []
        for m in msgs:
            ev = message_event(m)
            if ev is not None:
                out.append((ev, str(m.get("id")) if m.get("id") else None))
        out.sort(key=lambda x: x[0].ts_utc)
        return out

    # ------------------------------------------------------------------ main loop
    async def events(self) -> AsyncIterator[ChatEvent]:
        q: asyncio.Queue = asyncio.Queue(maxsize=10000)
        task = asyncio.create_task(self._run(q), name=f"kick-chat-{self.slug}")
        try:
            while True:
                yield await q.get()
        finally:
            self.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _emit(self, q: asyncio.Queue, ev: ChatEvent, mid: str | None) -> bool:
        if not self._seen.add(mid):
            return False
        self.n_events += 1
        _put_nowait(q, ev)
        return True

    async def _run(self, q: asyncio.Queue) -> None:
        delay = self.backoff[0]
        while not self._stop.is_set():
            t0 = time.time()
            try:
                await self._session(q)
                log.info("kick chat %s: socket closed", self.slug)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("kick chat %s error: %s: %s (retry in %.0fs)", self.slug, type(e).__name__,
                            str(e)[:200], delay)
            self.connected = False
            if self._stop.is_set():
                return
            self.reconnects += 1
            if time.time() - t0 > 120:  # a long healthy session resets the backoff
                delay = self.backoff[0]
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, self.backoff[1])

    async def _session(self, q: asyncio.Queue) -> None:
        import websockets

        async with self._http() as http:
            token = await self._token(http)
            url = await self._ws_url(http)
            kw = {"proxy": self.proxy} if self.proxy else {}
            self._last_frame = time.time()
            async with websockets.connect(url, origin="https://kick.com", user_agent_header=kick.UA,
                                          open_timeout=20, ping_interval=None, max_size=2**22, **kw) as ws:
                await ws.send(json.dumps({"id": 1, "connect": {"token": token, "name": "js"}}))
                res = await self._await_reply(ws, q, 1, timeout=20)
                c = res.get("connect") or {}
                ping_s = float(c.get("ping") or 25)
                refresh_at = _refresh_at(c)
                chans = [f"chatrooms.{self.chatroom_id}.v2", f"chatroom_{self.chatroom_id}",
                         f"chatrooms.{self.chatroom_id}"]
                for i, ch in enumerate(chans, 2):
                    await ws.send(json.dumps({"id": i, "subscribe": {"channel": ch}}))
                await self._await_reply(ws, q, 2, timeout=20)  # the chat channel must succeed
                self.connected = True
                self.last_ok = time.time()  # connected; an idle chat is not an outage
                log.info("kick chat %s: connected (%s, chatroom %d)", self.slug, url.split("/")[2], self.chatroom_id)
                if self.reconnects:
                    n = sum(self._emit(q, ev, mid) for ev, mid in await self._history(http))
                    self.backfilled += n
                    if n:
                        log.info("kick chat %s: backfilled %d messages after reconnect", self.slug, n)
                next_id = 2 + len(chans)
                while not self._stop.is_set():
                    if refresh_at and time.time() >= refresh_at:
                        tok = await self._token(http)
                        await ws.send(json.dumps({"id": next_id, "refresh": {"token": tok}}))
                        r = await self._await_reply(ws, q, next_id, timeout=20)
                        rr = r.get("refresh") or {}
                        refresh_at = _refresh_at(rr)
                        next_id += 1
                        log.info("kick chat %s: token refreshed", self.slug)
                    try:
                        wait = 5.0 if refresh_at is None else max(0.05, min(5.0, refresh_at - time.time()))
                        raw = await asyncio.wait_for(ws.recv(), timeout=wait)
                    except asyncio.TimeoutError:
                        if time.time() - self._last_frame > ping_s * 2 + 10:
                            raise _Closed(f"no frames for {ping_s * 2 + 10:.0f}s")
                        continue
                    await self._handle(ws, q, raw)

    async def _handle(self, ws, q: asyncio.Queue, raw) -> list[dict]:
        self._last_frame = time.time()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        evs, ids, replies, ping = parse_frame(raw)
        if ping:
            await ws.send("{}")
        for ev, mid in zip(evs, ids):
            self._emit(q, ev, mid)
        if evs or ping:
            self.last_ok = time.time()
        for r in replies:
            if r.get("error"):
                log.debug("kick chat %s: command %s failed: %s", self.slug, r.get("id"), r["error"])
        return replies

    async def _await_reply(self, ws, q: asyncio.Queue, cmd_id: int, timeout: float) -> dict:
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if left <= 0:
                raise _Closed(f"no reply to command {cmd_id}")
            raw = await asyncio.wait_for(ws.recv(), timeout=left)
            for r in await self._handle(ws, q, raw):
                if r.get("id") == cmd_id:
                    if r.get("error"):
                        raise _Closed(f"centrifugo error on command {cmd_id}: {r['error']}")
                    return r
