"""ffmpeg/ffprobe discovery, subprocess helpers, hardware encoder detection."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Sequence

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


class FFmpegError(RuntimeError):
    pass


def _candidates(name: str) -> list[Path]:
    exe = name + (".exe" if sys.platform == "win32" else "")
    out: list[Path] = []
    if sys.platform == "win32":
        la = Path(os.environ.get("LOCALAPPDATA", ""))
        out.append(la / "Microsoft" / "WinGet" / "Links" / exe)
        pk = la / "Microsoft" / "WinGet" / "Packages"
        if pk.exists():
            out += sorted(pk.glob(f"Gyan.FFmpeg*/*/bin/{exe}"), reverse=True)
    return out


_override: dict[str, Path] = {}


def set_ffmpeg_dir(path: Path | None) -> None:
    """Config `ffmpeg_path` may point to ffmpeg.exe or its directory."""
    if path is None:
        return
    d = path if path.is_dir() else path.parent
    for n in ("ffmpeg", "ffprobe"):
        p = d / (n + (".exe" if sys.platform == "win32" else ""))
        if p.exists():
            _override[n] = p
    find_tool.cache_clear()


@lru_cache(maxsize=None)
def find_tool(name: str) -> Path | None:
    if name in _override:
        return _override[name]
    w = shutil.which(name)
    if w:
        return Path(w)
    for c in _candidates(name):
        if c.exists():
            return c
    return None


def ffmpeg() -> str:
    p = find_tool("ffmpeg")
    if not p:
        raise FFmpegError("ffmpeg not found (install: winget install Gyan.FFmpeg / brew install ffmpeg / apt install ffmpeg)")
    return str(p)


def ffprobe() -> str:
    p = find_tool("ffprobe")
    if not p:
        raise FFmpegError("ffprobe not found")
    return str(p)


def run(args: Sequence[str | Path], *, timeout: float | None = None, check: bool = True,
        capture: bool = True, input: bytes | None = None) -> subprocess.CompletedProcess:
    cmd = [str(a) for a in args]
    cp = subprocess.run(cmd, capture_output=capture, timeout=timeout, input=input,
                        creationflags=CREATE_NO_WINDOW)
    if check and cp.returncode != 0:
        err = (cp.stderr or b"").decode("utf-8", "replace")[-3000:]
        raise FFmpegError(f"{Path(cmd[0]).name} exited {cp.returncode}: {err}")
    return cp


async def arun(args: Sequence[str | Path], *, timeout: float | None = None, check: bool = True) -> tuple[int, bytes, bytes]:
    """Async subprocess; the child is killed on cancel/timeout (clean Ctrl+C on Windows)."""
    cmd = [str(a) for a in args]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        with _suppress():
            proc.kill()
        with _suppress():
            await asyncio.wait_for(proc.wait(), 5)
        raise
    if check and proc.returncode != 0:
        raise FFmpegError(f"{Path(cmd[0]).name} exited {proc.returncode}: {err.decode('utf-8', 'replace')[-3000:]}")
    return proc.returncode or 0, out, err


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return True


def ffmpeg_version() -> tuple[str, tuple[int, int]]:
    out = run([ffmpeg(), "-hide_banner", "-version"]).stdout.decode("utf-8", "replace")
    line = out.splitlines()[0]
    m = re.search(r"version\s+n?(\d+)\.(\d+)", line)
    ver = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    return line, ver


def ffmpeg_buildconf() -> str:
    return run([ffmpeg(), "-hide_banner", "-buildconf"]).stdout.decode("utf-8", "replace")


def has_filter(name: str) -> bool:
    out = run([ffmpeg(), "-hide_banner", "-filters"]).stdout.decode("utf-8", "replace")
    return re.search(rf"^\s*\S+\s+{re.escape(name)}\s", out, re.M) is not None


def has_encoder(name: str) -> bool:
    out = run([ffmpeg(), "-hide_banner", "-encoders"]).stdout.decode("utf-8", "replace")
    return re.search(rf"^\s*\S+\s+{re.escape(name)}\s", out, re.M) is not None


def probe(path: Path) -> dict:
    cp = run([ffprobe(), "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    return json.loads(cp.stdout)


# ---------------------------------------------------------------- encoders

ENCODER_ORDER = ["h264_videotoolbox", "h264_nvenc", "h264_qsv", "h264_amf", "libx264"]


@dataclass(frozen=True)
class Encoder:
    name: str

    @property
    def hardware(self) -> bool:
        return self.name != "libx264"

    @property
    def pix_fmt(self) -> str:
        return "nv12" if self.name == "h264_qsv" else "yuv420p"

    def args(self, crf: int = 20, preset: str = "medium", bitrate: str = "12M", maxrate: str = "18M",
             bufsize: str = "24M") -> list[str]:
        n = self.name
        if n == "libx264":
            return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-profile:v", "high", "-pix_fmt", "yuv420p"]
        common = ["-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize, "-profile:v", "high"]
        if n == "h264_nvenc":
            return ["-c:v", n, "-preset", "p5", "-tune", "hq", "-rc", "vbr", *common, "-pix_fmt", "yuv420p"]
        if n == "h264_qsv":
            return ["-c:v", n, "-preset", "medium", *common, "-pix_fmt", "nv12"]
        if n == "h264_amf":
            return ["-c:v", n, "-quality", "quality", "-rc", "vbr_peak", *common, "-pix_fmt", "yuv420p"]
        if n == "h264_videotoolbox":
            return ["-c:v", n, *common, "-pix_fmt", "yuv420p"]
        raise ValueError(n)


def probe_encoder(name: str) -> tuple[bool, str]:
    """1-frame 1080x1920 test encode."""
    if name == "h264_videotoolbox" and sys.platform != "darwin":
        return False, "not macOS"
    if not has_encoder(name):
        return False, "not compiled into ffmpeg"
    enc = Encoder(name)
    cmd = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=1080x1920:r=30:d=0.1",
           "-frames:v", "1", *enc.args(), "-f", "null", "-"]
    try:
        cp = run(cmd, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        return False, "timeout"
    if cp.returncode == 0:
        return True, "ok"
    return False, (cp.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:][0] if cp.stderr else "failed"


@lru_cache(maxsize=4)
def detect_encoder(preferred: str = "auto") -> tuple[Encoder, dict[str, str]]:
    """Returns the chosen encoder and per-candidate probe results."""
    results: dict[str, str] = {}
    order = ENCODER_ORDER if preferred == "auto" else [preferred, "libx264"]
    for name in order:
        ok, why = probe_encoder(name)
        results[name] = why
        if ok:
            return Encoder(name), results
    raise FFmpegError(f"no usable H.264 encoder: {results}")
