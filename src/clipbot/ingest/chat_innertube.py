"""Minimal YouTube innertube live-chat client (SPEC §2 fallback for chat-downloader).

Replay: sequential get_live_chat_replay continuation walk over the "Live chat replay" view
(all messages). Live: get_live_chat polling honoring timeoutMs. Both yield (offset_ms | None, renderer_name, renderer_dict) and share one parser."""
from __future__ import annotations

import http.cookiejar
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Iterator

import httpx

from .chat import USD_RATES, ChatEvent

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/140.0 Safari/537.36")
BASE = "https://www.youtube.com"


class ChatUnavailable(RuntimeError):
    pass


def _load_cookies(path: Path | None) -> httpx.Cookies | None:
    if not path or not Path(path).is_file():
        return None
    jar = http.cookiejar.MozillaCookieJar(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)
    c = httpx.Cookies()
    for ck in jar:
        c.set(ck.name, ck.value or "", domain=ck.domain, path=ck.path)
    return c


def _json_object_at(html: str, key: str) -> dict | None:
    i = html.find(key)
    if i < 0:
        return None
    j = html.index("{", i)
    depth = 0
    in_str = False
    esc = False
    for k in range(j, len(html)):
        c = html[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[j:k + 1])
    return None


class InnertubeChat:
    def __init__(self, video_id: str, cookies: Path | None = None, proxy: str | None = None, timeout: float = 30):
        self.video_id = video_id
        self._cookie_path = cookies
        self._proxy = proxy
        self._timeout = timeout
        self.client = self._new_client()
        self.client_version = "2.20261203.03.00"
        self.visitor_data: str | None = None
        self.is_replay = False
        self.cont_all: str | None = None  # "Live chat (replay)" = all messages
        self.cont_top: str | None = None
        self.seek_cont: str | None = None

    def _new_client(self) -> httpx.Client:
        return httpx.Client(headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                            cookies=_load_cookies(self._cookie_path), proxy=self._proxy,
                            timeout=self._timeout, follow_redirects=True, http2=False)

    # ------------------------------------------------------------ bootstrap
    def init(self) -> "InnertubeChat":
        html = self.client.get(f"{BASE}/watch?v={self.video_id}").text
        m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', html)
        if m:
            self.client_version = m.group(1)
        m = re.search(r'"VISITOR_DATA":"([^"]+)"', html)
        self.visitor_data = m.group(1) if m else None
        bar = _json_object_at(html, '"conversationBar":')
        if not bar or "liveChatRenderer" not in bar:
            msg = "no live chat"
            if bar and "conversationBarRenderer" in bar:
                runs = (bar["conversationBarRenderer"].get("availabilityMessage", {}).get("messageRenderer", {})
                        .get("text", {}).get("runs", []))
                msg = "".join(r.get("text", "") for r in runs) or msg
            raise ChatUnavailable(msg)
        lcr = bar["liveChatRenderer"]
        self.is_replay = bool(lcr.get("isReplay"))
        reload_cont = lcr["continuations"][0]["reloadContinuationData"]["continuation"]
        # The watch page's view-selector tokens are frame-relative; the chat frame carries full ones.
        frame = "live_chat_replay" if self.is_replay else "live_chat"
        fr = self.client.get(f"{BASE}/{frame}", params={"continuation": reload_cont}).text
        i = fr.find("ytInitialData")
        data = _json_object_at(fr[i:], "ytInitialData") if i >= 0 else None
        lcc = ((data or {}).get("continuationContents") or {}).get("liveChatContinuation") or {}
        items = (lcc.get("header", {}).get("liveChatHeaderRenderer", {}).get("viewSelector", {})
                 .get("sortFilterSubMenuRenderer", {}).get("subMenuItems", []))
        for it in items:
            c = (it.get("continuation") or {}).get("reloadContinuationData", {}).get("continuation")
            title = (it.get("title") or "").lower()
            if title.startswith("top"):
                self.cont_top = c
            elif c:
                self.cont_all = c
        if not self.cont_all:
            log.warning("chat %s: 'all messages' view not found; using default (top chat)", self.video_id)
            self.cont_all = reload_cont
        return self

    def _ctx(self) -> dict:
        client = {"clientName": "WEB", "clientVersion": self.client_version, "hl": "en", "gl": "US"}
        if self.visitor_data:
            client["visitorData"] = self.visitor_data
        return {"client": client}

    def _post(self, endpoint: str, body: dict, client: httpx.Client | None = None) -> dict:
        c = client or self.client
        delay = 1.0
        for attempt in range(8):
            try:
                r = c.post(f"{BASE}/youtubei/v1/live_chat/{endpoint}?prettyPrint=false", json=body)
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (429, 500, 502, 503, 504):
                    raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
                r.raise_for_status()
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                if attempt == 7:
                    raise
                log.debug("innertube %s retry %d: %s", endpoint, attempt, e)
                time.sleep(delay)
                delay = min(delay * 2, 30)
        raise RuntimeError("unreachable")

    # ------------------------------------------------------------ replay
    def replay_pages(self, start_ms: int = 0, client: httpx.Client | None = None
                     ) -> Iterator[tuple[list[tuple[int, str, dict]], int | None]]:
        """Yields (items, last_offset_ms) per page, starting at start_ms."""
        body = {"context": self._ctx(), "continuation": self.cont_all}
        if start_ms > 0:
            if not self.seek_cont:
                self._discover_seek()
            body = {"context": self._ctx(), "continuation": self.seek_cont,
                    "currentPlayerState": {"playerOffsetMs": str(int(start_ms))}}
        while True:
            d = self._post("get_live_chat_replay", body, client)
            lcc = (d.get("continuationContents") or {}).get("liveChatContinuation") or {}
            items: list[tuple[int, str, dict]] = []
            last = None
            for a in lcc.get("actions") or []:
                rca = a.get("replayChatItemAction")
                if not rca:
                    continue
                off = int(rca.get("videoOffsetTimeMsec") or 0)
                last = off
                for sub in rca.get("actions") or []:
                    item = (sub.get("addChatItemAction") or {}).get("item")
                    if item:
                        name, r = next(iter(item.items()))
                        items.append((off, name, r))
            yield items, last
            nxt = None
            for c in lcc.get("continuations") or []:
                if "liveChatReplayContinuationData" in c:
                    nxt = c["liveChatReplayContinuationData"]["continuation"]
                elif "playerSeekContinuationData" in c and not self.seek_cont:
                    self.seek_cont = c["playerSeekContinuationData"]["continuation"]
            if not nxt:
                return
            body = {"context": self._ctx(), "continuation": nxt}

    def _discover_seek(self) -> None:
        for _items, _last in self.replay_pages(0):
            break
        if not self.seek_cont:
            raise ChatUnavailable("no playerSeek continuation")

    # ------------------------------------------------------------ live
    def live_items(self, stop: threading.Event | None = None) -> Iterator[tuple[None, str, dict]]:
        cont = self.cont_all
        while cont and not (stop and stop.is_set()):
            d = self._post("get_live_chat", {"context": self._ctx(), "continuation": cont})
            lcc = (d.get("continuationContents") or {}).get("liveChatContinuation")
            if lcc is None:
                return  # stream ended / chat closed
            for a in lcc.get("actions") or []:
                item = (a.get("addChatItemAction") or {}).get("item")
                if item:
                    name, r = next(iter(item.items()))
                    yield None, name, r
            cont, timeout_ms = None, 1000
            for c in lcc.get("continuations") or []:
                for k in ("invalidationContinuationData", "timedContinuationData", "reloadContinuationData"):
                    if k in c:
                        cont = c[k].get("continuation")
                        timeout_ms = int(c[k].get("timeoutMs") or 1000)
                        break
                if cont:
                    break
            wait = min(max(timeout_ms, 500), 5000) / 1000
            if stop:
                if stop.wait(wait):
                    return
            else:
                time.sleep(wait)


