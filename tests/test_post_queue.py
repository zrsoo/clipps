import json
from datetime import date as real_date
from datetime import datetime as real_dt

import pytest

from clipbot import post_queue as pq

CAMPAIGNS = {
    "emiru": {"name": "Emiru", "submit_url": "https://example.invalid/c/1", "hashtags": "#fortnitecreative #uefn",
              "channels": ["emiru", "twitch:ExtraEmily"], "video_ids": ["twitch-v1", "twitch-v2"]},
}


@pytest.fixture
def root(tmp_path):
    (tmp_path / "buffer").mkdir()
    (tmp_path / "buffer" / "post-queue.json").write_text(json.dumps({"campaigns": CAMPAIGNS, "items": [], "settings": {"daily_cap": 10, "min_gap_min": {}}}),
                                                         encoding="utf-8")
    return tmp_path


def clip(root, title, channel="emiru", vid="twitch-v1", base="clips"):
    d = root / base / "2026-11-30" / channel / vid
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{title}.mp4"
    p.write_bytes(b"0" * 1000)  # under the upload limit: copied, not re-encoded
    (d / f"{title}.json").write_text(json.dumps({"candidate_id": f"{vid}_{title}", "video_id": vid,
                                                 "peak_utc": 1.0, "judge": {"title": title, "score": 6}}),
                                     encoding="utf-8")
    return p


def at(monkeypatch, y, m, d, hh, mm):
    class D(real_date):
        @classmethod
        def today(cls):
            return real_date(y, m, d)

    class T(real_dt):
        @classmethod
        def now(cls, tz=None):
            t = real_dt(y, m, d, hh, mm)
            return t if tz is None else t.astimezone(tz)

    monkeypatch.setattr(pq, "date", D)
    monkeypatch.setattr(pq, "datetime", T)


def run_round(root, capsys):
    """Call `next` until null, recording every post_now platform. Returns ({platform: n}, reason)."""
    per = {p: 0 for p in pq.PLATFORMS}
    while True:
        pq.main(["next"], root=root)
        out = capsys.readouterr()
        if out.out.strip() == "null":
            return per, out.err.strip()
        it = json.loads(out.out)
        assert it["post_now"]
        for p in it["post_now"]:
            per[p] += 1
            pq.main(["record", str(it["id"]), p, "https://example.invalid/x"], root=root)


def test_campaign_matching():
    q = {"campaigns": CAMPAIGNS}
    assert pq.campaign_for(q, "Emiru", "twitch-v1") == "emiru"
    assert pq.campaign_for(q, "twitch:extraemily", "twitch-v2") == "emiru"
    assert pq.campaign_for(q, "emiru", "twitch-v9") is None  # footage outside the campaign's streams
    assert pq.campaign_for(q, "IShowSpeed", "abc") is None


def test_enqueue(root):
    a = pq.enqueue(clip(root, "Emiru did a thing 💀"), approved=True, origin="test", root=root)
    assert a["campaign"] == "emiru" and a["caption"] == "Emiru did a thing 💀 #fortnitecreative #uefn"
    assert a["file"] == "buffer/upload/emiru/Emiru did a thing 💀.mp4" and (root / a["file"]).exists()
    assert a["todo"] == pq.PLATFORMS and a["approved"]
    assert pq.enqueue(clip(root, "Emiru did a thing 💀"), approved=True, origin="test", root=root) is None  # once
    b = pq.enqueue(clip(root, "Speed did a thing", "IShowSpeed", "yt1"), approved=False, origin="test", root=root)
    assert b["campaign"] is None and b["caption"] == "Speed did a thing" and b["id"] == 2
    assert b["file"].startswith("buffer/upload/no-campaign/")


