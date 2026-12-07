"""Chat ingest: ChatEvent model, chat-downloader adapters (live + replay), JSONL cache."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import AsyncIterator, Iterable, Iterator, Literal

log = logging.getLogger(__name__)

Kind = Literal["text", "superchat", "membership"]

# Rough FX → USD for Super Chat weighting (5% of the score; precision is not critical).
USD_RATES = {
    "USD": 1.0, "EUR": 1.08, "GBP": 1.27, "CAD": 0.73, "AUD": 0.66, "NZD": 0.60, "JPY": 0.0067, "KRW": 0.00073,
    "INR": 0.012, "BRL": 0.18, "MXN": 0.055, "ARS": 0.001, "CLP": 0.0011, "COP": 0.00025, "PEN": 0.27,
    "PHP": 0.017, "IDR": 0.000063, "MYR": 0.22, "SGD": 0.75, "HKD": 0.13, "TWD": 0.031, "THB": 0.029,
    "VND": 0.00004, "ZAR": 0.055, "NGN": 0.00065, "EGP": 0.02, "SAR": 0.27, "AED": 0.27, "QAR": 0.27,
    "TRY": 0.03, "PLN": 0.25, "CZK": 0.043, "HUF": 0.0027, "RON": 0.22, "SEK": 0.095, "NOK": 0.093,
    "DKK": 0.145, "CHF": 1.13, "ILS": 0.27, "RUB": 0.011, "UAH": 0.024, "KES": 0.0077, "GHS": 0.065,
}


@dataclass(slots=True)
class ChatEvent:
    ts_utc: float  # server receive UTC (live) or synthetic start + time_in_seconds (replay)
    author_id: str
    text: str
    kind: Kind = "text"
    amount_usd: float | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def from_json(s: str) -> "ChatEvent":
        return ChatEvent(**json.loads(s))


def _kind(m: dict) -> Kind:
    t = m.get("message_type") or ""
    if t in ("paid_message", "paid_sticker"):
        return "superchat"
    if "membership" in t or "sponsor" in t:
        return "membership"
    return "text"


def _usd(m: dict) -> float | None:
    money = m.get("money")
    if not money:
        return None
    try:
        amt = float(money.get("amount"))
    except (TypeError, ValueError):
        return None
    rate = USD_RATES.get((money.get("currency") or "USD").upper())
    return round(amt * rate, 2) if rate else None


def from_chat_downloader(m: dict, start_utc: float | None) -> ChatEvent | None:
    """start_utc given → replay (content time = start + time_in_seconds); else live (message timestamp)."""
    author = (m.get("author") or {}).get("id") or (m.get("author") or {}).get("name") or "?"
    text = m.get("message") or ""
    if start_utc is not None:
        tis = m.get("time_in_seconds")
        if tis is None:
            return None
        ts = start_utc + float(tis)
    else:
        ts_us = m.get("timestamp")
        ts = (ts_us / 1e6) if ts_us else time.time()
    return ChatEvent(ts, str(author), text, _kind(m), _usd(m))


# ------------------------------------------------------------------ replay cache

def chat_cache_path(cache_dir: Path, video_id: str) -> Path:
    return cache_dir / f"{video_id}.chat.jsonl"


def download_chat_replay(video_id: str, cache_dir: Path, duration_s: float | None = None,
                         cookies: Path | None = None, proxy: str | None = None) -> Path:
    """Fetch the full chat replay once into cache/<id>.chat.jsonl. Stored ts = seconds from stream
    start (time_in_seconds); callers add the synthetic start.

    Primary: sharded innertube walk (parallel, minutes even for 12h VODs). Fallback: chat-downloader
    (sequential). chat-downloader 0.2.8 fails on current YouTube pages (ParsingError), see README."""
    from .chat_innertube import ChatUnavailable, download_replay

    out = chat_cache_path(cache_dir, video_id)
    if out.exists():
        return out
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        download_replay(video_id, out, duration_s or 12 * 3600, cookies, proxy)
        return out
    except ChatUnavailable:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("innertube replay failed for %s (%s: %s); trying chat-downloader", video_id,
                    type(e).__name__, e)
    return _download_chat_replay_cd(video_id, out, cookies)


def _download_chat_replay_cd(video_id: str, out: Path, cookies: Path | None, progress_every: int = 50000) -> Path:
    from chat_downloader import ChatDownloader

    tmp = out.with_suffix(".jsonl.tmp")
    kw = {"cookies": str(cookies)} if cookies and cookies.is_file() else {}
    chat = ChatDownloader(**kw).get_chat(f"https://www.youtube.com/watch?v={video_id}",
                                         message_groups=["messages", "superchat"])
    n = 0
    t0 = time.time()
    with open(tmp, "w", encoding="utf-8") as f:
        for m in chat:
            ev = from_chat_downloader(m, start_utc=0.0)
            if ev is None:
                continue
            f.write(ev.to_json() + "\n")
            n += 1
            if n % progress_every == 0:
                log.info("chat %s: %d msgs, t=%.0fs (%.0fs elapsed)", video_id, n, ev.ts_utc, time.time() - t0)
    tmp.replace(out)
    log.info("chat %s: done, %d msgs in %.0fs", video_id, n, time.time() - t0)
    return out


def load_chat_cache(path: Path, start_utc: float) -> list[ChatEvent]:
    evs: list[ChatEvent] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                e = ChatEvent.from_json(line)
                e.ts_utc += start_utc
                evs.append(e)
    evs.sort(key=lambda e: e.ts_utc)
    return evs


class ReplayChatSource:
    """Cached chat replay; the driver pulls events with ts <= virtual now (no lookahead)."""

    def __init__(self, events: list[ChatEvent]):
        self.events = events
        self._i = 0

    def seek(self, t_utc: float) -> None:
        import bisect

        self._i = bisect.bisect_left([e.ts_utc for e in self.events], t_utc)

    def until(self, t_utc: float) -> list[ChatEvent]:
        j = self._i
        ev = self.events
        while j < len(ev) and ev[j].ts_utc <= t_utc:
            j += 1
        out = ev[self._i:j]
        self._i = j
        return out


class LiveChatSource:
    """Live chat bridged from a thread into asyncio. Primary: innertube `get_live_chat` polling (all
    messages, honoring timeoutMs); fallback: chat-downloader. Reconnects with exponential backoff.
    `last_ok` (wall) lets the session switch the scorer to audio-only after 60s without chat."""

    def __init__(self, video_id: str, cookies: Path | None = None, proxy: str | None = None,
                 backoff_min: float = 2, backoff_max: float = 60):
        self.video_id = video_id
        self.cookies = cookies
        self.proxy = proxy
        self.backoff = (backoff_min, backoff_max)
        self.last_ok = time.time()
        self.connected = False
        self.backend = "innertube"
        self.n_events = 0
        self.reconnects = 0
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def _iter_once(self) -> Iterator[ChatEvent]:
        # Every attempt starts with innertube: a failed init is often a one-off (a bot-checked watch
        # page), and chat-downloader is the weaker fallback (it never sends the cookies' session
        # through YouTube's bot check), so it's only tried for the attempt whose innertube init failed.
        from .chat_innertube import InnertubeChat, to_event

        try:
            it = InnertubeChat(self.video_id, self.cookies, self.proxy).init()
        except Exception as e:  # noqa: BLE001
            log.warning("live chat %s: innertube init failed (%s); trying chat-downloader this time",
                        self.video_id, e)
            self.backend = "chat-downloader"
        else:
            self.backend = "innertube"
            self.connected = True
            self.last_ok = time.time()  # connected; an idle chat is not an outage
            for _, name, r in it.live_items(self._stop):
                ev = to_event(None, name, r, None)
                if ev is not None:
                    yield ev
            return
        from chat_downloader import ChatDownloader

        kw = {"cookies": str(self.cookies)} if self.cookies and self.cookies.is_file() else {}
        chat = ChatDownloader(**kw).get_chat(f"https://www.youtube.com/watch?v={self.video_id}",
                                             message_groups=["messages", "superchat"], timeout=None,
                                             inactivity_timeout=None)
        for m in chat:
            ev = from_chat_downloader(m, None)
            if ev is not None:
                yield ev

    async def events(self) -> AsyncIterator[ChatEvent]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue(maxsize=10000)

        def worker():
            delay = self.backoff[0]
            while not self._stop.is_set():
                try:
                    for ev in self._iter_once():
                        if self._stop.is_set():
                            return
                        self.connected = True
                        self.last_ok = time.time()
                        self.n_events += 1
                        delay = self.backoff[0]
                        loop.call_soon_threadsafe(_put_nowait, q, ev)
                    log.info("live chat %s: iterator ended", self.video_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("live chat %s error: %s: %s (retry in %.0fs)", self.video_id, type(e).__name__,
                                str(e)[:200], delay)
                self.connected = False
                self.reconnects += 1
                if self._stop.wait(delay):
                    return
                delay = min(delay * 2, self.backoff[1])

        th = threading.Thread(target=worker, name=f"chat-{self.video_id}", daemon=True)
        th.start()
        try:
            while True:
                yield await q.get()
        finally:
            self.stop()


def _put_nowait(q: asyncio.Queue, item) -> None:
    try:
        q.put_nowait(item)
    except asyncio.QueueFull:
        pass


def write_events(path: Path, events: Iterable[ChatEvent]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for e in events:
            f.write(e.to_json() + "\n")
