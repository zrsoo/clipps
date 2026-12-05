"""Ground truth from the yt-dlp `heatmap` (YouTube "most replayed"): local maxima with >= 60s
separation → top-10 per VOD (SPEC §10.3).

YouTube always returns 100 bins, so resolution scales with VOD length (112 min → 67s bins,
715 min → 429s bins). Each GT peak keeps its bin bounds so metrics can report both the spec's
point rule and a resolution-aware bin-overlap rule."""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass
class GTPeak:
    t: float  # seconds from stream start (bin center)
    bin_start: float
    bin_end: float
    value: float
    rank: int

    def to_dict(self) -> dict:
        return asdict(self)


def gt_peaks(heatmap: list[dict], k: int = 10, min_sep_s: float = 60.0) -> list[GTPeak]:
    pts = [((h["start_time"] + h["end_time"]) / 2, h["start_time"], h["end_time"], float(h["value"]))
           for h in heatmap]
    pts.sort()
    n = len(pts)
    maxima = []
    for i, (t, a, b, v) in enumerate(pts):
        left = pts[i - 1][3] if i > 0 else -1.0
        right = pts[i + 1][3] if i < n - 1 else -1.0
        if v > left and v >= right:
            maxima.append((t, a, b, v))
    maxima.sort(key=lambda x: -x[3])
    chosen: list[tuple] = []
    for m in maxima:
        if all(abs(m[0] - c[0]) >= min_sep_s for c in chosen):
            chosen.append(m)
        if len(chosen) == k:
            break
    return [GTPeak(t, a, b, v, r + 1) for r, (t, a, b, v) in enumerate(chosen)]


def hit_point(gt: GTPeak, lo: float, hi: float) -> bool:
    return lo <= gt.t <= hi


def hit_bin(gt: GTPeak, lo: float, hi: float) -> bool:
    return lo <= gt.bin_end and gt.bin_start <= hi
