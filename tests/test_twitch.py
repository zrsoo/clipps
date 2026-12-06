"""Twitch: login/VOD parsing, GQL live info, ad skipping + fMP4 remux, IRC chat parsing, VOD chat paging,
watcher dispatch. No network (ffmpeg is used for the remux test when present)."""
from __future__ import annotations

import asyncio
import json
import subprocess

import m3u8
import pytest

from clipbot import twitch
from clipbot.config import Settings
from clipbot.ingest import twitch_hls, twitch_vod
from clipbot.ingest.chat_twitch import TwitchChatSource, parse_line, parse_tags
from clipbot.ingest.twitch_hls import TwitchHlsSource, is_ad_segment

USER = {"id": "90075649", "login": "illojuan", "displayName": "IlloJuan",
        "stream": {"id": "318516475106", "createdAt": "2026-12-05T18:15:30Z", "title": "GTA VI #9",
                   "viewersCount": 46337, "archiveVideo": {"id": "2950164014", "recordedAt": "2026-12-05T18:15:37Z"}}}

MASTER = """#EXTM3U
#EXT-X-TWITCH-INFO:NODE="x",USER-COUNTRY="RO"
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="chunked",NAME="1080p60",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=8042999,RESOLUTION=1920x1080,CODECS="avc1.4D401F,mp4a.40.2",VIDEO="chunked",FRAME-RATE=60.000
https://euc11.playlist.ttvnw.net/v1/playlist/A1080.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="720p60",NAME="720p60",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=3322199,RESOLUTION=1280x720,CODECS="avc1.4D401F,mp4a.40.2",VIDEO="720p60",FRAME-RATE=60.000
https://euc11.playlist.ttvnw.net/v1/playlist/B720.m3u8
"""

# pre-roll (fMP4 ad with its own init) then the stream (fMP4, another init), as served on 2026-12-06
MEDIA = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-TARGETDURATION:5
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-DATERANGE:ID="stitched-ad-1",CLASS="twitch-stitched-ad",START-DATE="2026-12-06T00:44:19.594Z",DURATION=4.0
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="https://e/ad-init.mp4"
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T00:44:19.594Z
#EXTINF:2.000,Amazon|2474283100495.0
https://e/ad0.mp4
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T00:44:21.594Z
#EXTINF:2.000,Amazon|2474283100495.0
https://e/ad1.mp4
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="https://e/live-init.mp4"
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T00:44:23.829Z
#EXTINF:2.000,live
https://e/s2.mp4
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T00:44:25.829Z
#EXTINF:2.000,live
https://e/s3.mp4
"""

MEDIA_TS = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:40
#EXT-X-PROGRAM-DATE-TIME:2026-12-06T00:38:03.173Z
#EXTINF:4.167,live
https://e/t40.ts
"""


# ------------------------------------------------------------------ parsing / config

@pytest.mark.parametrize("spec,login", [
    ("twitch:illojuan", "illojuan"), ("TWITCH:@IlloJuan", "illojuan"), ("https://www.twitch.tv/TypicalGamer", "typicalgamer"),
    ("twitch.tv/xqc/", "xqc"), ("https://m.twitch.tv/xqc?sr=a", "xqc"),
    ("@IShowSpeed", None), ("kick:xqc", None), ("https://www.twitch.tv/directory", None),
    ("https://www.twitch.tv/videos/2948110779", None), ("twitch:", None), ("twitch:a b", None),
])
def test_twitch_login(spec, login):
    assert twitch.twitch_login(spec) == login


@pytest.mark.parametrize("spec,vid", [
    ("https://www.twitch.tv/videos/2948110779", "2948110779"), ("twitch.tv/videos/123?t=1h2m3s", "123"),
    ("https://www.twitch.tv/illojuan/v/42", "42"), ("twitch:v77", "77"), ("twitch-v77", "77"),
    ("https://www.twitch.tv/illojuan", None), ("dQw4w9WgXcQ", None), ("twitch-318516475106", None),
])
def test_twitch_vod_id(spec, vid):
    assert twitch.twitch_vod_id(spec) == vid