def test_rounds_split_posts_and_cap_per_platform(root, monkeypatch, capsys):
    for i in range(9):  # instagram only
        pq.enqueue(clip(root, f"ig{i}"), approved=True, origin="t", root=root, platforms=["instagram"])
    for i in range(14):  # all four platforms
        pq.enqueue(clip(root, f"all{i}"), approved=True, origin="t", root=root)
    pq.enqueue(clip(root, "not approved"), approved=False, origin="t", root=root)
    at(monkeypatch, 2026, 12, 7, 1, 50)
    r1, why1 = run_round(root, capsys)
    assert "round 1 done" in why1
    at(monkeypatch, 2026, 12, 7, 2, 50)
    r2, why2 = run_round(root, capsys)
    assert "daily cap" in why2
    total = {p: r1[p] + r2[p] for p in pq.PLATFORMS}
    assert total == {"youtube": 10, "tiktok": 10, "instagram": 10, "x": 10}
    assert abs(sum(r1.values()) - sum(r2.values())) <= 4  # about half the posts in each round
    at(monkeypatch, 2026, 12, 8, 1, 50)  # next night picks up what the cap left
    r3, _ = run_round(root, capsys)
    assert r3["instagram"] > 0 and r3["youtube"] > 0


def test_unfinished_claim_comes_back_first(root, monkeypatch, capsys):
    for i in range(4):
        pq.enqueue(clip(root, f"c{i}"), approved=True, origin="t", root=root)
    at(monkeypatch, 2026, 12, 7, 1, 50)
    pq.main(["next"], root=root)
    first = json.loads(capsys.readouterr().out)
    pq.main(["record", str(first["id"]), "youtube", "u"], root=root)  # run dies after one platform
    pq.main(["next"], root=root)
    again = json.loads(capsys.readouterr().out)
    assert again["id"] == first["id"] and again["post_now"] == ["tiktok", "instagram", "x"]


