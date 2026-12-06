"""Kick: slug parsing, channel → live info, IVS rendition choice, Centrifugo chat parsing. No network."""
from __future__ import annotations

import asyncio
import json

import m3u8
import pytest

from clipbot import kick
from clipbot.config import Settings
from clipbot.ingest import chat_kick
from clipbot.ingest.chat_kick import KickChatSource, message_event, paid_event, parse_frame
from clipbot.ingest.hls import LiveHlsSource, pick_variant, variant_desc

MASTER = """#EXTM3U
#EXT-X-SESSION-DATA:DATA-ID="NODE",VALUE="x.hls.live-video.net"
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="chunked",NAME="1080p60",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=8401157,RESOLUTION=1920x1080,CODECS="avc1.64002A,mp4a.40.2",VIDEO="chunked",FRAME-RATE=60.000
https://n.playlist.live-video.net/v1/playlist/AAA1080.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="720p60",NAME="720p60",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=3422999,RESOLUTION=1280x720,CODECS="avc1.4D401F,mp4a.40.2",VIDEO="720p60",FRAME-RATE=60.000
https://n.playlist.live-video.net/v1/playlist/BBB720p60.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="720p30",NAME="720p30",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,CODECS="avc1.4D401F,mp4a.40.2",VIDEO="720p30",FRAME-RATE=30.000
https://n.playlist.live-video.net/v1/playlist/BBB720p30.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="480p30",NAME="480p",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=1427999,RESOLUTION=852x480,CODECS="avc1.4D401F,mp4a.40.2",VIDEO="480p30",FRAME-RATE=30.000
https://n.playlist.live-video.net/v1/playlist/CCC480.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="160p30",NAME="160p",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=230000,RESOLUTION=284x160,CODECS="avc1.4D401F,mp4a.40.2",VIDEO="160p30",FRAME-RATE=30.000
https://n.playlist.live-video.net/v1/playlist/DDD160.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=160000,CODECS="mp4a.40.2",VIDEO="audio_only"
https://n.playlist.live-video.net/v1/playlist/EEEaudio.m3u8
"""