# ---------------------------------------------------------------- parsing

_SYM = [("CA$", "CAD"), ("A$", "AUD"), ("NZ$", "NZD"), ("MX$", "MXN"), ("R$", "BRL"), ("NT$", "TWD"),
        ("HK$", "HKD"), ("S$", "SGD"), ("US$", "USD"), ("$", "USD"), ("€", "EUR"), ("£", "GBP"),
        ("¥", "JPY"), ("₹", "INR"), ("₩", "KRW"), ("₱", "PHP"), ("₺", "TRY"), ("₪", "ILS"), ("₽", "RUB"),
        ("₫", "VND"), ("₦", "NGN"), ("zł", "PLN"), ("Kč", "CZK"), ("R", "ZAR")]


def parse_amount(s: str) -> tuple[float, str] | None:
    s = s.replace("\xa0", " ").strip()
    m = re.match(r"^([A-Z]{3})\s*([\d.,]+)$", s) or re.match(r"^([\d.,]+)\s*([A-Z]{3})$", s)
    cur = None
    num = None
    if m:
        a, b = m.groups()
        cur, num = (a, b) if a.isalpha() else (b, a)
    else:
        for sym, code in _SYM:
            if s.startswith(sym):
                cur, num = code, s[len(sym):].strip()
                break
            if s.endswith(sym):
                cur, num = code, s[: -len(sym)].strip()
                break
    if not cur or not num:
        return None
    if "," in num and "." in num:
        dec = "." if num.rfind(".") > num.rfind(",") else ","
        num = num.replace("," if dec == "." else ".", "").replace(dec, ".")
    elif "," in num:
        head, _, tail = num.rpartition(",")
        num = (head.replace(",", "") + "." + tail) if len(tail) == 2 else num.replace(",", "")
    elif "." in num:
        head, _, tail = num.rpartition(".")
        if len(tail) == 3 or num.count(".") > 1:  # "2.000" / "1.500.000": dot thousands separators
            num = num.replace(".", "")
    try:
        return float(num), cur
    except ValueError:
        return None