def test_sync_review(root):
    review = root / "review"
    up = clip(root, "Emiru near miss", base="review")
    down = clip(root, "Emiru meh", base="review")

    def label(path, cid, lab):
        with open(review / "labels.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"candidate_id": cid, "label": lab}) + "\n")

    label(review, "twitch-v1_Emiru near miss", "up")
    label(review, "twitch-v1_Emiru meh", "down")
    changed = pq.sync_review(root, review)
    assert changed == ["queued #1: Emiru near miss"]
    q = pq.load(pq.Paths(root))
    assert q["items"][0]["approved"] and q["items"][0]["campaign"] == "emiru"
    assert q["items"][0]["source"] == up.relative_to(root).as_posix()
    assert pq.sync_review(root, review) == []  # idempotent
    label(review, "twitch-v1_Emiru near miss", "down")  # changed my mind before it was posted
    assert pq.sync_review(root, review) == ["unapproved #1: Emiru near miss"]
    assert not down.with_suffix(".mp4").name in [it["title"] for it in pq.load(pq.Paths(root))["items"]]


def test_campaign_clips_take_the_slots_first(root, monkeypatch, capsys):
    for i in range(10):  # queued first, no campaign: fills every platform's cap on its own
        pq.enqueue(clip(root, f"speed{i}", "IShowSpeed", "yt1"), approved=True, origin="t", root=root)
    for i in range(3):  # campaign clips queued later
        pq.enqueue(clip(root, f"emiru{i}"), approved=True, origin="t", root=root)
    at(monkeypatch, 2026, 12, 7, 2, 50)  # round 2: hands out the whole day
    order = []
    while True:
        pq.main(["next"], root=root)
        out = capsys.readouterr().out.strip()
        if out == "null":
            break
        it = json.loads(out)
        order.append(it["title"])
        for p in it["post_now"]:
            pq.main(["record", str(it["id"]), p, "u"], root=root)
    assert order[:3] == ["emiru0", "emiru1", "emiru2"]  # campaign first, in queue order
    assert order[3:] == [f"speed{i}" for i in range(7)]  # the last 3 Speed clips wait for tomorrow
    q = json.loads((root / "buffer" / "post-queue.json").read_text(encoding="utf-8"))
    assert [it["title"] for it in q["items"] if it["todo"]] == ["speed7", "speed8", "speed9"]


def _next_live(root, capsys):
    pq.main(["next-live"], root=root)
    out = capsys.readouterr()
    return None if out.out.strip() == "null" else json.loads(out.out), out.err


def test_live_queue_posts_one_clip_an_hour_with_no_cap(root, monkeypatch, capsys):
    """A live backlog (clips older than live_fresh_min) drains one clip an hour, all platforms, no daily
    cap; the nightly `next` never sees live clips and they don't use its cap."""
    at(monkeypatch, 2026, 12, 7, 9, 0)  # queued in the morning: a backlog by 14:00
    for i in range(3):
        pq.enqueue(clip(root, f"main{i}", "IShowSpeed", "yt1"), approved=True, origin="t", root=root)
    for i in range(5):
        pq.enqueue(clip(root, f"live{i}", "IShowSpeed", "yt2"), approved=True, origin="t", root=root, queue="live")
    pq.enqueue(clip(root, "campaign live"), approved=True, origin="t", root=root, queue="live")
    at(monkeypatch, 2026, 12, 7, 14, 0)
    it, _ = _next_live(root, capsys)
    assert it["title"] == "campaign live" and it["post_now"] == pq.PLATFORMS  # campaign first
    assert _next_live(root, capsys)[0]["id"] == it["id"]  # not finished: comes back, nothing new claimed
    for x in pq.PLATFORMS:
        pq.main(["record", str(it["id"]), x, "u"], root=root)
    got, why = _next_live(root, capsys)
    assert got is None and "backlog: one clip per" in why
    titles = []
    for h in range(15, 21):  # one per hour, past any daily cap
        at(monkeypatch, 2026, 12, 7, h, 0)
        got, _ = _next_live(root, capsys)
        if got is None:
            break
        titles.append(got["title"])
        for x in got["post_now"]:
            pq.main(["record", str(got["id"]), x, "u"], root=root)
    assert titles == [f"live{i}" for i in range(5)]
    assert _next_live(root, capsys)[1] == "live queue empty\n"
    at(monkeypatch, 2026, 12, 7, 2, 50)  # the nightly run: main clips only, its cap untouched by live posts
    per, _ = run_round(root, capsys)
    assert per == {x: 3 for x in pq.PLATFORMS}


def test_move_between_queues(root, capsys):
    a = pq.enqueue(clip(root, "a", "IShowSpeed", "yt1"), approved=True, origin="t", root=root)
    b = pq.enqueue(clip(root, "b", "IShowSpeed", "yt1"), approved=True, origin="t", root=root)
    pq.main(["record", str(b["id"]), "x", "u"], root=root)
    pq.main(["move", "live", str(a["id"])], root=root)
    with pytest.raises(SystemExit):
        pq.main(["move", "live", str(b["id"])], root=root)  # already posted somewhere: stays
    q = json.loads((root / "buffer" / "post-queue.json").read_text(encoding="utf-8"))
    assert [pq.queue_of(it) for it in q["items"]] == ["live", "main"]


def test_caption_gets_the_judges_hashtags(root, capsys):
    p = clip(root, "Speed played ping pong 😭", "IShowSpeed", "yt1")
    meta = json.loads(p.with_suffix(".json").read_text(encoding="utf-8"))
    meta["judge"]["hashtags"] = ["#IShowSpeed", "ping pong", "#fyp", "#china", "#ishowspeed", "#extra"]
    p.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")
    a = pq.enqueue(p, approved=True, origin="t", root=root)
    assert a["hashtags"] == ["#ishowspeed", "#pingpong", "#china"]  # cleaned, spam dropped, 3 at most
    assert a["caption"] == "Speed played ping pong 😭 #ishowspeed #pingpong #china"
    b = pq.enqueue(clip(root, "Emiru won"), approved=True, origin="t", root=root)  # older clip: no judge tags
    assert b["caption"] == "Emiru won #fortnitecreative #uefn"
    assert pq.build_caption("t", "#a #b #c #d", ["#a", "#x", "#y"]) == "t #a #b #c #d #x"  # campaign tags win, 5 at most
    pq.main(["tags", str(b["id"]), "emiru", "#Fortnite"], root=root)
    q = json.loads((root / "buffer" / "post-queue.json").read_text(encoding="utf-8"))
    assert q["items"][1]["caption"] == "Emiru won #fortnitecreative #uefn #emiru #fortnite"
    pq.main(["record", str(a["id"]), "x", "u"], root=root)
    with pytest.raises(SystemExit):
        pq.main(["tags", str(a["id"]), "other"], root=root)  # posted: the caption stays as it went out


def test_fresh_live_clips_post_right_away(root, monkeypatch, capsys):
    at(monkeypatch, 2026, 12, 7, 9, 0)
    old = [pq.enqueue(clip(root, f"old{i}", "IShowSpeed", "yt1"), approved=True, origin="t", root=root, queue="live")
           for i in range(2)]
    at(monkeypatch, 2026, 12, 7, 14, 0)
    new = [pq.enqueue(clip(root, f"new{i}", "IShowSpeed", "yt2"), approved=True, origin="t", root=root, queue="live")
           for i in range(2)]
    at(monkeypatch, 2026, 12, 7, 14, 5)
    got = []
    for _ in range(4):  # back-to-back runs: both fresh clips go now, ahead of the older backlog
        it, why = _next_live(root, capsys)
        if it is None:
            break
        got.append(it["title"])
        for x in it["post_now"]:
            pq.main(["record", str(it["id"]), x, "u"], root=root)
    # fresh clips don't move the backlog's clock (user, 2026-12-11): no backlog clip has gone yet, so old0
    # follows at once, then old1 waits live_every_min after old0
    assert got == ["new0", "new1", "old0"]
    it, why = _next_live(root, capsys)
    assert it is None and "backlog" in why
    at(monkeypatch, 2026, 12, 7, 15, 5)
    assert _next_live(root, capsys)[0]["title"] == "old1"
    assert [o["title"] for o in old] == ["old0", "old1"] and len(new) == 2


def test_main_queue_is_only_for_campaign_vod_clips(root):
    def side(p, mode):
        meta = json.loads(p.with_suffix(".json").read_text(encoding="utf-8"))
        meta["mode"] = mode
        p.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")
        return p
    vod_camp = pq.enqueue(side(clip(root, "e1"), "replay"), approved=True, origin="t", root=root, queue=None)
    live_camp = pq.enqueue(side(clip(root, "e2"), "live"), approved=True, origin="t", root=root, queue=None)
    vod_none = pq.enqueue(side(clip(root, "s1", "IShowSpeed", "yt1"), "replay"), approved=True, origin="t", root=root, queue=None)
    old_none = pq.enqueue(clip(root, "s2", "IShowSpeed", "yt1"), approved=True, origin="t", root=root, queue=None)  # no mode
    live_flag = pq.enqueue(clip(root, "e3"), approved=True, origin="t", root=root, queue=None, live=True)
    assert [vod_camp["queue"], live_camp["queue"], vod_none["queue"], old_none["queue"], live_flag["queue"]] == \
        ["main", "live", "live", "live", "live"]


def test_paused_platform_is_skipped_then_drains_hourly(root, monkeypatch, capsys):
    """A paused platform (a bot check) stays in todo but nothing is posted there; the clip still posts
    everywhere else. After unpause the leftovers drain one an hour, not in a burst."""
    at(monkeypatch, 2026, 12, 7, 20, 0)
    pq.main(["pause", "instagram"], root=root)
    capsys.readouterr()
    clips = [pq.enqueue(clip(root, f"live{i}", "IShowSpeed", "yt1"), approved=True, origin="t", root=root, queue="live")
             for i in range(2)]
    ig_only = pq.enqueue(clip(root, "emiru ig", "emiru"), approved=True, origin="t", root=root,
                         queue="main", platforms=["instagram"])
    at(monkeypatch, 2026, 12, 7, 20, 5)
    for c in clips:  # fresh: both go now, without Instagram
        it, _ = _next_live(root, capsys)
        assert it["id"] == c["id"] and it["post_now"] == ["youtube", "tiktok", "x"]
        for x in it["post_now"]:
            pq.main(["record", str(it["id"]), x, "u"], root=root)
    assert _next_live(root, capsys)[1] == "live queue empty\n"
    at(monkeypatch, 2026, 12, 8, 2, 50)
    pq.main(["next"], root=root)
    assert capsys.readouterr().out.strip() == "null"  # the Instagram-only main clip waits too
    pq.main(["list"], root=root)
    assert capsys.readouterr().out.startswith("PAUSED: instagram")
    at(monkeypatch, 2026, 12, 8, 9, 0)
    pq.main(["unpause", "instagram"], root=root)
    capsys.readouterr()
    it, _ = _next_live(root, capsys)
    assert it["id"] == clips[0]["id"] and it["post_now"] == ["instagram"]
    pq.main(["record", str(it["id"]), "instagram", "u"], root=root)
    got, why = _next_live(root, capsys)
    assert got is None and "backlog: one clip per" in why  # no burst
    at(monkeypatch, 2026, 12, 8, 10, 0)
    assert _next_live(root, capsys)[0]["id"] == clips[1]["id"]
    pq.main(["next"], root=root)
    assert json.loads(capsys.readouterr().out)["id"] == ig_only["id"]


def test_release_lifts_a_hold(root, monkeypatch, capsys):
    at(monkeypatch, 2026, 12, 7, 20, 0)
    a = pq.enqueue(clip(root, "a", "IShowSpeed", "yt1"), approved=True, origin="t", root=root, queue="live")
    pq.main(["hold", str(a["id"]), "bot check"], root=root)
    assert _next_live(root, capsys)[0] is None
    pq.main(["release", str(a["id"])], root=root)
    assert _next_live(root, capsys)[0]["id"] == a["id"]
    with pytest.raises(SystemExit):
        pq.main(["release", str(a["id"])], root=root)


def _set(root, **kw):
    f = root / "buffer" / "post-queue.json"
    q = json.loads(f.read_text(encoding="utf-8"))
    q["settings"].update(kw)
    f.write_text(json.dumps(q), encoding="utf-8")


def test_instagram_gets_one_post_per_gap(root, monkeypatch, capsys):
    """Fresh clips post everywhere at once except Instagram, which takes at most one per 30 min;
    the Reels left over catch up newest first, outside the hourly backlog."""
    _set(root, min_gap_min={"instagram": 30})
    clips, got = [], []
    for i, mm in enumerate((0, 7, 14)):  # a burst: each clip goes as soon as it's queued
        at(monkeypatch, 2026, 12, 8, 1, mm)
        clips.append(pq.enqueue(clip(root, f"live{i}", "rampagejackson", "kick-1"), approved=True, origin="t",
                                root=root, queue="live"))
        it, _ = _next_live(root, capsys)
        got.append(it["post_now"])
        for x in it["post_now"]:
            pq.main(["record", str(it["id"]), x, "u"], root=root)
    assert got == [pq.PLATFORMS, ["youtube", "tiktok", "x"], ["youtube", "tiktok", "x"]]
    at(monkeypatch, 2026, 12, 8, 1, 25)
    it, why = _next_live(root, capsys)
    assert it is None and "minimum gap: instagram" in why
    q = json.loads((root / "buffer" / "post-queue.json").read_text(encoding="utf-8"))
    q["items"][1]["claimed_at"] = "2026-12-08T01:20:00+02:00"  # re-claimed later (a backlog run): still the oldest clip
    (root / "buffer" / "post-queue.json").write_text(json.dumps(q), encoding="utf-8")
    at(monkeypatch, 2026, 12, 8, 1, 31)  # 31 min after the first Reel: the newest clip catches up first
    it, _ = _next_live(root, capsys)
    assert it["id"] == clips[2]["id"] and it["post_now"] == ["instagram"]
    pq.main(["record", str(it["id"]), "instagram", "u"], root=root)
    at(monkeypatch, 2026, 12, 8, 1, 45)
    assert _next_live(root, capsys)[0] is None
    at(monkeypatch, 2026, 12, 8, 2, 2)
    it, _ = _next_live(root, capsys)
    assert it["id"] == clips[1]["id"] and it["post_now"] == ["instagram"]


def test_unclaim_gives_the_gap_back(root, monkeypatch, capsys):
    """A run that is handed Instagram but posts nothing (no browser) unclaims it: the gap counts from
    the last real Reel again, not from the failed hand-out."""
    _set(root, min_gap_min={"instagram": 30})
    at(monkeypatch, 2026, 12, 8, 1, 0)
    a = pq.enqueue(clip(root, "a", "rampagejackson", "kick-1"), approved=True, origin="t", root=root, queue="live")
    it, _ = _next_live(root, capsys)
    for x in it["post_now"]:
        pq.main(["record", str(a["id"]), x, "u"], root=root)
    at(monkeypatch, 2026, 12, 8, 1, 40)
    b = pq.enqueue(clip(root, "b", "rampagejackson", "kick-1"), approved=True, origin="t", root=root, queue="live")
    it, _ = _next_live(root, capsys)
    assert "instagram" in it["post_now"]  # handed out, but the browser wasn't there: nothing posted
    at(monkeypatch, 2026, 12, 8, 1, 45)
    it, _ = _next_live(root, capsys)
    assert it is None or "instagram" not in it["post_now"]  # inside the gap counted from the failed hand-out
    pq.main(["unclaim", "instagram"], root=root)
    assert "01:00" in capsys.readouterr().out
    it, _ = _next_live(root, capsys)
    assert it["id"] == b["id"] and "instagram" in it["post_now"]


def test_nightly_run_keeps_the_instagram_gap(root, monkeypatch, capsys):
    _set(root, min_gap_min={"instagram": 30})
    at(monkeypatch, 2026, 12, 8, 1, 0)
    a, b = (pq.enqueue(clip(root, t), approved=True, origin="t", root=root, platforms=["instagram"]) for t in "ab")
    at(monkeypatch, 2026, 12, 8, 2, 50)
    per, why = run_round(root, capsys)
    assert per["instagram"] == 1 and "minimum gap: instagram" in why
    at(monkeypatch, 2026, 12, 8, 3, 25)
    per, _ = run_round(root, capsys)
    assert per["instagram"] == 1


def test_backlog_batch_drains_on_its_own_clock(root, monkeypatch, capsys):
    """`--backlog` clips (a VOD batch) are never fresh: one per live_every_min (here 240), and a fresh live
    clip posts at once without pushing the next batch clip back (user, 2026-12-11)."""
    at(monkeypatch, 2026, 12, 11, 20, 0)
    pq.main(["add", "--approve", "--queue", "live", "--backlog",
             *(str(clip(root, f"vod{i}", "IShowSpeed", "yt1")) for i in range(3))], root=root)
    capsys.readouterr()
    q = json.loads((root / "buffer" / "post-queue.json").read_text(encoding="utf-8"))
    q["settings"]["live_every_min"] = 240
    (root / "buffer" / "post-queue.json").write_text(json.dumps(q), encoding="utf-8")

    def post(it):
        for x in it["post_now"]:
            pq.main(["record", str(it["id"]), x, "u"], root=root)

    it, _ = _next_live(root, capsys)
    assert it["title"] == "vod0"  # the first goes now
    post(it)
    assert _next_live(root, capsys)[0] is None  # the rest wait, though they were just added
    at(monkeypatch, 2026, 12, 11, 22, 0)
    live = pq.enqueue(clip(root, "live0", "IShowSpeed", "yt2"), approved=True, origin="t", root=root, queue="live")
    it, _ = _next_live(root, capsys)
    assert it["title"] == "live0"  # a live clip skips the line
    post(it)
    at(monkeypatch, 2026, 12, 12, 0, 1)  # 4 h after vod0, not after live0
    assert _next_live(root, capsys)[0]["title"] == "vod1" and live
