"""Detector: lag calibration + scoring + candidate emission/logging for a StreamSession."""
from __future__ import annotations

import logging
import time

from ..logs import event
from ..store import Store, local_dt
from .lag import LagCalibrator
from .scorer import Candidate, Scorer

log = logging.getLogger(__name__)


class Detector:
    def __init__(self, sess, replay: bool, ingest_latency_s: float = 0.0):
        s = sess.s
        self.sess = sess
        self.lag = LagCalibrator(s.detect.lag, s.detect.reaction_prior_s, ingest_latency_s, replay=replay)
        self.scorer = Scorer(s.detect, sess.video_id, sess.session_start_utc)
        self.candidates: list[Candidate] = []
        self.ingest_latency_s = ingest_latency_s
        self.on_candidate = None  # async-capable hook set by the clip runner

    def tick(self, now: float) -> list[Candidate]:
        sess = self.sess
        self.lag.maybe_refine(now, sess.chat, sess.audio, self.ingest_latency_s)
        cands = self.scorer.update(now, sess.chat, sess.audio, self.lag.lag_s, sess.chat_available)
        for c in cands:
            c.features_snapshot["lag_s"] = round(self.lag.lag_s, 2)
            c.features_snapshot["emitted_at_utc"] = now
            self.candidates.append(c)
            ts = local_dt(c.peak_utc).strftime("%H:%M:%S")
            event(log, f"[{sess.channel.lstrip('@')} {ts}] cand#{len(self.candidates)} S={c.score_max:.1f} "
                       f"window={c.window_end_utc - c.window_start_utc:.0f}s", console=True,
                  candidate=c.to_dict())
        return cands

    def summary(self) -> dict:
        span_h = max(1e-9, (self.sess.t_now - self.sess.session_start_utc) / 3600)
        return {"candidates": len(self.candidates), "candidates_per_hour": round(len(self.candidates) / span_h, 2),
                "lag_s": round(self.lag.lag_s, 2), "lag_refines": len(self.lag.history)}


def attach_detection(sess, replay: bool, ingest_latency_s: float = 0.0) -> Detector:
    """The session's clip finder (its clip method's: chat/audio spikes for `moment`, customer rounds for
    `rounds`), the output store and the clip runner."""
    from ..clip.methods import method_of

    det = method_of(sess.s).attach_finder(sess, replay, ingest_latency_s)
    sess.detector = det
    sess.store = Store(sess.out_root, sess.channel, sess.video_id, sess.session_start_utc)
    from ..clip.runner import attach_runner

    attach_runner(sess)
    return det