def runs_text(msg: dict | None) -> str:
    if not msg:
        return ""
    if "simpleText" in msg:
        return msg["simpleText"]
    out = []
    for r in msg.get("runs") or []:
        if "text" in r:
            out.append(r["text"])
        elif "emoji" in r:
            e = r["emoji"]
            if e.get("isCustomEmoji"):
                sc = e.get("shortcuts") or []
                out.append(sc[0] if sc else "")
            else:
                out.append(e.get("emojiId") or "")
    return "".join(out)


def to_event(off_ms: int | None, name: str, r: dict, start_utc: float | None) -> ChatEvent | None:
    """start_utc given → replay (ts = start + offset); else live (timestampUsec)."""
    if name == "liveChatTextMessageRenderer":
        kind, text, usd = "text", runs_text(r.get("message")), None
    elif name in ("liveChatPaidMessageRenderer", "liveChatPaidStickerRenderer"):
        kind, text = "superchat", runs_text(r.get("message"))
        amt = parse_amount(runs_text(r.get("purchaseAmountText")))
        usd = round(amt[0] * USD_RATES.get(amt[1], 0.0), 2) if amt and amt[1] in USD_RATES else None
    elif name in ("liveChatMembershipItemRenderer", "liveChatSponsorshipsGiftPurchaseAnnouncementRenderer",
                  "liveChatSponsorshipsGiftRedemptionAnnouncementRenderer"):
        kind, text, usd = "membership", runs_text(r.get("message") or r.get("headerSubtext")), None
    else:
        return None
    author = r.get("authorExternalChannelId") or runs_text(r.get("authorName")) or "?"
    if start_utc is not None and off_ms is not None:
        ts = start_utc + off_ms / 1000.0
    else:
        ts = int(r.get("timestampUsec") or time.time() * 1e6) / 1e6
    return ChatEvent(ts, author, text, kind, usd)  # type: ignore[arg-type]


# ---------------------------------------------------------------- replay download

def download_replay(video_id: str, out: Path, duration_s: float, cookies: Path | None = None,
                    proxy: str | None = None, progress_every_s: float = 30.0, until_s: float | None = None) -> int:
    """Download the full chat replay ("Live chat replay" = all messages) to JSONL, ts = seconds from
    stream start. Sequential continuation walk: playerSeek continuations fall back to the *Top chat*
    view (measured: ~0.5 msg/s after a seek vs ~13 msg/s on the all-messages walk), so seeking/sharding
    would silently drop most messages."""
    base = InnertubeChat(video_id, cookies, proxy).init()
    if not base.is_replay:
        raise ChatUnavailable("not a replay")
    t0 = time.time()
    last_report = t0
    seen: set[str] = set()
    n = 0
    tmp = out.with_suffix(".jsonl.tmp")
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        for items, last in base.replay_pages(0):
            for off, name, r in items:
                mid = r.get("id")
                if mid:
                    if mid in seen:
                        continue
                    seen.add(mid)
                ev = to_event(off, name, r, 0.0)
                if ev is not None:
                    f.write(ev.to_json() + "\n")
                    n += 1
            if until_s is not None and last is not None and last / 1000 > until_s:
                break  # partial download (test fixtures)
            if time.time() - last_report > progress_every_s and last is not None:
                last_report = time.time()
                log.info("chat %s: %.0f%% (t=%.0fs, %d msgs, %.0fs elapsed)", video_id,
                         100 * last / 1000 / max(1.0, duration_s), last / 1000, n, time.time() - t0)
    tmp.replace(out)
    log.info("chat %s: done, %d msgs in %.0fs", video_id, n, time.time() - t0)
    return n
