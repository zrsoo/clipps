"""Scorer (SPEC §5.4): robust z-scores → composite S → trigger FSM → Candidate."""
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


class Scorer:
    def __init__(self, cfg: DetectCfg, video_id: str, session_start_utc: float):
        self.cfg = cfg
        self.video_id = video_id
        self.session_start = session_start_utc
        self.smooth = {f: Series(1.0) for f in FEATURES}  # smoothed raw values on content axis
        self.z = {f: Series(1.0) for f in FEATURES}
        self.S = Series(1.0)
        self.last_tau: int | None = None
        # FSM
        self.armed_at: int | None = None
        self.peak_t: int | None = None
        self.peak_S = -math.inf
        self.cooldown_until = -math.inf
        self.emitted: list[float] = []  # peak times
        self.bump = 0.0
        self.bump_rate = 0.0
        self.n = 0
        self.audio_only = False

    # ------------------------------------------------------------ features at content second tau
    def _smoothed(self, f: str, tau: int, chat: ChatFeatures, audio: AudioFeatures, lag: float) -> float:
        if f == "loud":
            w = self.cfg.audio_smooth_s
            v = audio.loud.range(tau - w + 1, tau + 1)
            v = v[~np.isnan(v)]
            return float(v.max()) if len(v) else float("nan")
        w = self.cfg.chat_smooth_s
        v = chat.shifted(f, tau - w + 1, tau + 1, lag)
        return float(np.nansum(v))

    def threshold(self, tau: float) -> float:
        hi = self.cfg.trigger_hi + (self.cfg.audio_only_threshold_bump if self.audio_only else 0.0)
        return hi + self.current_bump(tau)

    def current_bump(self, tau: float) -> float:
        return max(0.0, self.bump)

    def update(self, now: float, chat: ChatFeatures, audio: AudioFeatures, lag: float, chat_ok: bool
               ) -> list[Candidate]:
        """Score every content second whose features are complete: chat needs chat-UTC tau+lag+1 <= now."""
        self.audio_only = not chat_ok
        tau_max = math.floor(now - (0 if self.audio_only else lag)) - 1
        audio_head = audio.head_utc or 0
        tau_max = min(tau_max, math.floor(audio_head) - 1)
        if self.last_tau is None:
            self.last_tau = math.floor(self.session_start) - 1
        out = []
        for tau in range(self.last_tau + 1, tau_max + 1):
            c = self._score_second(tau, chat, audio, lag)
            if c:
                out.append(c)
            self.last_tau = tau
        return out

    def _score_second(self, tau: int, chat: ChatFeatures, audio: AudioFeatures, lag: float) -> Candidate | None:
        cfg = self.cfg
        # decay the over-cap bump linearly back to 0 over over_cap_decay_s
        if self.bump > 0:
            self.bump = max(0.0, self.bump - self.bump_rate)
        zs = {}
        for f in FEATURES:
            x = self._smoothed(f, tau, chat, audio, lag)
            self.smooth[f].set_bin(tau, x)
            base = self.smooth[f].range(tau - int(cfg.z_window_s), tau - int(cfg.z_exclude_s))
            z = robust_z(x, base, EPS[f])
            self.z[f].set_bin(tau, z)
            zs[f] = z
        if self.audio_only:
            S = zs["loud"]
        else:
            parts = [cfg.weights.get(f, 0.0) * zs[f] for f in FEATURES if not math.isnan(zs[f])]
            S = float(sum(parts)) if len(parts) == len(FEATURES) else float("nan")
        self.S.set_bin(tau, S)
        if math.isnan(S):
            return None
        return self._fsm(tau, S, zs)

    def _fsm(self, tau: int, S: float, zs: dict) -> Candidate | None:
        cfg = self.cfg
        warm = tau - self.session_start >= cfg.warmup_s
        if self.armed_at is None:
            if warm and tau >= self.cooldown_until and S >= self.threshold(tau):
                self.armed_at, self.peak_t, self.peak_S = tau, tau, S
            return None
        if S > self.peak_S:
            self.peak_t, self.peak_S = tau, S
        if S < cfg.trigger_lo or tau - self.armed_at >= cfg.peak_max_s:
            c = self._emit()
            self.armed_at = None
            return c
        return None

    def _emit(self) -> Candidate:
        cfg = self.cfg
        peak = self.peak_t
        onset = peak
        for t in range(peak - 1, peak - 120, -1):
            v = self.S.get_bin(t)
            if not math.isnan(v) and v < cfg.onset_level:
                onset = t
                break
        self.cooldown_until = peak + cfg.cooldown_s
        self.emitted.append(peak)
        self.n += 1
        recent = [p for p in self.emitted if p > peak - 3600]
        if len(recent) > cfg.max_candidates_per_hour:
            extra = len(recent) - cfg.max_candidates_per_hour
            self.bump = cfg.over_cap_step * extra
            self.bump_rate = self.bump / cfg.over_cap_decay_s
        w0 = onset - cfg.pre_s
        w1 = peak + cfg.post_s
        if w1 - w0 > cfg.max_window_s:
            w0 = w1 - cfg.max_window_s
        snap = {
            "S": round(self.peak_S, 3),
            "z": {f: _r(self.z[f].get_bin(peak)) for f in FEATURES},
            "x": {f: _r(self.smooth[f].get_bin(peak)) for f in FEATURES},
            "threshold": round(self.threshold(peak), 3),
            "audio_only": self.audio_only,
        }
        cid = f"{self.video_id}_{int(peak)}"
        c = Candidate(cid, self.video_id, float(onset), float(peak), round(self.peak_S, 3), float(w0), float(w1),
                      float(w1 + cfg.ready_margin_s), snap, self.audio_only)
        return c


def _r(v: float) -> float | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(v, 3)