def test_links_and_t_format():
    assert twitch.fmt_t(3723) == "1h2m3s" and twitch.fmt_t(65) == "1m5s" and twitch.fmt_t(7) == "7s"
    assert twitch.fmt_t(3600) == "1h0m0s"
    assert twitch.vod_url("2948110779", 3723) == "https://www.twitch.tv/videos/2948110779?t=1h2m3s"
    assert twitch.vod_url(None, 5, "xqc") == "https://www.twitch.tv/xqc"
    assert twitch.vod_key("12") == "twitch-v12"


def test_config_channels_mix_all_platforms():
    s = Settings(channels=["@IShowSpeed", "kick:xqc", "twitch:IlloJuan", "https://www.twitch.tv/illojuan",
                           "https://twitch.tv/typicalgamer"])
    assert s.channels == ["@IShowSpeed", "kick:xqc", "twitch:illojuan", "twitch:typicalgamer"]
    with pytest.raises(ValueError):
        Settings(channels=["twitch:bad login!"])


def test_parse_live_and_channels(monkeypatch):
    live = twitch.parse_live("illojuan", USER)
    assert live.video_id == "twitch-318516475106" and live.vod_id == "2950164014"
    assert live.start_utc == pytest.approx(1796494530.0)  # 2026-12-05T18:15:30Z
    assert live.vod_start_utc - live.start_utc == pytest.approx(7.0)
    assert twitch.parse_live("x", {**USER, "stream": None}) is None
    assert twitch.parse_live("x", {**USER, "stream": {**USER["stream"], "archiveVideo": None}}).vod_id is None

    calls = []

    def fake_gql(q, v=None, proxy=None, c=None):
        calls.append(v)
        return {"users": [USER, None] if len(v["l"]) == 2 else [None]}

    monkeypatch.setattr(twitch, "gql", fake_gql)
    got = twitch.channels_live(["illojuan", "nobody"])
    assert got["illojuan"].stream_id == "318516475106" and got["nobody"] is None
    with pytest.raises(twitch.TwitchError, match="not found"):
        twitch.channel_live("nobody")


def test_playback_url_params(monkeypatch):
    monkeypatch.setattr(twitch, "gql", lambda q, v=None, proxy=None, c=None:
                        {"streamPlaybackAccessToken": {"value": '{"a":1}', "signature": "sig"}})
    u = twitch.playback_url("illojuan")
    assert u.startswith("https://usher.ttvnw.net/api/channel/hls/illojuan.m3u8?")
    assert "sig=sig" in u and "supported_codecs=h264" in u and "allow_source=true" in u
    monkeypatch.setattr(twitch, "gql", lambda *a, **k: {"streamPlaybackAccessToken": None})
    with pytest.raises(twitch.TwitchError):
        twitch.playback_url("illojuan")


# ------------------------------------------------------------------ HLS

def test_is_ad_segment():
    pl = m3u8.loads(MEDIA, uri="https://e/p.m3u8")
    assert [is_ad_segment(s) for s in pl.segments] == [True, True, False, False]
    assert not is_ad_segment(m3u8.loads(MEDIA_TS).segments[0])


