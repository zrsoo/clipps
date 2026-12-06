"""TwitchChatSource: Twitch live chat over anonymous IRC-over-websocket, emitting ChatEvents.

Same surface as LiveChatSource / KickChatSource (events(), stop(), connected, last_ok, n_events, reconnects,
backend). Read-only guest login, no account (verified 2026-12-06):
  wss://irc-ws.chat.twitch.tv:443 → `CAP REQ :twitch.tv/tags twitch.tv/commands`, `PASS SCHMOOPIIE`,
  `NICK justinfan<digits>`, `JOIN #<login>`.
- PRIVMSG → text event at `tmi-sent-ts` (server UTC, ms). A `bits` tag (cheer) → superchat at $0.01 per bit.
- USERNOTICE sub / resub / subgift / primepaidupgrade … → membership events at rough USD by tier. A mass gift
  (`submysterygift`) is followed by one `subgift` per recipient, so only the `subgift`s are counted.
- The server sends `PING` (answered with `PONG`) and may send `RECONNECT`; we also PING when idle and
  reconnect with exponential backoff if nothing arrives for IDLE_TIMEOUT_S. Twitch has no chat-history
  endpoint for guests, so messages during a reconnect are lost (they still come back in the VOD replay).
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import AsyncIterator

from .chat import ChatEvent, _put_nowait

log = logging.getLogger(__name__)

WS_URL = "wss://irc-ws.chat.twitch.tv:443"
BIT_USD = 0.01
SUB_USD = {"1000": 5.0, "2000": 10.0, "3000": 25.0, "Prime": 5.0}
SUB_IDS = {"sub", "resub", "subgift", "primepaidupgrade", "giftpaidupgrade", "anongiftpaidupgrade"}
PING_EVERY_S = 60.0
IDLE_TIMEOUT_S = 150.0
_LINE = re.compile(r"^(?:@(?P<tags>\S+) )?(?::(?P<prefix>\S+) )?(?P<cmd>[A-Z0-9]+)(?: (?P<params>.*))?$")
_UNESCAPE = {"\\s": " ", "\\:": ";", "\\\\": "\\", "\\r": "\r", "\\n": "\n"}


def _unescape(v: str) -> str:
    return re.sub(r"\\[s:\\rn]", lambda m: _UNESCAPE[m.group(0)], v)


def parse_tags(raw: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for kv in (raw or "").split(";"):
        if "=" in kv:
            k, v = kv.split("=", 1)
            out[k] = _unescape(v)
    return out


def parse_line(line: str, now: float | None = None) -> tuple[str, ChatEvent | None]:
    """One IRC line → (command, ChatEvent or None)."""
    m = _LINE.match(line.strip())
    if not m:
        return "", None
    cmd = m.group("cmd")
    if cmd not in ("PRIVMSG", "USERNOTICE"):
        return cmd, None
    tags = parse_tags(m.group("tags"))
    params = m.group("params") or ""
    text = params.split(" :", 1)[1] if " :" in params else ""
    if text.startswith("\x01ACTION ") and text.endswith("\x01"):  # /me
        text = text[8:-1]
    try:
        ts = int(tags["tmi-sent-ts"]) / 1000.0
    except (KeyError, ValueError):
        ts = now if now is not None else time.time()
    prefix = m.group("prefix") or ""
    author = tags.get("user-id") or tags.get("login") or prefix.split("!", 1)[0] or "?"
    if cmd == "PRIVMSG":
        bits = tags.get("bits")
        if bits and bits.isdigit() and int(bits) > 0:
            return cmd, ChatEvent(ts, str(author), text, "superchat", round(int(bits) * BIT_USD, 2))
        return cmd, ChatEvent(ts, str(author), text, "text")
    msg_id = tags.get("msg-id") or ""
    if msg_id in SUB_IDS:
        usd = SUB_USD.get(tags.get("msg-param-sub-plan") or "1000", 5.0)
        label = text or tags.get("system-msg") or msg_id
        return cmd, ChatEvent(ts, str(author), label, "membership", usd)
    return cmd, None


class TwitchChatSource:
    def __init__(self, login: str, proxy: str | None = None, backoff_min: float = 2, backoff_max: float = 60):
        self.login = login.lower()
        self.proxy = proxy
        self.backoff = (backoff_min, backoff_max)
        self.last_ok = time.time()
        self.connected = False
        self.backend = "twitch-irc"
        self.n_events = 0
        self.reconnects = 0
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def events(self) -> AsyncIterator[ChatEvent]:
        q: asyncio.Queue = asyncio.Queue(maxsize=10000)
        task = asyncio.create_task(self._run(q), name=f"twitch-chat-{self.login}")
        try:
            while True:
                yield await q.get()
        finally:
            self.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self, q: asyncio.Queue) -> None:
        delay = self.backoff[0]
        while not self._stop.is_set():
            t0 = time.time()
            try:
                await self._session(q)
                log.info("twitch chat %s: socket closed", self.login)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("twitch chat %s error: %s: %s (retry in %.0fs)", self.login, type(e).__name__,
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

        kw = {"proxy": self.proxy} if self.proxy else {}
        async with websockets.connect(WS_URL, open_timeout=20, ping_interval=None, max_size=2**22, **kw) as ws:
            await ws.send("CAP REQ :twitch.tv/tags twitch.tv/commands")
            await ws.send("PASS SCHMOOPIIE")
            await ws.send(f"NICK justinfan{random.randint(10000, 99999)}")
            await ws.send(f"JOIN #{self.login}")
            last_rx = last_ping = time.time()
            while not self._stop.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                except asyncio.TimeoutError:
                    now = time.time()
                    if now - last_rx > IDLE_TIMEOUT_S:
                        raise ConnectionError(f"no data for {IDLE_TIMEOUT_S:.0f}s")
                    if now - last_ping > PING_EVERY_S and now - last_rx > PING_EVERY_S:
                        await ws.send("PING :tmi.twitch.tv")
                        last_ping = now
                    continue
                last_rx = time.time()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                if await self._handle(ws, q, raw) == "RECONNECT":
                    log.info("twitch chat %s: server asked to reconnect", self.login)
                    return

    async def _handle(self, ws, q: asyncio.Queue, raw: str) -> str | None:
        signal = None
        for line in raw.split("\r\n"):
            if not line:
                continue
            if line.startswith("PING"):
                await ws.send("PONG" + line[4:])
                continue
            cmd, ev = parse_line(line)
            if cmd in ("ROOMSTATE", "JOIN", "353", "366") and not self.connected:
                self.connected = True
                self.last_ok = time.time()  # joined; an idle chat is not an outage
                log.info("twitch chat %s: joined", self.login)
            elif cmd == "NOTICE":
                log.warning("twitch chat %s: NOTICE %s", self.login, line[:200])
            elif cmd == "RECONNECT":
                signal = "RECONNECT"
            if ev is not None:
                self.connected = True
                self.last_ok = time.time()
                self.n_events += 1
                _put_nowait(q, ev)
        return signal
