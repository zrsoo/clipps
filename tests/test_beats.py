from pathlib import Path

import numpy as np
import pytest
import yaml

from clipbot import media
from clipbot.clip import beats
from clipbot.clip.beats import Img, Library, Sfx, analyze_samples, place_beats
from clipbot.clip.judge import ClipDecision, decision_schema
from clipbot.config import BeatsCfg

SR = 22050
CFG = BeatsCfg()


def tone(dur, amp, f=440.0):
    t = np.arange(int(dur * SR)) / SR
    return (amp * np.sin(2 * np.pi * f * t)).astype(np.float32)


def silence(dur):
    return np.zeros(int(dur * SR), dtype=np.float32)


def test_analyze_skips_dead_air_and_finds_hit_after_buildup():
    x = np.concatenate([silence(0.3), tone(0.5, 0.05), tone(0.3, 0.8), silence(0.4)])
    m = analyze_samples(x, SR)
    assert 0.27 <= m["in"] <= 0.30
    assert 0.78 <= m["hit"] <= 0.81  # the loud part, not the quiet build-up
    assert 1.10 <= m["out"] <= 1.14
    assert -10 < m["rms_db"] < -8  # energy mean over build-up + hit


def test_analyze_instant_sound_hits_at_start():
    m = analyze_samples(np.concatenate([silence(0.1), tone(0.4, 0.5)]), SR)
    assert abs(m["hit"] - m["in"]) <= 0.02


def test_analyze_silent_file():
    m = analyze_samples(silence(1.0), SR)
    assert m["in"] == 0.0 and m["out"] == 1.0


def sfx(rel, in_s=0.0, hit=0.0, out=1.0):
    return Sfx(Path(rel), rel, rel.split("/")[0], in_s, out, hit, -12.0)


def lib(**tags):
    lb = Library(Path("."))
    for tag, items in tags.items():
        lb.sfx[tag] = items
    return lb


def test_place_aligns_hit_on_beat_and_cuts_at_next_sound():
    lb = lib(shock=[sfx("shock/sfx/a.mp3", in_s=0.2, hit=1.0, out=3.0)], fail=[sfx("fail/sfx/b.mp3", 0.1, 0.1, 0.5)])
    p = place_beats([(5.0, "shock"), (6.5, "fail")], 15.0, lb, CFG, "seed")
    assert p[0].sfx_start == pytest.approx(4.2)  # hit (0.8 s into the trimmed sound) lands on 5.0
    assert p[0].sfx_from == pytest.approx(0.2)
    assert p[1].sfx_start == pytest.approx(6.5)
    assert p[0].sfx_len == pytest.approx(2.3)  # cut where the next sound starts, with a fade
    assert p[0].sfx_fade == pytest.approx(CFG.cut_fade_s)
    assert p[1].sfx_len == pytest.approx(0.4)


def test_place_skips_into_buildup_near_clip_start():
    lb = lib(shock=[sfx("shock/sfx/a.mp3", in_s=0.0, hit=1.5, out=2.0)])
    p = place_beats([(0.5, "shock")], 10.0, lb, CFG, "s")[0]
    assert p.sfx_start == 0.0 and p.sfx_from == pytest.approx(1.0)


def test_place_filters_edges_gap_and_cap():
    lb = lib(generic=[sfx(f"generic/sfx/{i}.mp3") for i in range(6)])
    marks = [(0.1, "hype"), (2.0, "hype"), (2.5, "hype"), (4.0, "hype"), (6, "hype"), (8, "hype"), (10, "hype"),
             (12, "hype"), (19.9, "hype")]
    p = place_beats(marks, 20.0, lb, CFG, "s")
    ts = [x.t for x in p]
    assert ts == [2.0, 4.0, 6, 8, 10]  # 0.1/19.9 in the edge margin, 2.5 too close, capped at 5
    assert all(x.sfx.tag == "generic" for x in p)  # empty tag falls back to generic
    assert len({x.sfx.rel for x in p}) == 5  # no repeats while fresh sounds remain


def test_place_is_deterministic_per_seed():
    lb = lib(fail=[sfx(f"fail/sfx/{i}.mp3") for i in range(10)])
    marks = [(2.0, "fail"), (5.0, "fail")]
    a = [x.sfx.rel for x in place_beats(marks, 10, lb, CFG, "cand-1")]
    assert a == [x.sfx.rel for x in place_beats(marks, 10, lb, CFG, "cand-1")]


def test_place_caps_long_sound_and_clip_end():
    lb = lib(fail=[sfx("fail/sfx/violin.mp3", 0.0, 0.0, 9.0)])
    assert place_beats([(3.0, "fail")], 20, lb, CFG, "s")[0].sfx_len == pytest.approx(CFG.max_sfx_s)
    assert place_beats([(8.0, "fail")], 9.5, lb, CFG, "s")[0].sfx_len == pytest.approx(1.5)


def test_images_placed_for_beat():
    lb = lib(hype=[sfx("hype/sfx/a.mp3")])
    lb.img["hype"] = [Img(Path("x.png"), "hype/img/x.png", "hype")]
    p = place_beats([(4.0, "hype")], 10, lb, CFG, "s")[0]
    assert p.img.rel == "hype/img/x.png"
    assert p.img_start == pytest.approx(3.97) and p.img_end == pytest.approx(4.0 + CFG.img_dur_s)


