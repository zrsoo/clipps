"""Video sources. ReplayFileSource: cached VOD → 2s MPEG-TS segments on the synthetic content-UTC
axis (pdt = stream_start_utc + offset). LiveHlsSource lives in ingest/hls.py."""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .. import media
from ..features.audio import WIN_S, bulk_rms05
from .ringbuffer import Segment

log = logging.getLogger(__name__)


@dataclass
class SegInfo:
    seq: int
    start: float  # offset on the VOD timeline
    end: float
    path: Path


class ReplayFileSource:
    def __init__(self, video_path: Path, cache_dir: Path, key: str, start_utc: float, segment_s: float = 2.0):
        self.video_path = video_path
        self.key = key
        self.start_utc = start_utc
        self.segment_s = segment_s
        self.seg_dir = cache_dir / f"{key}.segs"
        self.rms_path = cache_dir / f"{key}.rms05.npz"
        self.segs: list[SegInfo] = []
        self._next = 0

    @staticmethod
    def key_for_file(p: Path) -> str:
        st = p.stat()
        return "file_" + hashlib.sha1(f"{p.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:12]

    # ------------------------------------------------------------ preparation (cached)
    def prepare(self) -> "ReplayFileSource":
        lst = self.seg_dir / "list.csv"
        if not lst.exists():
            self._segment()
        self.segs = []
        with open(lst, encoding="utf-8") as f:
            for i, row in enumerate(csv.reader(f)):
                if len(row) < 3:
                    continue
                self.segs.append(SegInfo(i, float(row[1]), float(row[2]), self.seg_dir / row[0]))
        if not self.segs:
            raise RuntimeError(f"no segments produced in {self.seg_dir}")
        return self

    def _segment(self) -> None:
        tmp = self.seg_dir.with_name(self.seg_dir.name + ".tmp")
        if tmp.exists():
            for f in tmp.iterdir():
                f.unlink()
        tmp.mkdir(parents=True, exist_ok=True)
        t = time.time()
        media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-i", self.video_path,
                   "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "segment",
                   "-segment_time", f"{self.segment_s}", "-segment_format", "mpegts",
                   "-segment_list", tmp / "list.csv", "-segment_list_type", "csv",
                   tmp / "%06d.ts"], timeout=3600)
        tmp.replace(self.seg_dir)
        n = sum(1 for _ in self.seg_dir.glob("*.ts"))
        log.info("segmented %s: %d segments in %.0fs", self.key, n, time.time() - t)

    def rms05(self) -> tuple[int, np.ndarray]:
        """Cached bulk RMS per 0.5s window on the VOD timeline: (first_window_idx, dB)."""
        if self.rms_path.exists():
            z = np.load(self.rms_path)
            return int(z["i0"]), z["db"]
        t = time.time()
        i0, db = bulk_rms05(self.video_path)
        np.savez(self.rms_path, i0=i0, db=db)
        log.info("audio rms %s: %d windows in %.0fs", self.key, len(db), time.time() - t)
        return i0, db

    # ------------------------------------------------------------ emission (no lookahead)
    def seek(self, offset_s: float) -> None:
        self._next = 0
        while self._next < len(self.segs) and self.segs[self._next].end <= offset_s:
            self._next += 1

    def emit_until(self, t_utc: float, buffer_dir: Path) -> list[Segment]:
        """Segments whose end (content UTC) <= t_utc, hard-linked into the live ring-buffer dir."""
        out = []
        while self._next < len(self.segs):
            s = self.segs[self._next]
            end_utc = self.start_utc + s.end
            if end_utc > t_utc:
                break
            dst = buffer_dir / f"{s.seq:06d}.ts"
            if not dst.exists():
                try:
                    os.link(s.path, dst)
                except OSError:
                    import shutil

                    shutil.copyfile(s.path, dst)
            out.append(Segment(s.seq, self.start_utc + s.start, s.end - s.start, str(dst), t_utc))
            self._next += 1
        return out

    @property
    def duration(self) -> float:
        return self.segs[-1].end if self.segs else 0.0


def rms_index_offset(start_utc: float) -> int:
    """Window-index shift from VOD timeline to content UTC (exact when start_utc is a multiple of 0.5s)."""
    return int(round(start_utc / WIN_S))


def write_json(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)
