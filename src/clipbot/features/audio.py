"""Audio features (SPEC §4.5, §5.2): RMS dBFS per 0.5s window → `loud` = max per 1s bin.

Windows are aligned to the absolute 0.5s grid on content UTC, so per-segment (live) and bulk
(replay cache) computation produce identical series."""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .. import media
from .series import Series

SR = 16000
WIN_S = 0.5
FLOOR_DB = -96.0


def decode_pcm(path: Path, ss: float | None = None, t: float | None = None) -> np.ndarray:
    """Mono 16 kHz int16 PCM via ffmpeg."""
    cmd = [media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin"]
    if ss is not None:
        cmd += ["-ss", f"{ss:.3f}"]
    cmd += ["-i", str(path)]
    if t is not None:
        cmd += ["-t", f"{t:.3f}"]
    # aresample async: fill the stream's audio gaps with silence so sample n is at time n/SR. Without it the
    # gaps are dropped and every later time runs early (2026-12-11: a Twitch VOD window lost 5 s in 400 s, so
    # word times were up to 4 s early, captions led the speech and rounds were cut in the wrong place).
    cmd += ["-vn", "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    cp = media.run(cmd, timeout=600)
    return np.frombuffer(cp.stdout, dtype=np.int16)


def rms_windows(t_start: float, pcm: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per absolute 0.5s window touched by this chunk: (window_idx, sum_sq, n_samples)."""
    if len(pcm) == 0:
        return np.zeros(0, np.int64), np.zeros(0), np.zeros(0)
    x = pcm.astype(np.float64) / 32768.0
    t = t_start + np.arange(len(x)) / SR
    w = np.floor(t / WIN_S + 1e-9).astype(np.int64)
    w0 = int(w[0])
    rel = w - w0
    ss = np.bincount(rel, weights=x * x)
    n = np.bincount(rel).astype(np.float64)
    idx = np.arange(len(ss)) + w0
    keep = n > 0
    return idx[keep], ss[keep], n[keep]


def to_db(sum_sq: float, n: float) -> float:
    if n <= 0:
        return FLOOR_DB
    ms = sum_sq / n
    return max(FLOOR_DB, 10 * math.log10(ms + 1e-12))


class AudioFeatures:
    """Accumulates RMS per 0.5s window; finalizes windows once data has moved past them."""

    def __init__(self):
        self.rms05 = Series(WIN_S)  # dBFS per 0.5s window
        self.loud = Series(1.0)  # max dBFS per 1s bin
        self._acc: dict[int, list[float]] = {}  # window idx -> [sum_sq, n]
        self.head_utc: float | None = None  # audio covered up to here

    def add_pcm(self, t_start: float, pcm: np.ndarray) -> None:
        idx, ss, n = rms_windows(t_start, pcm)
        for i, a, b in zip(idx.tolist(), ss.tolist(), n.tolist()):
            acc = self._acc.setdefault(i, [0.0, 0.0])
            acc[0] += a
            acc[1] += b
        t_end = t_start + len(pcm) / SR
        self.head_utc = t_end if self.head_utc is None else max(self.head_utc, t_end)
        self._finalize(math.floor(t_end / WIN_S + 1e-9))  # windows strictly before the current one

    def add_rms05(self, i: int, db: float) -> None:
        """Replay fast path: precomputed window value (same math as add_pcm)."""
        self._set(i, db)
        self.head_utc = max(self.head_utc or 0.0, (i + 1) * WIN_S)

    def flush(self) -> None:
        self._finalize(None)

    def _finalize(self, before: int | None) -> None:
        done = [i for i in self._acc if before is None or i < before]
        for i in sorted(done):
            a, b = self._acc.pop(i)
            self._set(i, to_db(a, b))

    def _set(self, i: int, db: float) -> None:
        self.rms05.set_bin(i, db)
        sec = math.floor(i * WIN_S + 1e-9)
        self.loud.max_bin(sec, db)


def bulk_rms05(path: Path, offset_s: float = 0.0, chunk_s: float = 600.0, duration_s: float | None = None
               ) -> tuple[int, np.ndarray]:
    """Whole-file RMS per 0.5s window on the file's own timeline (+offset). Returns (first_idx, dB array)."""
    vals: dict[int, list[float]] = {}
    pos = 0.0
    while duration_s is None or pos < duration_s:
        t = chunk_s if duration_s is None else min(chunk_s, duration_s - pos)
        pcm = decode_pcm(path, ss=pos, t=t)
        if len(pcm) == 0:
            break
        idx, ss, n = rms_windows(offset_s + pos, pcm)
        for i, a, b in zip(idx.tolist(), ss.tolist(), n.tolist()):
            acc = vals.setdefault(i, [0.0, 0.0])
            acc[0] += a
            acc[1] += b
        if len(pcm) < int(t * SR) - SR:  # short read → EOF
            break
        pos += t
    if not vals:
        return 0, np.zeros(0)
    i0, i1 = min(vals), max(vals)
    out = np.full(i1 - i0 + 1, FLOOR_DB)
    for i, (a, b) in vals.items():
        out[i - i0] = to_db(a, b)
    return i0, out
