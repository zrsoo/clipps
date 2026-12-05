"""Scorer (SPEC §5.4): robust z-scores → composite S → TriggerFSM → Candidate.

TriggerFSM is a pure function of the S series so the eval tuner replays exactly the same
trigger logic offline over saved z-series."""
from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass, field

import numpy as np

from ..config import DetectCfg
from ..features.audio import AudioFeatures
from ..features.chat import ChatFeatures
from ..features.series import Series

log = logging.getLogger(__name__)

FEATURES = ("n_authors", "react", "loud", "sc_usd")
EPS = {"n_authors": 1.0, "react": 1.0, "loud": 1.0, "sc_usd": 5.0}  # MAD floor per feature (units)


@dataclass
class Candidate:
    id: str
    video_id: str
    onset_utc: float
    peak_utc: float
    score_max: float
    window_start_utc: float
    window_end_utc: float
    ready_utc: float  # buffer must cover this before cutting
    features_snapshot: dict = field(default_factory=dict)
    audio_only: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def robust_z(x: float, base: np.ndarray, eps: float) -> float:
    b = base[~np.isnan(base)]
    if len(b) < 30 or math.isnan(x):
        return float("nan")
    med = float(np.median(b))
    mad = float(np.median(np.abs(b - med)))
    return (x - med) / (1.4826 * mad + eps)


@dataclass
class Trigger:
    onset: int
    peak: int
    peak_S: float
    threshold: float


class TriggerFSM:
    """Arm at S >= hi (+audio-only bump, +over-cap bump); peak = argmax S until S < lo or peak_max_s
    after arming; onset = last t before peak with S < onset_level; cooldown after peak; warmup."""

    def __init__(self, cfg: DetectCfg, session_start: float):
        self.cfg = cfg
        self.session_start = session_start
        self.armed_at: int | None = None
        self.peak_t = 0
        self.peak_S = -math.inf
        self.cooldown_until = -math.inf
        self.emitted: list[int] = []
        self.bump = 0.0
        self.bump_rate = 0.0
        self.hist: dict[int, float] = {}  # recent S for onset search

    def threshold(self, audio_only: bool) -> float:
        return self.cfg.trigger_hi + (self.cfg.audio_only_threshold_bump if audio_only else 0.0) + self.bump

    def step(self, tau: int, S: float, audio_only: bool = False) -> Trigger | None:
        cfg = self.cfg
        if self.bump > 0:
            self.bump = max(0.0, self.bump - self.bump_rate)
        if math.isnan(S):
            return None
        self.hist[tau] = S
        if len(self.hist) > 400:
            for k in [k for k in self.hist if k < tau - 300]:
                del self.hist[k]
        if self.armed_at is None:
            if tau - self.session_start >= cfg.warmup_s and tau >= self.cooldown_until \
                    and S >= self.threshold(audio_only):
                self.armed_at, self.peak_t, self.peak_S = tau, tau, S
            return None
        if S > self.peak_S:
            self.peak_t, self.peak_S = tau, S
        if S < cfg.trigger_lo or tau - self.armed_at >= cfg.peak_max_s:
            self.armed_at = None
            return self._emit(audio_only)
        return None

    def _emit(self, audio_only: bool) -> Trigger:
        cfg = self.cfg
        peak = self.peak_t
        onset = peak
        for t in range(peak - 1, peak - 120, -1):
            v = self.hist.get(t)
            if v is not None and v < cfg.onset_level:
                onset = t
                break
        thr = self.threshold(audio_only)
        self.cooldown_until = peak + cfg.cooldown_s
        self.emitted.append(peak)
        recent = [p for p in self.emitted if p > peak - 3600]
        if len(recent) > cfg.max_candidates_per_hour:
            self.bump = cfg.over_cap_step * (len(recent) - cfg.max_candidates_per_hour)
            self.bump_rate = self.bump / cfg.over_cap_decay_s
        return Trigger(onset, peak, self.peak_S, thr)


