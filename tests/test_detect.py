import math

import numpy as np
import pytest

from clipbot.config import DetectCfg, LagCfg
from clipbot.detect.lag import LagCalibrator, best_lag, rolling_max, rolling_sum
from clipbot.detect.scorer import Scorer, robust_z
from clipbot.features.audio import AudioFeatures
from clipbot.features.chat import ChatFeatures, Lexicon
from clipbot.ingest.chat import ChatEvent

T0 = 1_700_000_000
# the spec's initial (pre-tuning) detector: strict threshold, 60s cooldown; FSM mechanics tests pin it
SPEC_CFG = DetectCfg(weights={"n_authors": 0.40, "react": 0.35, "loud": 0.20, "sc_usd": 0.05}, trigger_hi=3.0,
                     trigger_lo=1.0, onset_level=1.5, cooldown_s=60.0)


def build(n_s: int, spikes: dict[int, float], base_authors: float = 8.0, seed: int = 0, regime: tuple | None = None,
          lag: int = 0):
    """Synthetic stream: Poisson chat authors + noisy loudness; spikes at given seconds (content time).
    Chat reacts `lag` seconds after the content."""
    rng = np.random.default_rng(seed)
    chat = ChatFeatures(Lexicon({"LMAO": 2.0}, {"💀": 2.0}, {}, []))
    audio = AudioFeatures()
    loud = -30 + rng.normal(0, 1.0, n_s)
    rate = np.full(n_s, base_authors)
    for t, amp in spikes.items():
        for k in range(6):
            if t + k < n_s:
                loud[t + k] += amp * 4 * (1 - k / 6)
                rate[t + k] *= 1 + amp * (1 - k / 6)
    if regime:
        t_shift, mult, db = regime
        rate[t_shift:] *= mult
        loud[t_shift:] += db
    aid = 0
    for t in range(n_s):
        n = rng.poisson(rate[t])
        for _ in range(n):
            aid += 1
            txt = "LMAO 💀" if rate[t] > base_authors * 1.5 else "hi"
            chat.add(ChatEvent(T0 + t + lag + rng.random(), f"a{aid % 5000}", txt))
        for h in range(2):
            audio.add_rms05(int((T0 + t) * 2) + h, float(loud[t]))
    return chat, audio


def run_scorer(chat, audio, n_s, cfg=None, lag=0.0):
    cfg = cfg or DetectCfg()
    sc = Scorer(cfg, "vid", T0)
    out = []
    for t in range(1, n_s + 1):
        out += sc.update(T0 + t, chat, audio, lag, chat_ok=True)
    return sc, out


def test_robust_z_basic():
    base = np.array([1.0, 2, 3, 4, 5] * 10)
    assert abs(robust_z(3.0, base, 0.0)) < 1e-9
    assert robust_z(10.0, base, 1.0) > 2


def test_single_spike_fires_once():
    n = 1200
    chat, audio = build(n, {700: 3.0})
    sc, cands = run_scorer(chat, audio, n)
    assert len(cands) == 1
    c = cands[0]
    assert 695 <= c.peak_utc - T0 <= 712
    assert c.onset_utc <= c.peak_utc
    assert c.window_end_utc - c.window_start_utc <= 60
    assert c.window_end_utc == c.peak_utc + 10


def test_warmup_respected():
    n = 900
    chat, audio = build(n, {100: 4.0, 600: 3.0})  # 100s < warmup 180s
    _, cands = run_scorer(chat, audio, n)
    assert [round(c.peak_utc - T0) // 100 for c in cands] == [6]


def test_cooldown_respected():
    n = 1200
    chat, audio = build(n, {600: 3.0, 640: 3.0, 760: 3.0})
    _, cands = run_scorer(chat, audio, n, DetectCfg(cooldown_s=60.0))
    peaks = [c.peak_utc - T0 for c in cands]
    assert len(peaks) == 2, peaks  # 640 suppressed by 60s cooldown after ~600
    assert peaks[1] >= 755


def test_regime_shift_no_trigger_storm():
    """Chat triples and audio gets louder permanently at t=600. The trailing-300s median adopts the
    new level once it fills half the baseline window (~150s); until then cooldown limits triggers to
    one per 60s. After that: silence for the remaining 15 minutes."""
    n = 1800
    chat, audio = build(n, {}, regime=(600, 3.0, 6.0))
    _, cands = run_scorer(chat, audio, n, SPEC_CFG)
    peaks = [c.peak_utc - T0 for c in cands]
    assert 1 <= len(peaks) <= 3, peaks
    assert all(600 <= p < 600 + 150 + 20 for p in peaks), peaks


def test_regime_shift_tuned_default_stays_under_cap():
    """The tuned default (hi=1.0) is deliberately sensitive; under a permanent regime shift it must
    still stay within max_candidates_per_hour and fire nothing before the shift."""
    n = 1800
    chat, audio = build(n, {}, regime=(600, 3.0, 6.0))
    cfg = DetectCfg()
    _, cands = run_scorer(chat, audio, n, cfg)
    peaks = [c.peak_utc - T0 for c in cands]
    assert peaks and min(peaks) >= 600, peaks
    assert len(peaks) <= cfg.max_candidates_per_hour * n / 3600, peaks


def test_rolling_helpers():
    x = np.arange(10, dtype=float)
    assert rolling_sum(x, 3)[2] == 3 and rolling_sum(x, 3)[9] == 24
    assert rolling_max(x, 3)[5] == 5
    assert math.isnan(rolling_sum(x, 3)[0])


@pytest.mark.parametrize("true_lag", [3, 7, 12])
def test_best_lag_recovers_injected_lag(true_lag):
    rng = np.random.default_rng(true_lag)
    n = 600
    loud = rng.normal(0, 1, n)
    for t in rng.choice(np.arange(20, n - 40), 12, replace=False):
        loud[t:t + 4] += 6
    chat = np.full(n, np.nan)
    chat[true_lag:] = loud[: n - true_lag] * 3 + rng.normal(0, 1.5, n - true_lag)
    L, r, _ = best_lag(rolling_sum(chat, 5), rolling_max(loud, 3), 15)
    assert abs(L - true_lag) <= 1 and r > 0.3


def test_lag_calibrator_converges():
    n = 1300
    chat, audio = build(n, {t: 2.5 for t in range(220, 1250, 70)}, lag=8)
    cal = LagCalibrator(LagCfg(), reaction_prior_s=4, replay=True)
    assert cal.lag_s == 3.0
    for t in range(0, n, 10):
        cal.maybe_refine(T0 + t, chat, audio)
    adopted = [h for h in cal.history if h["adopted"]]
    later = [h for h in adopted if h["t"] - T0 >= 240]  # first refine sees only 120s of data
    assert later and all(abs(h["best_lag"] - 8) <= 1 for h in later), later
    assert abs(cal.lag_s - 8) <= 1.0  # EMA converged within ±1s
