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
