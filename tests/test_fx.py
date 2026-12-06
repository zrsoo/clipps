import numpy as np
import pytest

from clipbot import media
from clipbot.clip import fx
from clipbot.clip.fx import SpeedSpan, TimeMap, plan_speed
from clipbot.clip.judge import ClipDecision, SpeedFx, decision_schema
from clipbot.config import EffectsCfg

CFG = EffectsCfg(zoom_enabled=True)  # exercise the zoom path; it is off by default


def words(*spans):
    return [{"word": f"w{i}", "start": a, "end": b, "probability": 1.0} for i, (a, b) in enumerate(spans)]


W = words((1.0, 1.4), (1.5, 1.9), (2.0, 2.6), (2.7, 3.0), (5.0, 5.5), (6.0, 6.4))


def test_timemap_slow_and_fast():
    tm = TimeMap(SpeedSpan(2.0, 4.0, "slow_deep", 0.5))
    assert tm.out(1.0) == 1.0
    assert tm.out(3.0) == pytest.approx(4.0)
    assert tm.out(4.0) == pytest.approx(6.0)
    assert tm.out(5.0) == pytest.approx(7.0)
    assert tm.duration(10.0) == pytest.approx(12.0)
    fast = TimeMap(SpeedSpan(2.0, 5.0, "chipmunk", 1.5))
    assert fast.out(5.0) == pytest.approx(4.0) and fast.duration(10.0) == pytest.approx(9.0)
    assert TimeMap().out(3.3) == 3.3


def test_plan_speed_snaps_to_word_boundaries():
    # window-relative marks with clip start at 10: start inside word 1, end inside word 3 → snapped outward
    sp = plan_speed([SpeedFx(start_s=11.6, end_s=12.8, kind="slow_deep")], 10.0, 8.0, W, CFG)
    assert (sp.start, sp.end) == (1.5, 3.0) and sp.factor == CFG.slow_factor
    sp = plan_speed([SpeedFx(start_s=11.0, end_s=12.6, kind="chipmunk")], 10.0, 8.0, W, CFG)
    assert (sp.start, sp.end) == (1.0, 2.6) and sp.factor == CFG.fast_factor


def test_plan_speed_caps_length_at_word_end():
    sp = plan_speed([SpeedFx(start_s=1.0, end_s=7.0, kind="slow_deep")], 0.0, 8.0, W, CFG)
    assert sp.start == 1.0 and sp.end == 3.0  # last word end within max_span_s (4 s)


def test_plan_speed_rejects_short_off_and_too_long_clip():
    assert plan_speed([SpeedFx(start_s=1.0, end_s=1.1, kind="slow_deep")], 0.0, 8.0, [], CFG) is None
    assert plan_speed([], 0.0, 8.0, W, CFG) is None
    assert plan_speed([SpeedFx(start_s=1.0, end_s=3.0, kind="slow_deep")], 0.0, 8.0, W,
                      CFG.model_copy(update={"speed_enabled": False})) is None
    # 58 s clip + slowing 2 s at 0.7x → 58.9 s ok; 58.5 s clip → over 59 s
    assert plan_speed([SpeedFx(start_s=1.0, end_s=3.0, kind="slow_deep")], 0.0, 58.0, W, CFG) is not None
    assert plan_speed([SpeedFx(start_s=1.0, end_s=3.0, kind="slow_deep")], 0.0, 58.5, W, CFG) is None


def test_zoom_expr():
    assert fx.zoom_expr([], None, CFG) == ""
    e = fx.zoom_expr([2.0, 5.0], (6.0, 9.0, "slow_deep"), CFG)
    assert e.startswith("1+") and e.count("exp(") == 2 and "between(it,6.000,9.000)" in e
    assert "between(it,6" not in fx.zoom_expr([2.0], (6.0, 9.0, "chipmunk"), CFG)
    assert fx.zoom_expr([2.0], None, CFG.model_copy(update={"zoom_enabled": False})) == ""


def test_schema_and_old_decisions():
    sch = decision_schema()
    assert "speed_fx" in sch["required"] and sch["$defs"]["SpeedFx"]["additionalProperties"] is False
    d = ClipDecision(clip_worthy=True, score=8, category="funny", start_s=1, end_s=12, peak_s=5, title="t",
                     hook_text="h", layout="center_crop", duplicate_of_recent=False, reason="r")
    assert d.speed_fx == []


needs_ffmpeg = pytest.mark.skipif(media.find_tool("ffmpeg") is None, reason="ffmpeg not installed")


def dominant_hz(y: np.ndarray, sr: int) -> float:
    spec = np.abs(np.fft.rfft(y * np.hanning(len(y))))
    return float(np.fft.rfftfreq(len(y), 1 / sr)[int(np.argmax(spec))])


@needs_ffmpeg
def test_warp_and_zoom_run_in_ffmpeg(tmp_path):
    """Slowing 2..4 s at 0.7x: output is 6.857 s long, the tone in the span drops 440 → 308 Hz, the rest keeps
    its pitch; the zoom punch filter runs on the same graph."""
    sp = SpeedSpan(2.0, 4.0, "slow_deep", 0.7)
    tm = TimeMap(sp)
    zexpr = fx.zoom_expr([1.0, tm.out(5.0)], (tm.out(2.0), tm.out(4.0), "slow_deep"), CFG)
    graph = ";".join([fx.warp_video(sp, "0:v", "vw", 30), "[vw]scale=360:640[base]",
                      fx.zoom_filter(zexpr, "base", "v", 360, 640, 30, CFG.zoom_center_y),
                      fx.warp_audio(sp, "0:a", "a")])
    out = tmp_path / "w.mp4"
    media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-t", "6",
               "-i", "testsrc2=s=320x240:r=30[out0];sine=f=440:r=48000[out1]", "-filter_complex", graph,
               "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le",
               out.with_suffix(".mkv")], timeout=120)
    out = out.with_suffix(".mkv")
    pr = media.probe(out)
    assert abs(float(pr["format"]["duration"]) - tm.duration(6.0)) < 0.1

    def audio(t0, t1):
        cp = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", str(t0), "-t", str(t1 - t0),
                        "-i", out, "-map", "0:a", "-ac", "1", "-ar", "48000", "-f", "f32le", "-"])
        return np.frombuffer(cp.stdout, dtype=np.float32)

    assert dominant_hz(audio(0.5, 1.5), 48000) == pytest.approx(440, abs=3)
    assert dominant_hz(audio(2.5, 4.3), 48000) == pytest.approx(440 * 0.7, abs=3)
    assert dominant_hz(audio(5.2, 6.6), 48000) == pytest.approx(440, abs=3)
