from clipbot.ingest.hls import pick_hls_formats


def f(fid, h=None, fps=None, v="avc1", a="none", tbr=None):
    return {"format_id": fid, "protocol": "m3u8_native", "url": f"u{fid}", "height": h, "fps": fps,
            "vcodec": v, "acodec": a, "tbr": tbr}


def test_prefers_muxed_301_96():
    v, a = pick_hls_formats([f("95", 720, 30, a="mp4a"), f("96", 1080, 30, a="mp4a"), f("312", 1080, 60)])
    assert v["format_id"] == "96" and a is None


def test_split_video_audio_current_youtube():
    fm = [f("233", v="none", a=None), f("234", v="none", a=None), f("269", 144, 15), f("311", 720, 60),
          f("312", 1080, 60), f("313", 1440, 60)]
    v, a = pick_hls_formats(fm, max_height=1080)
    assert v["format_id"] == "312" and a["format_id"] == "234"


def test_nothing_live():
    assert pick_hls_formats([{"format_id": "18", "protocol": "https", "url": "x"}]) == (None, None)


async def test_bot_check_is_retried_then_given_up(tmp_path):
    """YouTube's bot-check comes and goes: a resolve that hits it is retried, and only a check that lasts
    past give_up_s ends the session (it used to crash it on the first one)."""
    import asyncio

    import pytest

    from clipbot.ingest.hls import LiveHlsSource, StreamEnded
    from clipbot.youtube import BotCheckError

    src = LiveHlsSource("vid", tmp_path / "buf", give_up_s=60, backoff=(0.01, 0.01))
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise BotCheckError("Sign in to confirm you're not a bot")
        raise StreamEnded("over")

    src.resolve = flaky
    assert await src.run(lambda *_: None, asyncio.Event()) == "ended: over"
    assert len(calls) == 3 and src.stats.playlist_errors == 2

    always = LiveHlsSource("vid", tmp_path / "buf2", give_up_s=0.05, backoff=(0.01, 0.01))
    always.resolve = lambda: (_ for _ in ()).throw(BotCheckError("bot"))
    with pytest.raises(BotCheckError):
        await always.run(lambda *_: None, asyncio.Event())


def test_stuck_segments_force_a_re_resolve(tmp_path, monkeypatch):
    """The video playlist advances but nothing lands (segment 403s, or the audio playlist stopped advancing):
    after STUCK_S the source re-resolves, and a stuck audio format is avoided from then on."""
    import pytest

    from clipbot.ingest import hls

    src = hls.LiveHlsSource("vid", tmp_path / "buf")
    src.last_seq, src.audio_fid = 100, "234"
    t = [1000.0]
    monkeypatch.setattr(hls.time, "time", lambda: t[0])
    src._check_stuck(110, 0)  # starts the clock
    t[0] += 10
    src._check_stuck(115, 0)  # not long enough yet
    src._check_stuck(101, 0)  # caught up with the playlist head: not stuck
    t[0] += src.STUCK_S + 1
    with pytest.raises(hls._Expired):
        src._check_stuck(130, 0)  # segments failing: re-resolve, no format avoided
    assert not getattr(src, "avoid_formats", set())
    src._audio_behind = (131, 98)
    t[0] += src.STUCK_S + 1
    with pytest.raises(hls._Expired, match="audio 234 stuck"):
        src._check_stuck(140, 0)
    assert src.avoid_formats == {"234"}


def test_avoided_audio_falls_back_to_another_track_or_muxed():
    from clipbot.ingest.hls import LiveHlsSource

    def fmt(fid, h=None, v="avc1", a="none"):
        return {"format_id": fid, "protocol": "m3u8_native", "url": f"u{fid}", "height": h, "vcodec": v, "acodec": a}

    def resolved(formats, avoid):
        src = LiveHlsSource.__new__(LiveHlsSource)
        src.video_id, src.cookies, src.proxy, src.max_height = "vid", None, None, 1080
        src.stats = type("S", (), {"resolves": 0})()
        src.avoid_formats = avoid
        import clipbot.ingest.hls as hls
        orig = hls.extract
        hls.extract = lambda url, opts: {"live_status": "is_live", "formats": formats}
        try:
            src.resolve()
        finally:
            hls.extract = orig
        return src.url, src.audio_url

    split = [fmt("312", 1080), fmt("234", v="none", a="mp4a"), fmt("233", v="none", a="mp4a"), fmt("94", 480, a="mp4a")]
    assert resolved(split, set()) == ("u312", "u234")
    assert resolved(split, {"234"}) == ("u312", "u233")
    assert resolved(split, {"234", "233"}) == ("u94", None)  # muxed beats video without sound
