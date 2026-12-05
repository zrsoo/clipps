"""Frame sampling → JPEG bytes (640px wide, q=80)."""
from __future__ import annotations

import asyncio
import io
from pathlib import Path

from PIL import Image

from .. import media


async def frame_at(path: Path, t: float, width: int = 640, quality: int = 80) -> bytes:
    _, out, _ = await media.arun([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
                                  "-ss", f"{max(0.0, t):.3f}", "-i", str(path), "-frames:v", "1",
                                  "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "png", "-"],
                                 timeout=60)
    im = Image.open(io.BytesIO(out)).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


async def sample_frames(path: Path, file_t0: float, length: float, n: int = 10, width: int = 640,
                        quality: int = 80) -> list[tuple[float, bytes]]:
    """n frames evenly spaced across [file_t0, file_t0 + length]; returned t is window-relative."""
    ts = [(i + 0.5) * length / n for i in range(n)]
    sem = asyncio.Semaphore(4)

    async def one(t):
        async with sem:
            return t, await frame_at(path, file_t0 + t, width, quality)

    return list(await asyncio.gather(*(one(t) for t in ts)))
