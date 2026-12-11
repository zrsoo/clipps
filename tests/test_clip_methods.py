"""Clip methods (docs/clip-methods.md): per-channel settings, rounds post-validation, segment rendering
helpers, the round finder's edge logic, and the post queue's only_channels filter."""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from clipbot.clip.methods import METHODS, RoundDecision, Seg, clip_len, post_validate_rounds, segments_of
from clipbot.clip.render import join_segments, out_time
from clipbot.config import JudgeCfg, Settings, method_for, settings_for


def _settings(**kw) -> Settings:
    return Settings.model_validate({"channels": ["twitch:7camilacampa7", "@IShowSpeed"], **kw})


CAM = {"twitch:7camilacampa7": {"method": "rounds", "when_title": r"(?i)pies?|shop|waiting line",
                                "overrides": {"beats": {"enabled": False}, "effects": {"speed_enabled": False}}}}


def test_method_for_title():
    s = _settings(channel_settings=CAM)
    assert method_for(s, "7camilacampa7", "COME GET YOUR PIES!! // JOIN THE WAITING LINE") == "rounds"
    assert method_for(s, "twitch:7CamilaCampa7", "VALORANT COMPETITIVE") == "moment"
    assert method_for(s, "@IShowSpeed", "COME GET YOUR PIES") == "moment"


def test_settings_for_layers():
    s = _settings(channel_settings=CAM, methods={"rounds": {"judge": {"max_len_s": 110}}})
    r = settings_for(s, "7camilacampa7", "pie shop")
    assert r.method == "rounds"
    assert r.buffer.retain_s == 1200 and r.judge.min_len_s == 45  # method defaults
    assert r.judge.max_len_s == 110  # methods.rounds beats the defaults
    assert not r.beats.enabled and not r.effects.speed_enabled  # channel overrides
    assert s.buffer.retain_s == 600 and s.beats.enabled  # base untouched
    m = settings_for(s, "7camilacampa7", "VALORANT")  # moment, but the channel's overrides still apply
    assert m.method == "moment" and not m.beats.enabled and m.judge.max_len_s == 20
    assert settings_for(s, "@IShowSpeed", "x") is s  # nothing to change: the same object
    assert settings_for(s, "@IShowSpeed", "x", "rounds").method == "rounds"  # forced (replay --method)
    with pytest.raises(ValueError):
        settings_for(s, "@IShowSpeed", "x", "nope")


def _dec(segs, cold=(), **kw) -> RoundDecision:
    base = dict(clip_worthy=True, score=8, category="funny", round_start_s=10, round_end_s=400, peak_s=120,
                segments=[Seg(start_s=a, end_s=b) for a, b in segs], cold_open=[Seg(start_s=a, end_s=b) for a, b in cold],
                title="t", hashtags=[], hook_text="h", layout="fill_blur", duplicate_of_recent=False, reason="r")
    base.update(kw)
    return RoundDecision(**base)


CFG = JudgeCfg(min_len_s=45, max_len_s=120)


def test_rounds_validate_orders_merges_and_cold_open():
    words = [{"start": 30.2, "end": 30.9}, {"start": 59.5, "end": 60.4}]
    dec = _dec([(100, 130), (30.5, 60.0), (60.2, 70)], cold=[(119, 122)])
    fin = post_validate_rounds(dec, 600, words, CFG)
    assert fin.accept
    # cold open first; then chronological; 30.5 snapped back to the word start 30.2; 60.0 inside a word → its
    # end 60.4, and the tiny gap to 60.2 merges the next segment in
    assert fin.segments == [(119.0, 122.0), (30.2, 70.0), (100.0, 130.0)]
    assert fin.start_s == 30.2 and fin.end_s == 130.0
    assert abs(clip_len(fin) - (3 + 39.8 + 30)) < 1e-6


def test_rounds_validate_length_limits():
    long = post_validate_rounds(_dec([(0, 40), (50, 55), (60, 100), (110, 160)]), 600, [], CFG)
    assert clip_len(long) <= 120 + 1e-6 and (50.0, 55.0) not in long.segments  # shortest middle one dropped
    short = post_validate_rounds(_dec([(10, 20), (30, 40)]), 600, [], CFG)
    assert abs(clip_len(short) - 45) < 1e-6 and short.segments[-1] == (30.0, 65.0)
    empty = post_validate_rounds(_dec([(5, 5)]), 600, [], CFG)
    assert empty.segments and "whole round" in empty.adjustments[0]
    gamb = post_validate_rounds(_dec([(10, 80)], gambling=True), 600, [], CFG)
    assert not gamb.accept and gamb.reason == "gambling"


