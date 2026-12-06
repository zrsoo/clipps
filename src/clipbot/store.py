"""Output layout (SPEC §8): clips, sidecars, thumbnails, candidates.jsonl, run.json. Atomic writes."""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
import unicodedata
from pathlib import Path


def local_dt(utc: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(utc, tz=dt.timezone.utc).astimezone()


def slugify(s: str, n: int = 48) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return (s[:n].rstrip("-")) or "clip"


# Windows-forbidden filename characters → lookalikes, so the filename reads as the posting title
_FN_SWAP = str.maketrans({"?": "？", ":": "꞉", '"': "'", "/": "∕", "\\": "∖", "<": "‹", ">": "›", "|": "ǀ", "*": "∗"})


def filename_title(title: str, n: int = 100) -> str:
    """The posting title as a filename: same text, forbidden characters swapped for lookalikes."""
    s = re.sub(r"[\x00-\x1f]", " ", title.translate(_FN_SWAP))
    s = re.sub(r"\s+", " ", s).strip()[:n].rstrip(" .")
    return s or "clip"


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def atomic_write_json(path: Path, obj) -> None:
    atomic_write_bytes(path, json.dumps(obj, indent=1, ensure_ascii=False, default=str).encode("utf-8"))


class Store:
    def __init__(self, out_root: Path, channel_handle: str, video_id: str, session_start_utc: float):
        self.out_root = out_root
        day = local_dt(session_start_utc).strftime("%Y-%m-%d")
        ch = channel_handle.lstrip("@") or "unknown"
        self.dir = out_root / day / ch / video_id
        self.raw_dir = out_root / "_raw" / video_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cand_path = self.dir / "candidates.jsonl"
        self._lock = threading.Lock()

    def clip_base(self, peak_utc: float, title: str) -> Path:
        """<dir>/<posting title> (the filename is the title the clip is posted under); ` (2)` etc. on a clash."""
        name = filename_title(title)
        base = self.dir / name
        k = 2
        while (self.dir / f"{base.name}.mp4").exists():
            base = self.dir / f"{name} ({k})"
            k += 1
        return base

    def raw_path(self, candidate_id: str) -> Path:
        return self.raw_dir / f"{candidate_id}.mp4"

    def log_candidate(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            with open(self.cand_path, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()

    def write_run(self, manifest: dict) -> None:
        atomic_write_json(self.dir / "run.json", manifest)