MEDIA = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:{seq}
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T00:20:00.000Z
#EXTINF:2.000,live
https://v.live-video.net/seg/{seq}.ts
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T00:20:02.000Z
#EXTINF:2.000,live
https://v.live-video.net/seg/{seq1}.ts
"""


# ------------------------------------------------------------------ slugs / config

@pytest.mark.parametrize("spec,slug", [
    ("kick:xqc", "xqc"), ("kick:AdinRoss", "adinross"), ("KICK:@xqc", "xqc"),
    ("https://kick.com/xqc", "xqc"), ("kick.com/adinross/", "adinross"), ("https://www.kick.com/xqc?ref=x", "xqc"),
    ("@IShowSpeed", None), ("https://www.youtube.com/@xqc", None), ("https://kick.com/categories", None),
    ("https://kick.com/xqc/videos/abc", None), ("kick:", None),
])
def test_kick_slug(spec, slug):
    assert kick.kick_slug(spec) == slug


def test_config_channels_mix_youtube_and_kick():
    s = Settings(channels=["@IShowSpeed", "kick:XQC", "https://kick.com/adinross", "kick:xqc", "@RampageJackson"])
    assert s.channels == ["@IShowSpeed", "kick:xqc", "kick:adinross", "@RampageJackson"]
    with pytest.raises(ValueError):
        Settings(channels=["kick:bad slug!"])


def test_parse_live_and_links():
    ch = {"id": 668, "chatroom": {"id": 670}, "playback_url": "https://x/master.m3u8?token=t",
          "livestream": {"id": 142157756, "session_title": "LIVE", "start_time": "2026-12-05 19:52:34",
                         "is_live": True, "viewer_count": 8936}}
    live = kick.parse_live("xqc", ch)
    assert (live.channel_id, live.chatroom_id, live.livestream_id) == (668, 670, 142157756)
    assert live.video_id == "kick-142157756"
    assert live.start_utc == pytest.approx(1796500354.0)  # 2026-12-05T19:52:34Z
    assert kick.parse_live("xqc", {**ch, "livestream": None}) is None
    assert kick.vod_url("xqc", None, 5) == "https://kick.com/xqc"
    assert kick.vod_url("xqc", "u-1", 75) == "https://kick.com/xqc/videos/u-1?t=75"


# ------------------------------------------------------------------ renditions

def test_pick_variant_prefers_best_under_cap():
    pl = m3u8.loads(MASTER, uri="https://x/master.m3u8")
    v = pick_variant(pl, 1080)
    assert v.absolute_uri.endswith("AAA1080.m3u8") and variant_desc(v) == "1080p60"
    v = pick_variant(pl, 720)
    assert v.absolute_uri.endswith("BBB720p60.m3u8")  # 60 fps beats 30 fps at equal height
    assert pick_variant(pl, 100).absolute_uri.endswith("DDD160.m3u8")  # nothing fits → smallest video


def test_kick_hls_resolve_master_to_variant(monkeypatch, tmp_path):
    from clipbot.ingest import kick_hls
    from clipbot.ingest.hls import StreamEnded

    live = kick.KickLive("xqc", 668, 668, 142157756, "t", None, "https://x/master.m3u8?token=t")

    class Resp:
        status_code = 200
        text = MASTER

        def raise_for_status(self):
            pass

    class C:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return Resp()

    monkeypatch.setattr(kick_hls.httpx, "Client", C)
    monkeypatch.setattr(kick_hls.kick, "channel_live", lambda slug, proxy=None: live)
    src = kick_hls.KickHlsSource("xqc", 142157756, tmp_path / "b", max_height=720)
    assert src.video_id == "kick-142157756"
    assert src.resolve().endswith("BBB720p60.m3u8") and src.audio_url is None
    assert src.format_desc == "kick IVS 720p60 (muxed)"

    monkeypatch.setattr(kick_hls.kick, "channel_live", lambda slug, proxy=None: None)
    with pytest.raises(StreamEnded):
        src.resolve()
    other = kick.KickLive("xqc", 668, 668, 999, "t", None, "https://x/m.m3u8")
    monkeypatch.setattr(kick_hls.kick, "channel_live", lambda slug, proxy=None: other)
    with pytest.raises(StreamEnded, match="replaced"):
        src.resolve()


async def test_muxed_ingest_and_sequence_reset(tmp_path):
    """Muxed IVS segments are stored as fetched; a backwards media-sequence jump is renumbered, not skipped."""
    src = LiveHlsSource("kick-1", tmp_path / "b", start_back_s=100)
    got = []

    async def dl(client, url):
        return b"TS" + url.encode()

    src._download = dl  # type: ignore[method-assign]
    import clipbot.ingest.hls as hls_mod

    orig = hls_mod._decode
    hls_mod._decode = lambda p: None
    try:
        pl = m3u8.loads(MEDIA.format(seq=500, seq1=501), uri="https://v/p.m3u8")
        n = await src._ingest(None, pl, None, lambda seg, pcm: got.append(seg))
        assert n == 2 and [g.seq for g in got] == [500, 501]
        assert (tmp_path / "b" / "501.ts").read_bytes() == b"TShttps://v.live-video.net/seg/501.ts"
        assert got[0].pdt_utc == pytest.approx(1796516400.0)
        pl2 = m3u8.loads(MEDIA.format(seq=3, seq1=4).replace("00:20:0", "00:25:0"), uri="https://v/p.m3u8")
        n = await src._ingest(None, pl2, None, lambda seg, pcm: got.append(seg))
        assert n == 2 and [g.seq for g in got[2:]] == [502, 503] and src.seq_offset == 499
        assert not (tmp_path / "b" / "3.ts").exists()
    finally:
        hls_mod._decode = orig


# ------------------------------------------------------------------ chat

def _push(event: str, data: dict, chan="chatrooms.668.v2") -> str:
    return json.dumps({"push": {"channel": chan, "pub": {"data": {"event": event, "data": json.dumps(data)},
                                                          "tags": {"event": event}}}})


MSG = {"id": "20a877b4", "chatroom_id": 668, "content": "too many sweats", "type": "message",
       "created_at": "2026-12-06T00:20:50+00:00",
       "sender": {"id": 1823844, "username": "666devilboi", "slug": "666devilboi", "identity": {}},
       "metadata": {"message_ref": "1796516450318"}}


def test_parse_chat_message_frame():
    raw = _push("App\\Events\\ChatMessageEvent", MSG) + "\n" + json.dumps({"id": 2, "subscribe": {}}) + "\n{}"
    evs, ids, replies, ping = parse_frame(raw)
    assert ping and replies == [{"id": 2, "subscribe": {}}]
    assert ids == ["20a877b4"]
    e = evs[0]
    assert (e.author_id, e.text, e.kind, e.amount_usd) == ("1823844", "too many sweats", "text", None)
    assert e.ts_utc == pytest.approx(1796516450.0)


def test_parse_object_payload_and_history_item():
    raw = json.dumps({"push": {"channel": "chatrooms.668.v2", "pub": {"data": {
        "event": "App\\Events\\ChatMessageEvent", "data": MSG}}}})
    assert parse_frame(raw)[0][0].text == "too many sweats"
    hist = {"id": "cdf2", "chat_id": 668, "user_id": 25712632, "content": "ADHD finished game", "type": "message",
            "sender": {"id": 25712632, "slug": "sirnoox", "username": "SIRNOOX"}, "created_at": "2026-12-06T00:20:48Z"}
    e = message_event(hist)
    assert (e.author_id, e.ts_utc) == ("25712632", pytest.approx(1796516448.0))
    assert message_event({"content": "x"}) is None  # no sender


def test_paid_events():
    g = paid_event("App\\Events\\GiftedSubscriptionsEvent",
                   {"gifted_usernames": ["a", "b", "c"], "gifter_username": "rich"}, now=1.0)
    assert (g.kind, g.amount_usd, g.author_id, g.ts_utc) == ("membership", 15.0, "rich", 1.0)
    s = paid_event("App\\Events\\SubscriptionEvent", {"username": "u", "months": 3}, now=1.0)
    assert (s.kind, s.amount_usd) == ("membership", 5.0)
    k = paid_event("KicksGifted", {"sender": {"id": 7}, "gift": {"amount": 500, "name": "Rage Quit"}}, now=1.0)
    assert (k.kind, k.amount_usd, k.author_id) == ("superchat", 5.0, "7")
    assert paid_event("App\\Events\\PinnedMessageCreatedEvent", {}, now=1.0) is None
    raw = _push("App\\Events\\GiftedSubscriptionsEvent", {"gifted_usernames": ["a"], "gifter_username": "r"},
                chan="chatroom_668")
    evs, ids, _, _ = parse_frame(raw)
    assert evs[0].amount_usd == 5.0 and ids == [None]


def test_junk_frames_ignored():
    assert parse_frame("not json\n[1,2]\n" + json.dumps({"push": {"channel": "x"}}))[0] == []


class FakeWs:
    """Scripted Centrifugo server: replies to connect/subscribe/refresh, then pushes frames."""

    def __init__(self, pushes):
        self.sent: list[dict | str] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.pushes = pushes

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        m = json.loads(s)
        self.sent.append(m)
        if m == {}:
            return
        if "connect" in m:
            await self.inbox.put(json.dumps({"id": m["id"], "connect": {"client": "c", "expires": True, "ttl": 1,
                                                                          "ping": 25, "pong": True}}))
        elif "subscribe" in m:
            await self.inbox.put(json.dumps({"id": m["id"], "subscribe": {}}))
            if m["id"] == 4:
                for p in self.pushes[:-1]:
                    await self.inbox.put(p)
        elif "refresh" in m:
            await self.inbox.put(json.dumps({"id": m["id"], "refresh": {"expires": True, "ttl": 2700}}))
            await self.inbox.put(self.pushes[-1])  # the last push only arrives once the token was refreshed

    async def recv(self):
        return await self.inbox.get()


async def test_chat_source_session_ping_refresh_and_dedupe(monkeypatch):
    msg2 = {**MSG, "id": "m2", "content": "second"}
    ws = FakeWs(["{}", _push("App\\Events\\ChatMessageEvent", MSG) + "\n" + _push("App\\Events\\ChatMessageEvent", MSG),
                 _push("App\\Events\\ChatMessageEvent", msg2)])
    import websockets

    monkeypatch.setattr(websockets, "connect", lambda *a, **k: ws)
    src = KickChatSource("xqc", 668, 668)

    async def token(http):
        return "tok"

    async def wsurl(http):
        return "wss://example/connection/websocket"

    src._token, src._ws_url = token, wsurl  # type: ignore[method-assign]
    got = []

    async def consume():
        async for ev in src.events():
            got.append(ev)
            if len(got) == 2:
                return

    await asyncio.wait_for(consume(), timeout=5)
    assert [e.text for e in got] == ["too many sweats", "second"]  # duplicate id dropped
    assert src.n_events == 2 and src.backend == "kick-centrifugo"
    assert {} in ws.sent  # answered the server ping
    subs = [m["subscribe"]["channel"] for m in ws.sent if isinstance(m, dict) and "subscribe" in m]
    assert subs == ["chatrooms.668.v2", "chatroom_668", "chatrooms.668"]
    assert [m["refresh"]["token"] for m in ws.sent if isinstance(m, dict) and "refresh" in m] == ["tok"]


def test_chat_source_attrs():
    src = KickChatSource("xqc", 668, 670)
    assert (src.connected, src.n_events, src.reconnects) == (False, 0, 0)
    assert chat_kick.DEFAULT_WS.startswith("wss://")


# ------------------------------------------------------------------ watcher

async def test_watcher_kick_dispatch_dedupe_and_restart_guard(monkeypatch):
    from clipbot import live as live_mod

    s = Settings(channels=["kick:xqc"], watch={"poll_s": 0.01})
    started: list[tuple[str, int]] = []
    lids = iter([1, 1, 1, 1, 2] + [2] * 10000)
    gate = asyncio.Event()

    class FakeSession:
        def __init__(self, s, video_id, channel, title, shared=None, kick=None, **kw):
            self.video_id, self.kick = video_id, kick
            started.append((channel, kick.livestream_id))

        async def run(self):
            if len(started) == 1:
                await gate.wait()  # first session runs until released

    def fake_live(slug, proxy=None):
        return kick.KickLive(slug, 668, 668, next(lids), "t", None, "https://x/m.m3u8")

    monkeypatch.setattr(live_mod, "LiveSession", FakeSession)
    monkeypatch.setattr(live_mod, "kick_channel_live", fake_live)
    w = live_mod.Watcher(s)
    task = asyncio.create_task(w.poll_channel("kick:xqc"))
    await asyncio.sleep(0.1)
    assert started == [("xqc", 1)]  # still running: not polled / not started again
    gate.set()
    for _ in range(200):
        await asyncio.sleep(0.01)
        if len(started) >= 2:
            break
    w.stop.set()
    await task
    # livestream 1 just ended and the API still says live → skipped; the new livestream 2 starts
    assert started[:2] == [("xqc", 1), ("xqc", 2)]
