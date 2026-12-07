"""SPEC §10.2 integration test: 10-minute VOD slice → `replay --speed max` → assert >= 1 candidate,
every accepted clip 1080x1920 with duration in bounds.

Fixture: first 600 s of WwZx1LvNwas (video + chat replay), built once into tests/.fixtures from the
local cache if present, else downloaded (yt-dlp section + partial chat walk); skipped when offline.
Judge: a recorded response, unless CLIPBOT_LIVE_JUDGE=1 (then the configured backend runs for real).
Run with: pytest -m integration"""
import json
import os
from pathlib import Path

import pytest

from clipbot import media
from clipbot.clip.judge import ClipDecision, JudgeResult
from clipbot.config import load_settings

pytestmark = pytest.mark.integration
VID, SLICE_S = "WwZx1LvNwas", 600
FIX = Path(__file__).parent / ".fixtures"
REPO = Path(__file__).parents[1]


def _fixture() -> tuple[Path, Path]:
    FIX.mkdir(exist_ok=True)
    video, chat = FIX / f"{VID}_0-{SLICE_S}.mp4", FIX / f"{VID}_0-{SLICE_S}.chat.jsonl"
    if video.exists() and chat.exists():
        return video, chat
    cache = REPO / "cache"
    try:
        if (cache / f"{VID}.mp4").exists():
            media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", cache / f"{VID}.mp4",
                       "-t", str(SLICE_S), "-c", "copy", "-movflags", "+faststart", video], timeout=300)
        else:
            import yt_dlp
            from yt_dlp.utils import download_range_func

            from clipbot.youtube import ydl_opts
            opts = ydl_opts(None, None, skip_download=False, format="bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]",
                            merge_output_format="mp4", outtmpl=str(video.with_suffix("")) + ".%(ext)s",
                            download_ranges=download_range_func(None, [(0, SLICE_S)]), force_keyframes_at_cuts=False)
            with yt_dlp.YoutubeDL(opts) as y:
                y.download([f"https://www.youtube.com/watch?v={VID}"])
        if (cache / f"{VID}.chat.jsonl").exists():
            lines = [l for l in (cache / f"{VID}.chat.jsonl").read_text(encoding="utf-8").splitlines()
                     if json.loads(l)["ts_utc"] <= SLICE_S]
            chat.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            from clipbot.ingest.chat_innertube import download_replay
            download_replay(VID, chat, SLICE_S, until_s=SLICE_S)
    except Exception as e:  # noqa: BLE001  offline / blocked
        for p in (video, chat):
            p.unlink(missing_ok=True)
        pytest.skip(f"fixture unavailable: {type(e).__name__}: {e}")
    return video, chat


class RecordedJudge:
    def __init__(self):
        self.dec = ClipDecision(**json.loads((Path(__file__).parent / "fixtures/judge_recorded.json").read_text()))

    async def decide(self, inp):
        return JudgeResult(self.dec, "recorded", {}, 0.0, 0.0)


def test_replay_slice_end_to_end(tmp_path, monkeypatch):
    video, chat = _fixture()
    if os.environ.get("CLIPBOT_LIVE_JUDGE") != "1":
        monkeypatch.setattr("clipbot.clip.worker.make_judge", lambda cfg, workdir: RecordedJudge())
    from clipbot.pipeline import replay_session

    s = load_settings(None, {"cache_dir": str(tmp_path / "cache"), "buffer": {"dir": str(tmp_path / "buffer")}})
    sess, stats = replay_session(s, str(video), chat_path=chat, out_dir=tmp_path / "out", quiet=True)
    assert stats["candidates"] >= 1, stats
    # the finished replay starts the VOD's cache retention clock and releases it
    key = sess.replay_info["key"]
    assert (tmp_path / "cache" / f"{key}.clipped").exists() and not (tmp_path / "cache" / f"{key}.inuse").exists()
    recs = sess.runner.records
    acc = [r for r in recs if r["status"] == "accepted"]
    assert acc, [r["status"] for r in recs]
    for r in acc:
        pr = media.probe(r["clip_path"])
        v = next(x for x in pr["streams"] if x["codec_type"] == "video")
        assert (v["width"], v["height"]) == (1080, 1920)
        d = float(pr["format"]["duration"])
        assert s.judge.min_len_s - 0.1 <= d <= s.judge.max_len_s + 0.1, d
        assert Path(r["sidecar_path"]).exists() and Path(r["thumb_path"]).exists()
        assert r["render"]["watermark"] == "on"  # the fixture's channel is in no campaign
    # `clipbot render <sidecar> --layout center_crop` re-renders in place (same file names)
    from clipbot.rerender import rerender

    side = Path(acc[0]["sidecar_path"])
    assert rerender(s, side, layout="center_crop") == 0
    d = json.loads(side.read_text(encoding="utf-8"))
    assert d["render"]["layout"] == "center_crop" and d["judge"]["layout"] == "center_crop"
    v = next(x for x in media.probe(side.with_suffix(".mp4"))["streams"] if x["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)


def test_replay_queue_handoff(tmp_path, monkeypatch):
    """Into the main output dir: clips that clear the bar go to the post queue (approved); near misses
    render into review_dir instead and are not queued."""
    video, chat = _fixture()
    queued = []
    monkeypatch.setattr("clipbot.post_queue.enqueue", lambda clip, **kw: queued.append((Path(clip), kw)) or None)
    from clipbot.pipeline import replay_session

    out, review = tmp_path / "out", tmp_path / "review"
    for score, want in ((6, "near_miss"), (8, "accepted")):
        judge = RecordedJudge()
        judge.dec = judge.dec.model_copy(update={"score": score, "clip_worthy": True, "duplicate_of_recent": False})
        monkeypatch.setattr("clipbot.clip.worker.make_judge", lambda cfg, workdir, j=judge: j)
        s = load_settings(None, {"cache_dir": str(tmp_path / "cache"), "buffer": {"dir": str(tmp_path / "buffer")},
                                 "output_dir": str(out), "queue": {"review_dir": str(review)}})
        queued.clear()
        sess, stats = replay_session(s, str(video), chat_path=chat, out_dir=out, quiet=True)
        recs = [r for r in sess.runner.records if r["status"] == want]
        assert recs, [r["status"] for r in sess.runner.records]
        for r in recs:
            assert Path(r["clip_path"]).exists() and Path(r["sidecar_path"]).exists()
        if want == "near_miss":
            assert all(Path(r["clip_path"]).is_relative_to(review) for r in recs) and not queued
        else:
            assert all(Path(r["clip_path"]).is_relative_to(out) for r in recs)
            assert sorted(c for c, _ in queued) == sorted(Path(r["clip_path"]) for r in recs)
            assert all(kw["approved"] and kw["queue"] is None and kw["live"] is False for _, kw in queued)  # a replay: picked by campaign