def test_twitch_hls_resolve(monkeypatch, tmp_path):
    from clipbot.ingest.hls import StreamEnded

    live = twitch.parse_live("illojuan", USER)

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

    monkeypatch.setattr(twitch_hls.httpx, "Client", C)
    monkeypatch.setattr(twitch_hls.twitch, "channel_live", lambda login, proxy=None: live)
    monkeypatch.setattr(twitch_hls.twitch, "playback_url", lambda login, proxy=None: "https://usher/x.m3u8")
    src = TwitchHlsSource("illojuan", "318516475106", tmp_path / "b", max_height=720)
    assert src.video_id == "twitch-318516475106"
    assert src.resolve().endswith("B720.m3u8") and src.format_desc == "twitch 720p60 (muxed)"
    monkeypatch.setattr(twitch_hls.twitch, "channel_live", lambda login, proxy=None: None)
    with pytest.raises(StreamEnded, match="offline"):
        src.resolve()
    other = twitch.parse_live("illojuan", {**USER, "stream": {**USER["stream"], "id": "999"}})
    monkeypatch.setattr(twitch_hls.twitch, "channel_live", lambda login, proxy=None: other)
    with pytest.raises(StreamEnded, match="replaced"):
        src.resolve()


async def test_ads_skipped_and_fmp4_init_passed(monkeypatch, tmp_path):
    src = TwitchHlsSource("illojuan", "1", tmp_path / "b", start_back_s=100)
    downloads, remuxed = [], []

    async def dl(client, url):
        downloads.append(url)
        return url.rsplit("/", 1)[1].encode()

    def fake_remux(d, data, fmt, off, out):
        remuxed.append((data, fmt, round(off, 3), out.name))
        out.write_bytes(b"\x47" + data)
        return True

    src._download = dl  # type: ignore[method-assign]
    monkeypatch.setattr(twitch_hls, "remux_to_ts", fake_remux)
    monkeypatch.setattr("clipbot.ingest.hls._decode", lambda p: None)
    got = []
    pl = m3u8.loads(MEDIA, uri="https://e/p.m3u8")
    n = await src._ingest(None, pl, None, lambda seg, pcm: got.append(seg))
    assert n == 2 and [g.seq for g in got] == [2, 3]
    assert not any("ad" in u for u in downloads)  # ad segments are never downloaded
    assert downloads.count("https://e/live-init.mp4") == 1  # init fetched once, then cached
    assert remuxed[0] == (b"live-init.mp4s2.mp4", "mp4", 0.0, "2.ts")
    assert remuxed[1] == (b"live-init.mp4s3.mp4", "mp4", 2.0, "3.ts")  # PDT-derived offset
    assert src.stats.skipped_segments == 2 and src.stats.skipped_s == pytest.approx(4.0)
    assert src.stats.gaps == [] and src.ad_breaks == 1 and src.last_seq == 3
    assert src.stats.to_dict()["skipped_s"] == 4.0

    pl2 = m3u8.loads(MEDIA_TS.replace("SEQUENCE:40", "SEQUENCE:4"), uri="https://e/p.m3u8")
    await src._ingest(None, pl2, None, lambda seg, pcm: got.append(seg))
    assert remuxed[-1][1] == "mpegts" and remuxed[-1][0] == b"t40.ts"  # plain TS: no init, still re-stamped


@pytest.mark.skipif(not __import__("clipbot.media", fromlist=["find_tool"]).find_tool("ffmpeg"), reason="no ffmpeg")
def test_remux_fmp4_to_ts_with_offset(tmp_path):
    from clipbot import media

    frag = tmp_path / "f.mp4"
    media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
               "testsrc=size=160x90:rate=30", "-f", "lavfi", "-i", "sine=f=440:sample_rate=48000", "-t", "2",
               "-c:v", "libx264", "-g", "30", "-c:a", "aac", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
               frag], timeout=60)
    out = tmp_path / "7.ts"
    assert twitch_hls.remux_to_ts(tmp_path, frag.read_bytes(), "mp4", 12.5, out)
    data = out.read_bytes()
    assert data[0] == 0x47
    probe = media.find_tool("ffprobe")
    if probe:
        cp = subprocess.run([str(probe), "-v", "error", "-show_entries", "format=start_time", "-of", "json", str(out)],
                            capture_output=True, text=True, check=True)
        assert float(json.loads(cp.stdout)["format"]["start_time"]) == pytest.approx(12.5, abs=0.2)
    assert not list(tmp_path.glob(".in*"))  # temp input removed