def test_segments_helpers():
    fin = SimpleNamespace(segments=None, start_s=3.0, end_s=18.0)
    assert segments_of(fin) == [(3.0, 18.0)]
    segs = [(119.0, 122.0), (30.0, 70.0), (100.0, 130.0)]
    assert out_time(segs, 120.0) == 1.0  # first played in the cold open
    assert out_time(segs, 40.0) == 13.0
    assert out_time(segs, 80.0) == 3.0 + 40.0  # cut: the nearest edge (end of the 30-70 segment)
    g = join_segments([3.0, 10.0], True)
    assert "concat=n=2:v=1:a=1[vc][ac]" in g and "[1:v]trim=duration=10.000" in g and "split" not in g
    assert "concat=n=2:v=1:a=0[vc]" in join_segments([3.0, 10.0], False)
    from pathlib import Path
    from clipbot.clip.render import segment_inputs
    assert segment_inputs(Path("r.mp4"), 5.0, [(119.0, 122.0), (30.0, 70.0)]) == [
        "-ss", "124.000", "-t", "3.000", "-i", "r.mp4", "-ss", "35.000", "-t", "40.000", "-i", "r.mp4"]


def _finder(start=1000.0):
    from clipbot.detect.rounds import RoundFinder

    s = _settings()
    f = RoundFinder.__new__(RoundFinder)
    f.sess = SimpleNamespace(s=s, session_start_utc=start, video_id="twitch-1", channel="7camilacampa7",
                             ring=SimpleNamespace(tail_utc=start))
    f.cfg = s.rounds
    f.end_re, f.start_re = re.compile(s.rounds.end_re, re.I), re.compile(s.rounds.start_re, re.I)
    f.lag = SimpleNamespace(lag_s=3.0)
    f.asr_done, f.last_edge, f.edges, f.candidates, f._found = start, None, [], [], []
    return f


def test_round_edges():
    f = _finder()
    assert f.end_re.match("Next.") and f.end_re.match(" next please! ") and not f.end_re.match("next time bro")
    assert f.start_re.search("Hi, welcome to the pie shop") and not f.start_re.search("You're welcome.")
    f._edge(1300.0, "next")  # first edge, a "next": the round before it is emitted
    f._edge(1310.0, "greeting")  # the greeting right after: same edge, moved forward
    f._edge(1800.0, "next")
    f._edge(2300.0, "greeting")  # a round that ended without "next"
    cs = f._found
    assert [(c.onset_utc, c.peak_utc) for c in cs] == [(1000.0, 1300.0), (1310.0, 1800.0), (1800.0, 2300.0)]
    c = cs[1]
    assert c.window_start_utc == 1290.0 and c.window_end_utc == 1810.0
    assert c.features_snapshot["edge_kind"] == "next" and c.ready_utc > c.window_end_utc
    assert METHODS["rounds"].finder == "rounds"


def test_only_channels(tmp_path):
    from clipbot import post_queue as pq

    q = {"settings": {**pq.DEFAULT_SETTINGS}}
    cam = {"source": "clips/2026-12-11/7camilacampa7/twitch-1/x.mp4"}
    spd = {"source": "clips/2026-12-10/IShowSpeed/abc/y.mp4"}
    assert pq.channel_allowed(q, cam) and pq.channel_allowed(q, spd)
    q["settings"]["only_channels"] = ["twitch:7camilacampa7"]
    assert pq.channel_allowed(q, cam) and not pq.channel_allowed(q, spd)


def test_find_edges_words():
    from clipbot.detect.rounds import find_edges

    s = _settings()
    E, S = re.compile(s.rounds.end_re, re.I), re.compile(s.rounds.start_re, re.I)

    def seg(*ws):
        return {"start": ws[0][0], "end": ws[-1][1], "text": "".join(w for _, _, w in ws),
                "words": [{"start": a, "end": b, "word": w} for a, b, w in ws]}

    # run-on segment, no gap before "next", a pause after; then a greeting
    run_on = [seg((0, .4, " take"), (.4, .6, " his"), (.6, .9, " pie"), (.9, 1.4, " next")),
              seg((3.0, 3.3, " hello"), (3.8, 4.0, " hi"), (4.0, 4.4, " welcome"), (4.5, 4.7, " hi"))]
    assert [(round(t, 2), k) for t, k in find_edges(run_on, E, S)] == [(1.4, "next"), (1.8, "greeting")]
    assert find_edges([seg((0, .3, " green"), (.3, .5, " is"), (.5, .8, " next."), (.8, 1, " then"))], E, S) == []
    assert find_edges([seg((0, .3, " Next."), (1, 1.3, " You're"), (1.3, 1.6, " welcome."))], E, S) == [(0.3, "next")]
    assert find_edges([seg((0, .3, " the"), (.3, .6, " next"), (.6, .9, " one"))], E, S) == []
    stretched = [seg((7.96, 8.36, " anniversary"), (8.36, 10.16, " next"), (10.16, 11.36, " hello"))]
    assert find_edges(stretched, E, S) == [(10.16, "next")]
    assert find_edges([seg((0, .3, " okay"), (.3, .6, " next"), (.6, .9, " hi"))], E, S) == [(0.6, "next")]


