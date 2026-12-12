"""ClipRunner: candidate → (buffer ready) raw cut → worker pool (ASR → frames → judge → render → store).

Backpressure (SPEC §3): ingest never blocks on clip work in live mode; if more than max_queue
candidates wait, the lowest-score one is dropped and logged. In replay the virtual clock waits
instead ("as fast as consumers allow"), so eval results don't depend on machine speed."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..detect.scorer import Candidate
from ..ingest.ringbuffer import GapError
from ..logs import event

log = logging.getLogger(__name__)


@dataclass
class Job:
    cand: Candidate
    emitted_wall: float
    raw_path: Path | None = None
    raw_start_utc: float | None = None
    raw_video_offset: float = 0.0
    ready_wall: float | None = None
    timings: dict = field(default_factory=dict)


class ClipRunner:
    def __init__(self, sess):
        self.sess = sess
        s = sess.s
        self.max_queue = s.detect.max_queue
        self.n_workers = s.n_workers
        self.waiting: list[Job] = []  # emitted, buffer not yet covering ready_utc
        self.queue: list[Job] = []  # raw cut done, waiting for a worker
        self.active = 0
        self.records: list[dict] = []
        self._tasks: set[asyncio.Task] = set()
        self.replay = sess.mode == "replay"
        self.judge_on = sess.judge_enabled
        self.worker = None
        self.totals = {"accepted": 0, "near_miss": 0, "rejected": 0, "dropped": 0, "deferred": 0, "errors": 0,
                       "cost_usd": 0.0}

    async def start(self) -> None:
        if self.judge_on:
            from .worker import ClipWorker

            self.worker = ClipWorker(self.sess)
            await self.worker.start()

    # ------------------------------------------------------------ per tick
    async def on_tick(self, now: float, cands: list[Candidate]) -> None:
        sess = self.sess
        pump = getattr(getattr(sess, "detector", None), "pump", None)
        if pump is not None:  # finders with async work (rounds: the rolling transcript) emit from here
            cands = list(cands) + await pump(now)
        for c in cands:
            if not self.judge_on:
                self._record(Job(c, time.time()), status="candidate", note="judge disabled")
                continue
            sess.ring.pin(c.id, c.window_start_utc, c.window_end_utc)
            self.waiting.append(Job(c, time.time()))
        head = sess.ring.head_utc or 0
        still = []
        for j in self.waiting:
            if head >= j.cand.ready_utc:
                self._cut(j)
            elif now - j.cand.ready_utc > 120:  # buffer never caught up (gap)
                sess.ring.unpin(j.cand.id)
                self._record(j, status="rejected:gap", note=f"buffer head {head:.0f} < ready {j.cand.ready_utc:.0f}")
            else:
                still.append(j)
        self.waiting = still
        self._dispatch()
        if self.replay:  # consumer-paced: hold the virtual clock while the queue is full
            while len(self.queue) >= self.max_queue:
                await asyncio.sleep(0.05)
                self._dispatch()

    def _cut(self, j: Job) -> None:
        sess = self.sess
        c = j.cand
        t = time.time()
        try:
            raw = sess.store.raw_path(c.id)
            try:
                res = sess.ring.cut(c.window_start_utc, c.window_end_utc, raw)
            except GapError:
                run = sess.ring.longest_run(c.window_start_utc, c.window_end_utc)
                min_run = sess.s.buffer.min_run_s
                if not min_run or run is None or run[1] - run[0] < min_run:
                    raise
                # an ad break inside the window: clip the longest unbroken stretch instead of dropping it
                j.timings["trimmed_window"] = [round(c.window_start_utc, 1), round(c.window_end_utc, 1)]
                c.window_start_utc, c.window_end_utc = run
                c.onset_utc = min(max(c.onset_utc, run[0]), run[1])
                c.peak_utc = min(max(c.peak_utc, run[0]), run[1])
                res = sess.ring.cut(c.window_start_utc, c.window_end_utc, raw)
            j.raw_path, j.raw_start_utc, j.raw_video_offset = res.path, res.start_utc, res.video_offset_s
            j.ready_wall = time.time()
            j.timings["cut_s"] = round(time.time() - t, 2)
            j.timings["coverage"] = round(res.coverage, 3)
        except GapError as e:
            self._record(j, status="rejected:gap", note=str(e))
            return
        except Exception as e:  # noqa: BLE001
            log.exception("cut failed for %s", c.id)
            self._record(j, status="rejected:cut_error", note=f"{type(e).__name__}: {e}")
            return
        finally:
            sess.ring.unpin(c.id)
        self.queue.append(j)
        if not self.replay and len(self.queue) > self.max_queue:
            worst = min(self.queue, key=lambda x: x.cand.score_max)
            self.queue.remove(worst)
            self._record(worst, status="dropped:queue", note=f"queue>{self.max_queue}")

    def _dispatch(self) -> None:
        while self.queue and self.active < self.n_workers:
            j = self.queue.pop(0)  # FIFO
            self.active += 1
            task = asyncio.create_task(self._run(j))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _run(self, j: Job) -> None:
        try:
            rec = await self.worker.process(j)
            self._record(j, **rec)
        except asyncio.CancelledError:
            self._record(j, status="rejected:cancelled")
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("clip worker failed for %s", j.cand.id)
            self._record(j, status="rejected:worker_error", note=f"{type(e).__name__}: {e}")
        finally:
            self.active -= 1
            self._dispatch()

    async def drain(self) -> None:
        """End of stream: cut whatever is ready, wait for all workers."""
        head = self.sess.ring.head_utc or 0
        for j in list(self.waiting):
            if head >= j.cand.window_end_utc:
                self._cut(j)
            else:
                self._record(j, status="rejected:stream_end")
        self.waiting = []
        while self.queue or self.active:
            self._dispatch()
            await asyncio.sleep(0.1)
        if self.worker:
            await self.worker.close()

    async def cancel(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.worker:
            await self.worker.close()

    # ------------------------------------------------------------ logging
    def _record(self, j: Job, status: str, note: str | None = None, **extra) -> None:
        c = j.cand
        rec = {
            "candidate_id": c.id, "video_id": c.video_id, "status": status, "note": note,
            "onset_utc": c.onset_utc, "peak_utc": c.peak_utc, "score_max": c.score_max,
            "window": [c.window_start_utc, c.window_end_utc], "features": c.features_snapshot,
            "timings": j.timings, "raw_path": str(j.raw_path) if j.raw_path else None,
            "raw_start_utc": j.raw_start_utc, "raw_video_offset": j.raw_video_offset,
        }
        rec.update(extra)
        self.records.append(rec)
        self.sess.store.log_candidate(rec)
        key = status.split(":")[0]
        if key in ("accepted", "near_miss", "rejected", "dropped", "deferred"):
            self.totals[key] += 1
        self.totals["cost_usd"] = round(self.totals["cost_usd"] + float(extra.get("cost_usd") or 0.0), 4)
        if status != "candidate" and not extra.get("console_logged"):
            event(log, f"  cand {c.id} → {status.upper()}" + (f" ({note})" if note else ""), console=True)
        # keep raw windows only for accepted (or keep_rejected_raw)
        if j.raw_path and not status.startswith(("accepted", "deferred")) and status != "rejected:budget" \
                and not self.sess.s.render.keep_rejected_raw:
            try:
                Path(j.raw_path).unlink(missing_ok=True)
            except OSError:
                pass


def attach_runner(sess) -> ClipRunner:
    r = ClipRunner(sess)
    sess.runner = r
    sess.on_tick = r.on_tick

    def finalize(stats: dict) -> None:
        from ..run_manifest import write_manifest

        write_manifest(sess, stats)

    sess.finalize = finalize
    return r