# ------------------------------------------------------------------ IRC chat

PRIV = ("@badge-info=;badges=;color=#008000;display-name=kjking132;emotes=;id=abc;mod=0;room-id=7154733;"
        "subscriber=0;tmi-sent-ts=1796517499880;turbo=0;user-id=1520061159;user-type= "
        ":kjking132!kjking132@kjking132.tmi.twitch.tv PRIVMSG #typicalgamer :LETS GO :D")


def test_parse_privmsg_and_bits():
    cmd, ev = parse_line(PRIV)
    assert cmd == "PRIVMSG" and ev.text == "LETS GO :D" and ev.author_id == "1520061159"
    assert ev.ts_utc == pytest.approx(1796517499.88) and ev.kind == "text"
    _, ev = parse_line(PRIV.replace("user-id=", "bits=250;user-id="))
    assert ev.kind == "superchat" and ev.amount_usd == 2.5
    _, ev = parse_line(PRIV.replace(":LETS GO :D", ":\x01ACTION waves\x01"))
    assert ev.text == "waves"


def test_parse_usernotices():
    base = ("@msg-id={mid};msg-param-sub-plan={plan};system-msg=x\\ssubscribed;tmi-sent-ts=1796517500000;"
            "user-id=42 :tmi.twitch.tv USERNOTICE #illojuan{msg}")
    _, ev = parse_line(base.format(mid="resub", plan="2000", msg=" :still here"))
    assert ev.kind == "membership" and ev.amount_usd == 10.0 and ev.text == "still here"
    _, ev = parse_line(base.format(mid="subgift", plan="1000", msg=""))
    assert ev.amount_usd == 5.0 and ev.text == "x subscribed"  # system-msg, unescaped
    assert parse_line(base.format(mid="submysterygift", plan="1000", msg=""))[1] is None  # counted per subgift
    assert parse_line(base.format(mid="raid", plan="1000", msg=""))[1] is None
    assert parse_line(":tmi.twitch.tv ROOMSTATE #illojuan")[0] == "ROOMSTATE"
    assert parse_line("PING :tmi.twitch.tv")[0] == "PING"
    assert parse_tags("a=1;b=x\\sy\\:z;c") == {"a": "1", "b": "x y;z"}


class FakeIrc:
    def __init__(self, frames):
        self.sent: list[str] = []
        self.frames = asyncio.Queue()
        for f in frames:
            self.frames.put_nowait(f)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        self.sent.append(s)

    async def recv(self):
        return await self.frames.get()


async def test_chat_source_session(monkeypatch):
    ws = FakeIrc([":tmi.twitch.tv 001 justinfan1 :Welcome\r\n",
                  "@emote-only=0 :tmi.twitch.tv ROOMSTATE #typicalgamer\r\nPING :tmi.twitch.tv\r\n",
                  PRIV + "\r\n" + PRIV.replace("LETS GO :D", "second") + "\r\n"])
    import websockets

    monkeypatch.setattr(websockets, "connect", lambda *a, **k: ws)
    src = TwitchChatSource("TypicalGamer")
    got = []

    async def consume():
        async for ev in src.events():
            got.append(ev)
            if len(got) == 2:
                return

    await asyncio.wait_for(consume(), timeout=5)
    assert [e.text for e in got] == ["LETS GO :D", "second"]
    assert src.connected and src.n_events == 2 and src.backend == "twitch-irc"
    assert ws.sent[:3] == ["CAP REQ :twitch.tv/tags twitch.tv/commands", "PASS SCHMOOPIIE", ws.sent[2]]
    assert ws.sent[2].startswith("NICK justinfan") and "JOIN #typicalgamer" in ws.sent
    assert "PONG :tmi.twitch.tv" in ws.sent


# ------------------------------------------------------------------ VOD chat replay

