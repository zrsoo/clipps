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
    (tmp_path / "buffer" / "post-queue.json").write_text(json.dumps({"campaigns": CAMPAIGNS, "items": [], "settings": {"daily_cap": 10}}),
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