def test_schema_has_closed_beats_and_old_decisions_load():
    sch = decision_schema()
    assert "beats" in sch["required"]
    assert all(d["additionalProperties"] is False for d in sch["$defs"].values())
    d = ClipDecision(clip_worthy=True, score=8, category="funny", start_s=1, end_s=12, peak_s=5, title="t",
                     hook_text="h", layout="center_crop", duplicate_of_recent=False, reason="r")
    assert d.beats == []
    assert ClipDecision.model_validate({**d.model_dump(), "beats": [{"t_s": 3, "tag": "fail"}]}).beats[0].tag == "fail"


# ----------------------------------------------------------------------------- with ffmpeg

needs_ffmpeg = pytest.mark.skipif(media.find_tool("ffmpeg") is None, reason="ffmpeg not installed")


def write_wav(path: Path, x: np.ndarray):
    media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "1",
               "-i", "-", path], input=x.astype(np.float32).tobytes())


@needs_ffmpeg
def test_analyze_library_keeps_overrides_and_adds_new(tmp_path):
    (tmp_path / "fail" / "sfx").mkdir(parents=True)
    (tmp_path / "hype" / "img").mkdir(parents=True)
    write_wav(tmp_path / "fail/sfx/a.wav", np.concatenate([silence(0.2), tone(0.5, 0.5)]))
    write_wav(tmp_path / "fail/sfx/b.wav", tone(0.3, 0.5))
    (tmp_path / "hype/img/x.png").write_bytes(b"")
    (tmp_path / "manifest.yaml").write_text(yaml.safe_dump({"assets": [
        {"file": "fail/sfx/a.wav", "source": "https://x", "license": "CC0", "in": 0.05}]}), encoding="utf-8")
    r = beats.analyze_library(tmp_path)
    assert set(r["analyzed"]) == {"fail/sfx/a.wav", "fail/sfx/b.wav"}
    assert set(r["added"]) == {"fail/sfx/b.wav", "hype/img/x.png"}
    rows = {a["file"]: a for a in beats.read_manifest(tmp_path)}
    a = rows["fail/sfx/a.wav"]
    assert a["source"] == "https://x" and a["license"] == "CC0" and a["in"] == 0.05  # override kept
    assert a["hit"] >= 0.15 and a["out"] > 0.6
    assert "in" not in rows["hype/img/x.png"]
    assert beats.analyze_library(tmp_path)["analyzed"] == []  # nothing left to measure
    lb = beats.load_library(tmp_path)
    assert len(lb.sfx["fail"]) == 2 and len(lb.img["hype"]) == 1


@needs_ffmpeg
def test_filtergraph_mixes_sound_and_overlays_image(tmp_path):
    """The generated filtergraph runs in ffmpeg: the sound is audible at its beat, the image is on screen."""
    write_wav(tmp_path / "boom.wav", np.concatenate([silence(0.3), tone(0.4, 0.9, 880)]))
    png = tmp_path / "x.png"
    media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
               "color=c=red@1.0:s=200x200,format=rgba", "-frames:v", "1", png])
    s = beats.analyze_file(tmp_path / "boom.wav")
    lb = Library(tmp_path, sfx={"fail": [Sfx(tmp_path / "boom.wav", "fail/sfx/boom.wav", "fail", s["in"], s["out"],
                                               s["hit"], s["rms_db"])]},
                 img={"fail": [Img(png, "fail/img/x.png", "fail")]})
    placed = place_beats([(1.5, "fail")], 3.0, lb, CFG, "s")
    extra, si, ii = beats.ffmpeg_inputs(placed, 1)
    graph = ";".join(x for x in [
        "[0:v]scale=1080:1920,format=yuv420p[base]",
        beats.video_overlays(placed, ii, "base", "v", CFG, 1080),
        "[0:a]volume=0.01,aresample=48000[a0]",
        beats.audio_mix(placed, si, "a0", "a", CFG)] if x)
    out = tmp_path / "out.mp4"
    cmd = [media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-t", "3",
           "-i", "testsrc2=s=320x240:r=30[out0];sine=f=200:r=48000[out1]"]
    cmd += [*extra, "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset",
            "ultrafast", "-c:a", "aac", out]
    media.run(cmd, timeout=120)
    pr = media.probe(out)
    assert abs(float(pr["format"]["duration"]) - 3.0) < 0.15

    def rms_at(t0, t1):
        cp = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", str(t0), "-t", str(t1 - t0),
                        "-i", out, "-ac", "1", "-ar", "8000", "-f", "f32le", "-"])
        y = np.frombuffer(cp.stdout, dtype=np.float32)
        return float(np.sqrt((y ** 2).mean()))

    assert rms_at(1.55, 1.8) > 20 * rms_at(0.2, 0.8)  # the sound plays at the beat

    def red_at(t):
        cp = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", str(t), "-i", out,
                        "-frames:v", "1", "-vf", f"crop=40:40:520:{CFG.img_center_y - 20},scale=1:1",
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
        r, g, b = cp.stdout[:3]
        return r > 180 and g < 80 and b < 80

    assert red_at(1.7) and not red_at(0.5) and not red_at(2.5)
