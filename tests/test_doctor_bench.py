from clipbot.config import Settings
from clipbot.doctor import FAIL, OK, WARN, _bench_source, _grade


def test_grade_thresholds():
    assert _grade(12, 10, 4) == OK
    assert _grade(10, 10, 4) == OK
    assert _grade(5, 10, 4) == WARN
    assert _grade(3.9, 10, 4) == FAIL


def test_bench_source_prefers_the_largest_raw_window(tmp_path):
    s = Settings(output_dir=tmp_path)
    (tmp_path / "2026-12-06").mkdir()
    (tmp_path / "2026-12-06" / "rendered.mp4").write_bytes(b"x" * 500)
    raw = tmp_path / "_raw" / "vid"
    raw.mkdir(parents=True)
    (raw / "small.mp4").write_bytes(b"x" * 10)
    (raw / "big.mp4").write_bytes(b"x" * 100)
    assert _bench_source(s, None) == raw / "big.mp4"


def test_bench_source_falls_back_to_rendered_clips_then_none(tmp_path):
    s = Settings(output_dir=tmp_path)
    assert _bench_source(s, None) is None
    (tmp_path / "a.mp4").write_bytes(b"x")
    assert _bench_source(s, None) == tmp_path / "a.mp4"
    assert _bench_source(s, tmp_path / "missing.mp4") is None
