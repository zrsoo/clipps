import json
import os
import time

from clipbot import cache as vod_cache

DAY = 86400.0


def _vod(cache, key, age_s=0.0):
    """A replayed VOD's files, all last touched `age_s` ago."""
    cache.mkdir(exist_ok=True)
    files = [cache / f"{key}.mp4", cache / f"{key}.meta.json", cache / f"{key}.chat.jsonl", cache / f"{key}.rms05.npz"]
    for f in files:
        f.write_bytes(b"x" * 10)
    segs = cache / f"{key}.segs"
    segs.mkdir()
    (segs / "000000.ts").write_bytes(b"y" * 5)
    t = time.time() - age_s
    for p in [*files, segs]:
        os.utime(p, (t, t))


def _clip(cache, key, ago_s):
    vod_cache.mark_inuse(cache, key)
    vod_cache.release(cache, key, clipped=True)
    (cache / f"{key}.clipped").write_text(json.dumps({"clipped_at": time.time() - ago_s}), encoding="utf-8")


def test_prune_deletes_only_vods_clipped_past_retention(tmp_path):
    c = tmp_path / "cache"
    _vod(c, "twitch-v1", age_s=3 * DAY)
    _vod(c, "twitch-v12", age_s=3 * DAY)  # twitch-v1 is a prefix of this key: its prune must not touch it
    _vod(c, "speedvod1", age_s=3 * DAY)  # never clipped (an eval VOD): kept forever
    _clip(c, "twitch-v1", 2.5 * DAY)
    _clip(c, "twitch-v12", 1 * DAY)
    freed = vod_cache.prune(c, 2.0)
    assert [k for k, _ in freed] == ["twitch-v1"]
    assert freed[0][1] == 4 * 10 + 5
    assert not list(c.glob("twitch-v1.*"))
    assert (c / "twitch-v12.mp4").exists() and (c / "twitch-v12.clipped").exists()
    assert (c / "speedvod1.mp4").exists()


def test_prune_skips_running_replays_and_recent_files(tmp_path):
    c = tmp_path / "cache"
    _vod(c, "a", age_s=3 * DAY)
    _clip(c, "a", 3 * DAY)
    (c / "a.inuse").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")  # this process: alive
    _vod(c, "b", age_s=60)  # re-downloading right now
    _clip(c, "b", 3 * DAY)
    assert vod_cache.prune(c, 2.0) == []
    # a dead replay's .inuse doesn't block, and goes with the rest
    (c / "a.inuse").write_text(json.dumps({"pid": 2**30}), encoding="utf-8")
    assert [k for k, _ in vod_cache.prune(c, 2.0)] == ["a"]
    assert not list(c.glob("a.*"))


def test_dry_run_and_disabled(tmp_path):
    c = tmp_path / "cache"
    _vod(c, "a", age_s=3 * DAY)
    _clip(c, "a", 3 * DAY)
    assert vod_cache.prune(c, 0) == []
    assert [k for k, _ in vod_cache.prune(c, 2.0, dry_run=True)] == ["a"]
    assert (c / "a.mp4").exists()


def test_rereplay_restarts_the_clock(tmp_path):
    c = tmp_path / "cache"
    _vod(c, "a", age_s=3 * DAY)
    _clip(c, "a", 3 * DAY)
    vod_cache.mark_inuse(c, "a")  # a new replay starts: the old clipped time is gone
    assert not (c / "a.clipped").exists()
    assert vod_cache.prune(c, 2.0) == []
    vod_cache.release(c, "a", clipped=False)  # it crashed: kept, no marker
    assert not (c / "a.inuse").exists() and not (c / "a.clipped").exists()
    st = {e.key: e for e in vod_cache.status(c, 2.0)}
    assert st["a"].clipped_at is None and not st["a"].inuse
    vod_cache.release(c, "a", clipped=True)
    e = {e.key: e for e in vod_cache.status(c, 2.0)}["a"]
    assert abs(e.expires_at - (time.time() + 2 * DAY)) < 60
