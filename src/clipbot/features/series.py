"""Dense per-bin time series keyed by absolute UTC (growable numpy array; NaN = no data)."""
from __future__ import annotations

import math

import numpy as np


class Series:
    def __init__(self, bin_s: float = 1.0, fill: float = np.nan, cap: int = 4096):
        self.bin_s = bin_s
        self.fill = fill
        self.base: int | None = None  # bin index of element 0
        self._v = np.full(cap, fill, dtype=np.float64)
        self.max_idx: int | None = None  # highest bin written

    def idx(self, t: float) -> int:
        return math.floor(t / self.bin_s + 1e-9)

    def _ensure(self, i: int) -> int:
        if self.base is None:
            self.base = i
        if i < self.base:  # prepend (rare: out-of-order early data)
            shift = self.base - i
            self._v = np.concatenate([np.full(shift, self.fill), self._v])
            self.base = i
        j = i - self.base
        if j >= len(self._v):
            n = max(len(self._v) * 2, j + 1)
            v = np.full(n, self.fill)
            v[: len(self._v)] = self._v
            self._v = v
        self.max_idx = i if self.max_idx is None else max(self.max_idx, i)
        return j

    def set_bin(self, i: int, value: float) -> None:
        j = self._ensure(i)  # must run before reading self._v (it may reallocate)
        self._v[j] = value

    def add_bin(self, i: int, value: float) -> None:
        j = self._ensure(i)
        cur = self._v[j]
        self._v[j] = value if np.isnan(cur) else cur + value

    def max_bin(self, i: int, value: float) -> None:
        j = self._ensure(i)
        cur = self._v[j]
        self._v[j] = value if np.isnan(cur) else max(cur, value)

    def get_bin(self, i: int) -> float:
        if self.base is None or i < self.base or i - self.base >= len(self._v):
            return self.fill
        return float(self._v[i - self.base])

    def range(self, i0: int, i1: int) -> np.ndarray:
        """Values for bins [i0, i1) (fill where absent)."""
        out = np.full(max(0, i1 - i0), self.fill)
        if self.base is None or i1 <= i0:
            return out
        a = max(i0, self.base)
        b = min(i1, self.base + len(self._v))
        if b > a:
            out[a - i0: b - i0] = self._v[a - self.base: b - self.base]
        return out

    def range_t(self, t0: float, t1: float) -> tuple[np.ndarray, np.ndarray]:
        i0, i1 = self.idx(t0), self.idx(t1)
        return (np.arange(i0, i1) * self.bin_s), self.range(i0, i1)
