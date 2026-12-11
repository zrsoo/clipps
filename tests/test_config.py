from pathlib import Path

import pytest

from clipbot.config import DetectCfg, load_settings
from clipbot.media import Encoder


def test_defaults_match_spec():
    s = load_settings(Path("clipbot.example.yaml"))
    assert s.channels == ["@IShowSpeed", "@adinross"]
    assert s.detect.weights == {"n_authors": 0.10, "react": 0.40, "loud": 0.45, "sc_usd": 0.05}  # M2-tuned
    assert s.detect.weights == DetectCfg().weights and s.detect.trigger_hi == DetectCfg().trigger_hi
    assert s.judge.backend == "claude_code"
    assert (s.judge.min_score, s.judge.min_len_s, s.judge.max_len_s) == (7, 10, 20)
    assert s.buffer.retain_s == 600 and s.watch.poll_s == 45
    assert s.n_workers >= 1


def test_precedence_env_over_yaml_and_overrides_over_env(tmp_path, monkeypatch):
    y = tmp_path / "c.yaml"
    y.write_text("detect: {trigger_hi: 2.5, cooldown_s: 30}\njudge: {min_score: 6}\n", encoding="utf-8")
    monkeypatch.setenv("CLIPBOT_DETECT__TRIGGER_HI", "3.5")
    s = load_settings(y)
    assert s.detect.trigger_hi == 3.5  # env > yaml
    assert s.detect.cooldown_s == 30  # yaml kept for other keys in the same section
    assert s.judge.min_score == 6
    s2 = load_settings(y, overrides={"detect": {"trigger_hi": 4.0}})
    assert s2.detect.trigger_hi == 4.0 and s2.detect.cooldown_s == 30


def test_max_len_bound(tmp_path):
    y = tmp_path / "c.yaml"
    y.write_text("judge: {max_len_s: 150}\n", encoding="utf-8")
    with pytest.raises(Exception):
        load_settings(y)


def test_config_hash_stable():
    a = load_settings(Path("clipbot.example.yaml")).config_hash()
    b = load_settings(Path("clipbot.example.yaml")).config_hash()
    assert a == b and len(a) == 16


@pytest.mark.parametrize("name", ["libx264", "h264_nvenc", "h264_qsv", "h264_amf", "h264_videotoolbox"])
def test_encoder_args(name):
    args = Encoder(name).args()
    assert args[:2] == ["-c:v", name]
    if name == "libx264":
        assert "-crf" in args and "20" in args
    else:
        assert "-b:v" in args and "12M" in args