def _comments(n_per_s: dict[int, int]) -> list[dict]:
    out = []
    for sec, k in sorted(n_per_s.items()):
        for i in range(k):
            out.append({"id": f"{sec}-{i}", "contentOffsetSeconds": sec, "createdAt": "x",
                        "commenter": {"id": f"u{i}"}, "message": {"fragments": [{"text": f"m{sec}.{i}"}]}})
    return out


class FakeServer:
    """Mimics video.comments(contentOffsetSeconds): a page of PAGE messages starting a few seconds before o."""

    PAGE = 6

    def __init__(self, comments):
        self.c = comments
        self.calls = 0

    def page(self, o):
        self.calls += 1
        start = next((i for i, c in enumerate(self.c) if c["contentOffsetSeconds"] >= o), len(self.c))
        start = max(0, start - 2)  # Twitch returns a little before the offset
        return self.c[start:start + self.PAGE]


def test_shard_paging_complete_and_bounded():
    data = _comments({s: (3 if s % 7 else 9) for s in range(0, 200)} | {500: 2})  # a burst second > page size
    srv = FakeServer(data)
    pager = twitch_vod._Pager("1", None)
    pager.page = srv.page  # type: ignore[method-assign]
    got = pager.shard(0, 600)
    ids = {c["id"] for c in got}
    full = {c["id"] for c in data if c["contentOffsetSeconds"] != 0 and c["contentOffsetSeconds"] % 7}
    assert full <= ids  # every second with <= a page of messages is complete
    assert len(ids) == len(got)  # no duplicates
    assert pager.stalls > 0  # burst seconds (9 > page of 6) stall and step forward
    assert srv.calls < 400  # ends at the last message, doesn't walk to 600 one second at a time
    # shards split the range without overlap or loss
    a, b = twitch_vod._Pager("1", None), twitch_vod._Pager("1", None)
    a.page = b.page = FakeServer(_comments({s: 2 for s in range(100)})).page  # type: ignore[method-assign]
    left, right = a.shard(0, 50), b.shard(50, 101)
    assert {c["id"] for c in left}.isdisjoint({c["id"] for c in right})
    assert len(left) + len(right) == 200


def test_empty_page_is_retried_as_throttling(monkeypatch):
    pager = twitch_vod._Pager("1", None)
    answers = iter([[], [], [{"id": "a", "contentOffsetSeconds": 5}]])
    pager._page_once = lambda o: next(answers)  # type: ignore[method-assign]
    sleeps = []
    monkeypatch.setattr(twitch_vod.time, "sleep", sleeps.append)
    assert pager.page(5) == [{"id": "a", "contentOffsetSeconds": 5}]
    assert pager.throttled == 2 and sleeps == [1, 2]
    pager._page_once = lambda o: []  # type: ignore[method-assign]
    assert pager.page(9) == [] and len(sleeps) == 2 + twitch_vod.EMPTY_RETRIES  # gives up: end of chat


def test_comment_event():
    ev = twitch_vod.comment_event({"contentOffsetSeconds": 61, "commenter": {"id": "9"},
                                   "message": {"fragments": [{"text": "gg "}, {"text": "Cheer100 Cheer50"}]}})
    assert ev.ts_utc == 61.0 and ev.text == "gg Cheer100 Cheer50" and ev.kind == "superchat" and ev.amount_usd == 1.5
    assert twitch_vod.comment_event({"contentOffsetSeconds": None}) is None
    assert twitch_vod.comment_event({"contentOffsetSeconds": 1, "commenter": None,
                                     "message": {"fragments": [{"text": "hi"}]}}).author_id == "?"


