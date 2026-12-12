"""On-disk ring buffer of ~2s MPEG-TS segments indexed by content UTC (HLS PDT)."""
from __future__ import annotations

import bisect
import json
import logging
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import media

log = logging.getLogger(__name__)


class GapError(RuntimeError):
    pass


@dataclass(slots=True)
class Segment:
    seq: int
    pdt_utc: float
    duration: float
    path: str
    fetched_at: float

    @property
    def end_utc(self) -> float:
        return self.pdt_utc + self.duration


@dataclass
class CutResult:
    path: Path
    start_utc: float  # content UTC of the first segment (= its first video frame)
    end_utc: float
    coverage: float
    segments: int
    video_offset_s: float = 0.0  # file time of the first video frame (TS audio may start earlier)

    def file_time(self, utc: float) -> float:
        """Output-file timestamp of content time `utc`."""
        return utc - self.start_utc + self.video_offset_s


class RingBuffer:
    def __init__(self, root: Path, retain_s: float = 600.0, min_coverage: float = 0.90):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.retain_s = retain_s
        self.min_coverage = min_coverage
        self._segs: list[Segment] = []
        self._starts: list[float] = []
        self._lock = threading.Lock()
        self.pinned: dict[str, tuple[float, float]] = {}  # cut windows in progress: never evicted
        self.gaps: list[tuple[float, float]] = []

    # ------------------------------------------------------------ writes
    def add(self, seg: Segment) -> None:
        with self._lock:
            if self._segs:
                last = self._segs[-1]
                if seg.seq <= last.seq:
                    return  # duplicate
                gap = seg.pdt_utc - last.end_utc
                if gap > 0.5:
                    self.gaps.append((last.end_utc, seg.pdt_utc))
                    log.warning("buffer gap %.1fs before seq %d", gap, seg.seq)
            self._segs.append(seg)
            self._starts.append(seg.pdt_utc)

    def evict(self, now_content: float) -> int:
        """Delete segments older than now - retain_s, unless covered by a pinned window."""
        horizon = now_content - self.retain_s
        removed = 0
        with self._lock:
            keep_from = 0
            for i, s in enumerate(self._segs):
                if s.end_utc >= horizon or any(a <= s.end_utc and s.pdt_utc <= b for a, b in self.pinned.values()):
                    break
                keep_from = i + 1
            old, self._segs = self._segs[:keep_from], self._segs[keep_from:]
            self._starts = self._starts[keep_from:]
        for s in old:
            try:
                Path(s.path).unlink(missing_ok=True)
                removed += 1
            except OSError as e:  # Windows: file may be open by a concurrent cut; retry next time
                log.debug("evict %s failed: %s", s.path, e)
        return removed

    # ------------------------------------------------------------ reads
    @property
    def head_utc(self) -> float | None:
        return self._segs[-1].end_utc if self._segs else None

    @property
    def tail_utc(self) -> float | None:
        return self._segs[0].pdt_utc if self._segs else None

    def __len__(self) -> int:
        return len(self._segs)

    def segments(self) -> list[Segment]:
        with self._lock:
            return list(self._segs)

    def covering(self, t0: float, t1: float) -> list[Segment]:
        with self._lock:
            i = max(0, bisect.bisect_right(self._starts, t0) - 1)
            out = []
            for s in self._segs[i:]:
                if s.pdt_utc >= t1:
                    break
                if s.end_utc > t0:
                    out.append(s)
            return out

    def coverage(self, t0: float, t1: float) -> float:
        segs = self.covering(t0, t1)
        cov = sum(max(0.0, min(s.end_utc, t1) - max(s.pdt_utc, t0)) for s in segs)
        return cov / max(1e-9, t1 - t0)

    def longest_run(self, t0: float, t1: float, tol: float = 0.5) -> tuple[float, float] | None:
        """The longest unbroken stretch of [t0, t1] the buffer holds (segments joined when the hole between
        them is under tol s), clamped to the window."""
        best, a, b = None, None, None
        for s in self.covering(t0, t1):
            if a is not None and s.pdt_utc - b <= tol:
                b = s.end_utc
            else:
                a, b = s.pdt_utc, s.end_utc
            run = (max(a, t0), min(b, t1))
            if best is None or run[1] - run[0] > best[1] - best[0]:
                best = run
        return best

    def continuity(self, tol: float = 0.25) -> dict:
        segs = self.segments()
        breaks = [(a.seq, b.seq, round(b.pdt_utc - a.end_utc, 3)) for a, b in zip(segs, segs[1:])
                  if abs(b.pdt_utc - a.end_utc) > tol]
        return {"segments": len(segs), "breaks": breaks,
                "span_s": round(segs[-1].end_utc - segs[0].pdt_utc, 3) if segs else 0.0}

    def pin(self, key: str, t0: float, t1: float) -> None:
        self.pinned[key] = (t0, t1)

    def unpin(self, key: str) -> None:
        self.pinned.pop(key, None)

    def cut(self, t0: float, t1: float, out_path: Path) -> CutResult:
        """Concat covering segments with stream copy. Frame-accurate trim happens at render time
        using result.start_utc as the file's t=0."""
        segs = self.covering(t0, t1)
        if not segs:
            raise GapError(f"no segments cover [{t0:.1f}, {t1:.1f}]")
        cov = self.coverage(t0, t1)
        if cov < self.min_coverage:
            raise GapError(f"coverage {cov:.0%} < {self.min_coverage:.0%} for [{t0:.1f}, {t1:.1f}]")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        lst = out_path.with_suffix(".concat.txt")
        with open(lst, "w", encoding="utf-8") as f:
            for s in segs:
                p = Path(s.path).resolve().as_posix().replace("'", r"'\''")
                f.write(f"file '{p}'\n")
        tmp = out_path.with_name(out_path.stem + ".tmp.mp4")
        try:
            media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                       "-i", lst, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart",
                       tmp], timeout=120)
            tmp.replace(out_path)
        finally:
            lst.unlink(missing_ok=True)
            tmp.unlink(missing_ok=True)
        v0 = 0.0
        try:
            for st in media.probe(out_path)["streams"]:
                if st.get("codec_type") == "video":
                    v0 = float(st.get("start_time") or 0.0)
                    break
        except Exception:  # noqa: BLE001
            pass
        return CutResult(out_path, segs[0].pdt_utc, segs[-1].end_utc, cov, len(segs), v0)

    def write_index(self, path: Path) -> None:
        with open(path, "w", encoding="utf-8") as f:
            for s in self.segments():
                f.write(json.dumps(asdict(s)) + "\n")