def test_soften_titles():
    from clipbot.clip.judge import soften

    assert soften("bro ordered a cocaine crust then sued Camila over his penis pie") == \
        "bro ordered a sneeze powder crust then sued Camila over his dih pie"
    assert soften("HE WANTED A COCAINE PIE") == "HE WANTED A SNEEZE POWDER PIE"
    assert soften("a sexually confused customer wants sex") == "a seggsually confused customer wants seggs"
    for keep in ("Coke Zero or Pepsi", "Dickens fans", "Sussex", "mother", "she said it's weedless"):
        assert soften(keep) == keep


def test_fit_title():
    from clipbot.clip.judge import fit_title

    assert fit_title("short one 💀") == "short one 💀"
    t = fit_title("bro gave Camila ONE STAR for not speaking Arabic then told her to chill out 💀")
    assert t == "bro gave Camila ONE STAR for not speaking Arabic 💀"
    t = fit_title("Camila poisoned her rival's son with the SAME pizza that killed his dad and more 💀")
    assert len(t) <= 70 and t.endswith("pizza 💀") and "…" not in t


def test_round_transcript_reuse():
    f = _finder(start=1000.0)
    w = lambda a, b, x: {"start": a, "end": b, "word": x}  # noqa: E731
    f.first_t0 = 1000.0
    f.skipped = []
    f.transcript = [{"start": 1010.0, "end": 1012.0, "text": "hi welcome", "words": [w(1010, 1011, " hi"), w(1011, 1012, " welcome")]},
                    {"start": 1100.0, "end": 1101.0, "text": "next", "words": [w(1100, 1101, " next")]}]
    f.asr_done = 1105.0
    asr, done = f.transcript_for(1005.0, 1110.0)
    assert done == 1105.0 and [g["start"] for g in asr["segments"]] == [5.0, 95.0]
    assert asr["segments"][0]["words"][0]["start"] == 5.0
    assert f.transcript_for(990.0, 1110.0) is None  # starts before the transcript
    f.skipped = [(1050.0, 1060.0)]
    assert f.transcript_for(1005.0, 1110.0) is None  # a hole inside the window


def test_decode_pcm_keeps_audio_gaps(tmp_path):
    """A gap in the audio timestamps stays a gap (silence) in the decoded PCM, so word times don't run early."""
    import subprocess

    from clipbot import media
    from clipbot.features.audio import SR, decode_pcm

    ff = media.ffmpeg()
    a, b = tmp_path / "a.ts", tmp_path / "b.ts"
    for p, off in ((a, 0), (b, 3)):  # 2 s of tone at 0 s and at 3 s: a 1 s gap
        subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=2", "-c:a", "aac",
                        "-output_ts_offset", str(off), "-f", "mpegts", str(p)], check=True)
    out = tmp_path / "gap.ts"
    out.write_bytes(a.read_bytes() + b.read_bytes())
    pcm = decode_pcm(out)
    assert abs(len(pcm) / SR - 5.0) < 0.15  # 5 s timeline, not 4 s of samples


def test_stack_layout():
    """stack: cam on top, game below, both full width at their own aspect; captions on the seam; channel-forced."""
    from clipbot.clip.render import stack_geometry, video_filter
    from clipbot.config import settings_for

    s = _settings()
    cam_h, main_h, top = stack_geometry(1920, 1080, s.render)
    assert cam_h == round(1080 * (0.31 * 1080) / (0.23 * 1920) / 2) * 2 and top == 200
    assert top + cam_h + main_h <= 1920
    g, cap_y = video_filter("stack", {"w": 1920, "h": 1080, "fps": 30.0}, s, "vc")
    assert cap_y == top + cam_h and "[vc]split=3" in g and f"scale=1080:{cam_h}" in g and g.endswith("[base]")
    from clipbot.config import ChannelSettingsCfg
    cs = ChannelSettingsCfg(overrides={"render": {"layout": "stack"}})
    s2 = s.model_copy(update={"channel_settings": {"twitch:x": cs}})
    assert settings_for(s2, "twitch:x", "").render.layout == "stack"