def window_for(cfg: DetectCfg, onset: float, peak: float) -> tuple[float, float]:
    w0, w1 = onset - cfg.pre_s, peak + cfg.post_s
    if w1 - w0 > cfg.max_window_s:
        w0 = w1 - cfg.max_window_s
    return w0, w1


class Scorer:
    def __init__(self, cfg: DetectCfg, video_id: str, session_start_utc: float):
        self.cfg = cfg
        self.video_id = video_id
        self.session_start = session_start_utc
        self.smooth = {f: Series(1.0) for f in FEATURES}  # smoothed raw values on content axis
        self.z = {f: Series(1.0) for f in FEATURES}
        self.S = Series(1.0)
        self.last_tau: int | None = None
        self.fsm = TriggerFSM(cfg, session_start_utc)
        self.audio_only = False

    def _smoothed(self, f: str, tau: int, chat: ChatFeatures, audio: AudioFeatures, lag: float) -> float:
        if f == "loud":
            w = self.cfg.audio_smooth_s
            v = audio.loud.range(tau - w + 1, tau + 1)
            v = v[~np.isnan(v)]
            return float(v.max()) if len(v) else float("nan")
        w = self.cfg.chat_smooth_s
        v = chat.shifted(f, tau - w + 1, tau + 1, lag)
        return float(np.nansum(v))

    def update(self, now: float, chat: ChatFeatures, audio: AudioFeatures, lag: float, chat_ok: bool
               ) -> list[Candidate]:
        """Score every content second whose features are complete: chat needs chat-UTC tau+lag+1 <= now."""
        self.audio_only = not chat_ok
        tau_max = math.floor(now - (0 if self.audio_only else lag)) - 1
        tau_max = min(tau_max, math.floor(audio.head_utc or 0) - 1)
        if self.last_tau is None:
            self.last_tau = math.floor(self.session_start) - 1
        out = []
        for tau in range(self.last_tau + 1, tau_max + 1):
            c = self._score_second(tau, chat, audio, lag)
            if c:
                out.append(c)
            self.last_tau = tau
        return out

    def compose(self, zs: dict[str, float]) -> float:
        if self.audio_only:
            return zs["loud"]
        parts = [self.cfg.weights.get(f, 0.0) * zs[f] for f in FEATURES]
        return float("nan") if any(math.isnan(p) for p in parts) else float(sum(parts))

    def _score_second(self, tau: int, chat: ChatFeatures, audio: AudioFeatures, lag: float) -> Candidate | None:
        cfg = self.cfg
        zs = {}
        for f in FEATURES:
            x = self._smoothed(f, tau, chat, audio, lag)
            self.smooth[f].set_bin(tau, x)
            base = self.smooth[f].range(tau - int(cfg.z_window_s), tau - int(cfg.z_exclude_s))
            z = robust_z(x, base, EPS[f])
            self.z[f].set_bin(tau, z)
            zs[f] = z
        S = self.compose(zs)
        self.S.set_bin(tau, S)
        trig = self.fsm.step(tau, S, self.audio_only)
        if trig is None:
            return None
        w0, w1 = window_for(cfg, trig.onset, trig.peak)
        p = trig.peak
        snap = {
            "S": round(trig.peak_S, 3),
            "z": {f: _r(self.z[f].get_bin(p)) for f in FEATURES},
            "x": {f: _r(self.smooth[f].get_bin(p)) for f in FEATURES},
            "threshold": round(trig.threshold, 3),
            "audio_only": self.audio_only,
        }
        return Candidate(f"{self.video_id}_{int(p)}", self.video_id, float(trig.onset), float(p),
                         round(trig.peak_S, 3), float(w0), float(w1), float(w1 + cfg.ready_margin_s), snap,
                         self.audio_only)


def _r(v: float) -> float | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(v, 3)
