"""VOD cache retention.

A replay keeps everything for one VOD under `cache/<key>.*`: the video (`.mp4`, 6-30 GB), `.meta.json`,
`.chat.jsonl`, `.rms05.npz` and the `.segs/` segment dir. Two marker files track its life:

- `<key>.inuse`: written when a replay starts on the VOD (holds the PID), removed when it ends.
- `<key>.clipped`: written when a replay into output_dir finishes; holds the time.

`prune()` deletes every `<key>.*` entry once its `.clipped` time is `cache_retention_days` old. VODs without a
`.clipped` marker (eval VODs, a replay that crashed, a download in progress) are never deleted, and neither is a
key whose replay is still running or that something touched in the last hour. Re-replaying a clipped VOD
inside the window clears its marker until that replay finishes, which restarts the clock.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

INUSE = ".inuse"
CLIPPED = ".clipped"
RECENT_S = 3600.0  # anything touched this recently is in use (a download writes its .part files continuously)


def key_of(name: str) -> str:
    """Cache keys (YouTube ids, twitch-v<id>, file_<hash>) contain no dots: the key is the name up to the first."""
    return name.split(".", 1)[0]


def _entries(cache: Path, key: str) -> list[Path]:
    return [p for p in cache.glob(f"{key}.*") if key_of(p.name) == key]


def mark_inuse(cache: Path, key: str) -> None:
    """A replay is starting on `key`: protect it from pruning and clear an old `.clipped` time."""
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"{key}{INUSE}").write_text(json.dumps({"pid": os.getpid(), "since": time.time()}), encoding="utf-8")
    (cache / f"{key}{CLIPPED}").unlink(missing_ok=True)


def release(cache: Path, key: str, clipped: bool) -> None:
    """The replay on `key` ended; `clipped` starts the retention clock."""
    if clipped:
        (cache / f"{key}{CLIPPED}").write_text(json.dumps({"clipped_at": time.time()}), encoding="utf-8")
    (cache / f"{key}{INUSE}").unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    import psutil

    try:
        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _inuse(cache: Path, key: str) -> bool:
    p = cache / f"{key}{INUSE}"
    if not p.exists():
        return False
    try:
        pid = int(json.loads(p.read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return True  # unreadable: assume a replay holds it
    return _pid_alive(pid)


def _clipped_at(p: Path) -> float:
    try:
        return float(json.loads(p.read_text(encoding="utf-8"))["clipped_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return p.stat().st_mtime


def _size(p: Path) -> int:
    try:
        if p.is_dir():
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        return p.stat().st_size
    except OSError:
        return 0


@dataclass
class CacheEntry:
    key: str
    bytes: int
    clipped_at: float | None  # None: not clipped (kept forever)
    expires_at: float | None
    inuse: bool


def status(cache: Path, days: float) -> list[CacheEntry]:
    """Every key in the cache with its size and retention state, biggest first."""
    if not cache.is_dir():
        return []
    keys: dict[str, list[Path]] = {}
    for p in cache.iterdir():
        keys.setdefault(key_of(p.name), []).append(p)
    out = []
    for key, ents in keys.items():
        mk = cache / f"{key}{CLIPPED}"
        at = _clipped_at(mk) if mk.exists() else None
        out.append(CacheEntry(key, sum(_size(p) for p in ents), at, at + days * 86400 if at is not None else None,
                              _inuse(cache, key)))
    return sorted(out, key=lambda e: -e.bytes)


def prune(cache: Path, days: float, *, now: float | None = None, dry_run: bool = False) -> list[tuple[str, int]]:
    """Delete the VODs clipped more than `days` ago. Returns [(key, bytes freed)]. `days` <= 0 disables pruning."""
    if days <= 0 or not cache.is_dir():
        return []
    now = time.time() if now is None else now
    freed = []
    for mk in sorted(cache.glob(f"*{CLIPPED}")):
        key = key_of(mk.name)
        age = now - _clipped_at(mk)
        if age < days * 86400 or _inuse(cache, key):
            continue
        ents = [p for p in _entries(cache, key) if p != mk]
        try:
            newest = max((p.stat().st_mtime for p in ents if p.name != f"{key}{INUSE}"), default=0.0)
        except OSError:
            continue  # an entry vanished under us: something is working on it
        if now - newest < RECENT_S:
            continue
        n = sum(_size(p) for p in ents)
        if dry_run:
            freed.append((key, n))
            continue
        ok = True
        for p in ents:
            try:
                shutil.rmtree(p) if p.is_dir() else p.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:  # e.g. Windows: the file is open in a player
                ok = False
                log.warning("cache prune: could not delete %s: %s", p, e)
        if ok:
            mk.unlink(missing_ok=True)  # last, so a partial delete is retried next time
        log.info("cache prune: %s %s (%.1f GB, clipped %.1f days ago)", "deleted" if ok else "partly deleted",
                 key, n / 2**30, age / 86400)
        freed.append((key, n))
    return freed
