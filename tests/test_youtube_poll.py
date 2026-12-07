import asyncio

from clipbot import live as live_mod
from clipbot.config import Settings


async def test_youtube_not_asked_again_while_its_session_runs(monkeypatch):
    """Every extra request raises the odds of YouTube's bot-check, so a handle whose stream is being clipped
    isn't polled until that session ends."""
    calls = []
    gate = asyncio.Event()

    def fake_live(handle, opts):
        calls.append(handle)
        return "vid1", {"title": "t"}

    class FakeSession:
        def __init__(self, s, vid, handle, title, shared=None):
            self.video_id = vid

    async def fake_run(sess):
        await gate.wait()

    monkeypatch.setattr(live_mod, "channel_live_video", fake_live)
    monkeypatch.setattr(live_mod, "LiveSession", FakeSession)
    monkeypatch.setattr(live_mod, "_run_guarded", fake_run)
    w = live_mod.Watcher.__new__(live_mod.Watcher)
    w.s = Settings(channels=["@x"], watch={"poll_s": 0.01})
    w.stop, w.sessions, w.shared = asyncio.Event(), {}, None
    w._botchecks, w._yt_vids, w._yt_started, w._yt_unverified_runs = {}, {}, {}, {}
    task = asyncio.create_task(w.poll_youtube("@x"))
    await asyncio.sleep(0.2)
    assert calls == ["@x"]  # one check found it live; none while the session runs
    gate.set()
    await asyncio.sleep(0.1)
    assert len(calls) > 1  # session over: polling again
    w.stop.set()
    await asyncio.wait_for(task, 2)
