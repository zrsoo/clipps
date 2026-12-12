import csv
import shutil

import pytest

from clipbot import media
from clipbot.ingest.ringbuffer import GapError, RingBuffer, Segment

pytestmark = pytest.mark.skipif(media.find_tool("ffmpeg") is None, reason="ffmpeg required")
T0 = 1_700_000_000.0


@pytest.fixture(scope="module")
def segs(tmp_path_factory):
    """~2s MPEG-TS segments; boundaries come from ffmpeg (first one is longer: AAC priming)."""
    d = tmp_path_factory.mktemp("segs")
    media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
               "testsrc2=s=320x180:r=30:d=20", "-f", "lavfi", "-i", "sine=f=440:d=20", "-c:v", "libx264",
               "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-c:a", "aac", "-f", "segment",
               "-segment_time", "2", "-segment_list", d / "list.csv", "-segment_list_type", "csv",
               d / "%03d.ts"])
    out = []
    with open(d / "list.csv") as f:
        for i, row in enumerate(csv.reader(f)):
            out.append((i, float(row[1]), float(row[2]), d / row[0]))
    assert len(out) >= 8
    return out


def make_rb(tmp_path, segs, skip=()):
    rb = RingBuffer(tmp_path / "rb", retain_s=8, min_coverage=0.9)
    for i, a, b, p in segs:
        if i in skip:
            continue
        rb.add(Segment(i, T0 + a, b - a, str(p), T0 + b))
    return rb


def seg_at(segs, t):
    return next(s for s in segs if s[1] <= t < s[2])


def test_cut_and_duration(tmp_path, segs):
    rb = make_rb(tmp_path, segs)
    assert rb.continuity()["breaks"] == []
    t0, t1 = 5.0, 11.0
    first, last = seg_at(segs, t0), seg_at(segs, t1 - 1e-6)
    res = rb.cut(T0 + t0, T0 + t1, tmp_path / "cut.mp4")
    assert res.start_utc == pytest.approx(T0 + first[1])
    assert res.end_utc == pytest.approx(T0 + last[2])
    assert res.segments == last[0] - first[0] + 1
    assert res.coverage == pytest.approx(1.0)
    v = next(st for st in media.probe(res.path)["streams"] if st["codec_type"] == "video")
    assert float(v["duration"]) == pytest.approx(last[2] - first[1], abs=0.2)
    assert int(v["nb_frames"]) == round((last[2] - first[1]) * 30)
    assert 0 <= res.video_offset_s < 0.1  # TS audio-first offset, compensated via file_time()
    assert res.file_time(T0 + first[1]) == pytest.approx(res.video_offset_s)


def test_gap_detection(tmp_path, segs):
    missing = {3, 4}
    rb = make_rb(tmp_path, segs, skip=missing)
    assert len(rb.gaps) == 1
    gap = sum(segs[i][2] - segs[i][1] for i in missing)
    a, b = segs[2][1], segs[5][2]
    assert rb.coverage(T0 + a, T0 + b) == pytest.approx(1 - gap / (b - a), abs=1e-6)
    with pytest.raises(GapError):
        rb.cut(T0 + a, T0 + b, tmp_path / "x.mp4")
    rb.cut(T0 + segs[6][1], T0 + segs[8][2], tmp_path / "ok.mp4")  # fully covered region still cuts
    # the longest unbroken stretch of a window with a hole (an ad break inside a round), clamped to the window
    w0, w1 = T0 + segs[0][1] + 0.3, T0 + segs[-1][2] - 0.2
    ra, rb_ = rb.longest_run(w0, w1)
    assert ra == pytest.approx(T0 + segs[5][1]) and rb_ == pytest.approx(w1)
    assert rb.coverage(ra, rb_) == pytest.approx(1.0)
    rb.cut(ra, rb_, tmp_path / "run.mp4")


def test_evict_and_pin(tmp_path, segs):
    copies = []
    for i, a, b, p in segs:
        q = tmp_path / f"c{i}.ts"
        shutil.copy(p, q)
        copies.append((i, a, b, q))
    rb = make_rb(tmp_path, copies)
    now = 20.0
    horizon = now - rb.retain_s
    rb.pin("cand", T0 + 2, T0 + 5)
    rb.evict(T0 + now)
    assert rb.tail_utc == T0 + seg_at(segs, 2)[1]  # pinned window protects its segments (and later ones)
    rb.unpin("cand")
    rb.evict(T0 + now)
    first_kept = next(s for s in segs if s[2] >= horizon)
    assert rb.tail_utc == pytest.approx(T0 + first_kept[1])
    assert not (tmp_path / "c0.ts").exists() and (tmp_path / f"c{first_kept[0]}.ts").exists()
