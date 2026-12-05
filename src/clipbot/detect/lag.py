"""LagCalibrator (SPEC §5.3): chat receive UTC → content UTC offset.

lag = ingest_latency + reaction_prior initially; every refine_every_s, cross-correlate chat
n_authors (5s rolling sum, chat axis) with audio loud (3s rolling max, content axis) over the
trailing window for integer lags in [0, max_lag]; adopt argmax if corr >= min_corr via EMA.
Both series use the same 3s trailing window (sum for chat, max for audio)."""
from __future__ import annotations

import logging
import math

import numpy as np

from ..config import LagCfg
from ..features.audio import AudioFeatures
from ..features.chat import ChatFeatures

log = logging.getLogger(__name__)
SMOOTH_S = 3


def rolling_sum(x: np.ndarray, w: int) -> np.ndarray:
    x = np.nan_to_num(x, nan=0.0)
    c = np.cumsum(np.concatenate([[0.0], x]))
    out = c[w:] - c[:-w]
    return np.concatenate([np.full(w - 1, np.nan), out]) if len(x) >= w else np.full(len(x), np.nan)


def rolling_max(x: np.ndarray, w: int) -> np.ndarray:
    if len(x) < w:
        return np.full(len(x), np.nan)
    from numpy.lib.stride_tricks import sliding_window_view

    v = sliding_window_view(np.nan_to_num(x, nan=-np.inf), w).max(axis=1)
    v[np.isinf(v)] = np.nan
    return np.concatenate([np.full(w - 1, np.nan), v])


def best_lag(chat: np.ndarray, loud: np.ndarray, max_lag: int) -> tuple[int, float, np.ndarray]:
    """chat, loud aligned so index i is the same absolute second (chat on chat axis, loud on content
    axis). Content t ↔ chat t+L. Returns (lag, corr, corr_by_lag)."""
    n = len(loud)
    corrs = np.full(max_lag + 1, np.nan)
    for L in range(max_lag + 1):
        a = loud[: n - L] if L else loud
        b = chat[L:]
        m = ~(np.isnan(a) | np.isnan(b))
        if m.sum() < 60:
            continue
        a, b = a[m], b[m]
        if a.std() < 1e-9 or b.std() < 1e-9:
            continue
        corrs[L] = float(np.corrcoef(a, b)[0, 1])
    if np.all(np.isnan(corrs)):
        return 0, float("nan"), corrs
    L = int(np.nanargmax(corrs))
    return L, float(corrs[L]), corrs


class LagCalibrator:
    def __init__(self, cfg: LagCfg, reaction_prior_s: float, ingest_latency_s: float = 0.0, replay: bool = False):
        self.cfg = cfg
        self.replay = replay
        self.max_lag = int(cfg.replay_max_lag_s if replay else cfg.clamp_max_s)
        self.lo = 0.0 if replay else cfg.clamp_min_s
        self.hi = cfg.replay_max_lag_s if replay else cfg.clamp_max_s
        prior = cfg.replay_reaction_prior_s if replay else reaction_prior_s
        self.lag_s = self._clamp(ingest_latency_s + prior)
        self.last_refine: float | None = None
        self.history: list[dict] = []

    def _clamp(self, v: float) -> float:
        return min(self.hi, max(self.lo, v))

    def maybe_refine(self, now: float, chat: ChatFeatures, audio: AudioFeatures, ingest_latency_s: float = 0.0
                     ) -> None:
        if self.last_refine is not None and now - self.last_refine < self.cfg.refine_every_s:
            return
        if self.last_refine is None:
            self.last_refine = now
            return  # first refine after one interval of data
        self.last_refine = now
        w = int(self.cfg.window_s)
        t1 = math.floor(now)
        t0 = t1 - w
        # identical 3s trailing windows on both sides so smoothing adds no relative shift
        chat_x = rolling_sum(chat.n_authors.range(t0, t1), SMOOTH_S)
        loud = rolling_max(audio.loud.range(t0, t1), SMOOTH_S)
        L, r, _ = best_lag(chat_x, loud, self.max_lag)
        adopted = False
        if not math.isnan(r) and r >= self.cfg.min_corr:
            self.lag_s = self._clamp((1 - self.cfg.ema_alpha) * self.lag_s + self.cfg.ema_alpha * float(L))
            adopted = True
        rec = {"t": now, "best_lag": L, "corr": None if math.isnan(r) else round(r, 3), "adopted": adopted,
               "lag_s": round(self.lag_s, 2)}
        self.history.append(rec)
        log.info("lag refine %s", rec, extra={"data": rec})
