"""Clocks on the content-UTC axis. WallClock for live; VirtualClock driven by replay."""
from __future__ import annotations

import asyncio
import time


class WallClock:
    """Live: 'now' on the content axis is wall time minus ingest latency, which callers account for;
    the clock itself is plain wall time."""

    def now(self) -> float:
        return time.time()

    async def sleep(self, s: float) -> None:
        await asyncio.sleep(s)


class VirtualClock:
    """Replay: time advances only when the driver says so. speed=None → as fast as consumers allow;
    speed=k → the driver paces real time at k× content time."""

    def __init__(self, start: float, speed: float | None = None):
        self._now = start
        self.speed = speed
        self._wall0 = time.monotonic()
        self._virt0 = start

    def now(self) -> float:
        return self._now

    async def advance_to(self, t: float) -> None:
        if t < self._now:
            return
        if self.speed:
            target_wall = self._wall0 + (t - self._virt0) / self.speed
            d = target_wall - time.monotonic()
            if d > 0:
                await asyncio.sleep(d)
        self._now = t

    async def sleep(self, s: float) -> None:  # virtual sleep: no-op in max mode
        await self.advance_to(self._now + s)
