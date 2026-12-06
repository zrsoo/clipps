"""Concurrent live sessions (clipbot watch): shared ASR pool + judge budget."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from clipbot.clip import worker as worker_mod
from clipbot.clip.worker import ClipWorker, SharedResources
from clipbot.config import Settings


def _sess(s: Settings, tmp: Path, shared=None):
    ns = SimpleNamespace(s=s, store=SimpleNamespace(raw_dir=tmp), render_enabled=True)
    if shared is not None:
        ns.shared = shared
    return ns


def test_shared_budget_caps_all_sessions(tmp_path):
    s = Settings(judge={"max_calls_per_hour": 3})
    shared = SharedResources(s)
    a, b = ClipWorker(_sess(s, tmp_path, shared)), ClipWorker(_sess(s, tmp_path, shared))
    assert a.budget is b.budget is shared.budget
    for w in (a, b, a):
        assert w.budget.check() is None
        w.budget.record_call(0.0)
    assert b.budget.check() == "rejected:budget"  # 3 calls across both streams hit the cap
    a.budget.rate_limited(None)
    assert b.budget.check() == "deferred:rate_limited"  # one session's rate limit pauses the other


def test_unshared_worker_keeps_own_budget(tmp_path):
    s = Settings()
    a, b = ClipWorker(_sess(s, tmp_path)), ClipWorker(_sess(s, tmp_path))
    assert a.budget is not b.budget


def test_shared_asr_created_once_and_not_closed_by_workers(tmp_path, monkeypatch):
    made, closed = [], []

    class FakePool:
        desc = "fake"

        def __init__(self, *a):
            made.append(a)

        def close(self):
            closed.append(1)

    monkeypatch.setattr(worker_mod, "AsrPool", FakePool)
    monkeypatch.setattr(worker_mod, "pick_asr", lambda *a: ("tiny", "cpu", "int8"))
    s = Settings()
    shared = SharedResources(s)

    async def go():
        ws = [ClipWorker(_sess(s, tmp_path, shared)) for _ in range(3)]
        await asyncio.gather(*(w.start() for w in ws))
        assert len({id(w.asr) for w in ws}) == 1
        for w in ws:
            await w.close()

    asyncio.run(go())
    assert len(made) == 1 and not closed
    shared.close()
    assert closed == [1]

