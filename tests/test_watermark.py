import json

from clipbot import post_queue as pq
from clipbot.clip.render import watermark_filter, watermark_for
from clipbot.config import load_settings


def _queue(monkeypatch, tmp_path, campaigns):
    (tmp_path / "buffer").mkdir()
    (tmp_path / "buffer" / "post-queue.json").write_text(json.dumps({"campaigns": campaigns, "items": []}),
                                                         encoding="utf-8")
    real = pq.Paths
    monkeypatch.setattr(pq, "Paths", lambda root=tmp_path: real(root))


def test_watermark_on_plain_clips_off_on_campaign_clips(monkeypatch, tmp_path):
    _queue(monkeypatch, tmp_path, {"pilat": {"channels": ["pilat"], "hashtags": "#Pilat"},
                                   "emiru": {"channels": ["emiru"], "video_ids": ["twitch-v1"], "hashtags": ""}})
    s = load_settings(None)
    out = tmp_path / "clips" / "2026-12-07"
    wm, why = watermark_for(s, out / "IShowSpeed" / "abc123" / "Speed did a thing 💀")
    assert wm is not None and wm.name == "watermark.png" and wm.exists() and why == "on"
    assert watermark_for(s, out / "pilat" / "twitch-v9" / "Pilat did a thing")[1] == "skipped: campaign pilat"
    assert watermark_for(s, out / "emiru" / "twitch-v2" / "other VOD")[1] == "on"  # not a campaign VOD
    assert watermark_for(s, out / "emiru" / "twitch-v1" / "campaign VOD")[0] is None
    s.render.watermark_campaign_clips = True
    assert watermark_for(s, out / "pilat" / "twitch-v9" / "Pilat did a thing")[1] == "on"
    s.render.watermark = None
    assert watermark_for(s, out / "IShowSpeed" / "abc123" / "x") == (None, "off")


def test_unreadable_queue_leaves_it_off(monkeypatch, tmp_path):
    (tmp_path / "buffer").mkdir()
    (tmp_path / "buffer" / "post-queue.json").write_text("{broken", encoding="utf-8")
    real = pq.Paths
    monkeypatch.setattr(pq, "Paths", lambda root=tmp_path: real(root))
    wm, why = watermark_for(load_settings(None), tmp_path / "clips" / "d" / "IShowSpeed" / "v" / "t")
    assert wm is None and why.startswith("skipped")


def test_filter_places_a_translucent_circle_bottom_center():
    r = load_settings(None).render
    f = watermark_filter(3, "vs", "v", r)
    assert f.startswith("[3:v]scale=140:140") and "colorchannelmixer=aa=0.500" in f
    assert "overlay=x=(W-w)/2:y=H-h-130" in f and f.endswith("[v]")


def test_under_hook_position_follows_the_banner():
    from clipbot.clip.captions import hook_box_bottom
    from clipbot.clip.render import watermark_top

    s = load_settings(None)
    assert watermark_top(s, "ANY HOOK") is None  # default: bottom
    s.render.watermark_position = "under_hook"
    one, two = "SPEED VS THE BANANA", "SPEED LIFTS THE TROPHY"  # 1 and 2 lines at hook_wrap_chars=20
    assert hook_box_bottom(one, s.captions) == 300 and hook_box_bottom(two, s.captions) == 332  # libass: 302 / 331
    assert watermark_top(s, one) == 320 and watermark_top(s, two) == 352
    assert watermark_top(s, None) == s.captions.hook_y - 70  # no hook: centred where it would be
    f = watermark_filter(1, "vs", "v", s.render, 352)
    assert "overlay=x=(W-w)/2:y=352:" in f