def test_download_chat_replay_writes_sorted_cache(monkeypatch, tmp_path):
    srv = FakeServer(_comments({s: 2 for s in range(0, 1000, 5)}))

    def fake_gql(q, v=None, proxy=None, c=None):
        return {"video": {"comments": {"edges": [{"node": n} for n in srv.page(v["o"])]}}}

    monkeypatch.setattr(twitch_vod.twitch, "gql", fake_gql)
    out = twitch_vod.download_chat_replay("5", tmp_path, 1000, shard_s=300, workers=3)
    assert out.name == "twitch-v5.chat.jsonl"
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 400 and [r["ts_utc"] for r in rows] == sorted(r["ts_utc"] for r in rows)
    assert twitch_vod.download_chat_replay("5", tmp_path, 1000) == out  # cached


def test_resolve_source_twitch(monkeypatch, tmp_path):
    from clipbot import pipeline
    from clipbot.ingest.vod import VodMeta

    s = Settings(cache_dir=tmp_path)
    meta = VodMeta("twitch-v9", "t", "IlloJuan", "illojuan", 1000.0, 60.0, [], "RECORDED")
    monkeypatch.setattr(twitch_vod, "fetch_meta", lambda vid, cache, proxy=None: meta)
    monkeypatch.setattr(twitch_vod, "fetch_vod_video", lambda vid, cache, h=1080, proxy=None: tmp_path / "v.mp4")
    (tmp_path / "twitch-v9.chat.jsonl").write_text('{"ts_utc":3,"author_id":"a","text":"x","kind":"text",'
                                                   '"amount_usd":null}\n', encoding="utf-8")
    info = pipeline._resolve_source(s, "https://www.twitch.tv/videos/9", None)
    assert info["video_id"] == info["key"] == "twitch-v9" and info["channel_handle"] == "illojuan"
    assert info["platform"] == "twitch" and info["chat_events"][0].ts_utc == 1003.0


def test_sidecar_platform_and_links():
    from clipbot.clip.worker import platform_of
    from clipbot.live import _twitch_link

    assert [platform_of(v) for v in ("twitch-v1", "twitch-318", "kick-5", "dQw4w9WgXcQ")] == \
        ["twitch", "twitch", "kick", "youtube"]
    live = twitch.parse_live("illojuan", USER)
    link = _twitch_link(live)
    assert link({"final_start_utc": live.vod_start_utc + 3723.4}) == "https://www.twitch.tv/videos/2950164014?t=1h2m3s"
    no_vod = twitch.parse_live("illojuan", {**USER, "stream": {**USER["stream"], "archiveVideo": None}})
    assert _twitch_link(no_vod)({"final_start_utc": 5}) == "https://www.twitch.tv/illojuan"


# ------------------------------------------------------------------ watcher

async def test_watcher_twitch_dispatch_and_restart_guard(monkeypatch):
    from clipbot import live as live_mod

    s = Settings(channels=["twitch:illojuan"], watch={"poll_s": 0.01})
    started: list[tuple[str, str]] = []
    sids = iter(["1", "1", "1", "1", "2"] + ["2"] * 10000)
    gate = asyncio.Event()

    class FakeSession:
        def __init__(self, s, video_id, channel, title, shared=None, twitch=None, **kw):
            self.video_id, self.twitch = video_id, twitch
            started.append((channel, twitch.stream_id))

        async def run(self):
            if len(started) == 1:
                await gate.wait()

    def fake_live(login, proxy=None):
        return twitch.parse_live(login, {**USER, "stream": {**USER["stream"], "id": next(sids)}})

    monkeypatch.setattr(live_mod, "LiveSession", FakeSession)
    monkeypatch.setattr(live_mod, "twitch_channel_live", fake_live)
    w = live_mod.Watcher(s)
    task = asyncio.create_task(w.poll_channel("twitch:illojuan"))
    await asyncio.sleep(0.1)
    assert started == [("illojuan", "1")]
    gate.set()
    for _ in range(200):
        await asyncio.sleep(0.01)
        if len(started) >= 2:
            break
    w.stop.set()
    await task
    assert started[:2] == [("illojuan", "1"), ("illojuan", "2")]
