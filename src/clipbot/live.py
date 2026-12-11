"""Live mode (SPEC §4.1–4.4): `clipbot watch`.

Watcher polls each channel every watch.poll_s: YouTube `@handle`s via /live (yt-dlp, no Data API quota),
Kick `kick:<slug>` entries via the Kick channel API, Twitch `twitch:<login>` entries via Twitch's GraphQL API.
A live stream gets one LiveSession: LiveHlsSource / KickHlsSource / TwitchHlsSource → RingBuffer + audio RMS,
LiveChatSource / KickChatSource / TwitchChatSource → chat features,
content-time ticker → Detector → ClipRunner (worker pool). A session ends on EXT-X-ENDLIST / not-live, or after
watch.session_end_grace_s of failed reconnects; the watcher then resumes polling.

Several channels live at once (YouTube, Kick and Twitch mixed) run concurrently in one process (one LiveSession
task per live stream; Kick and Twitch sessions are keyed by channel, so a stream restart can't double up).
They share one ASR pool and one judge budget (clip.worker.SharedResources);
everything else (buffer, detection, clip workers, output dir, run.json) is per session.

Clock: content time = the newest buffered segment's PDT + duration. Detection ticks once per content
second up to that head; chat (server-receive UTC) is shifted onto content time by the lag calibrator.

Fault injection for the A2 tests: create `<buffer>/<video_id>/FAULT_DROP` containing a number of seconds;
ingest then behaves as if the network were down for that long (requests fail), then recovers.
`<buffer>/<video_id>/FAULT_EXPIRE` (empty) makes the next playlist fetch fail like an expired manifest
(HTTP 403), forcing a yt-dlp re-resolve.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import statistics
import time
from pathlib import Path

from .config import Settings
from .ingest.chat import LiveChatSource
from .ingest.hls import LiveHlsSource
from .ingest.kick_hls import KickHlsSource
from .ingest.twitch_hls import TwitchHlsSource
from .kick import KickLive, channel_live as kick_channel_live, kick_slug
from .twitch import TwitchLive, channel_live as twitch_channel_live, twitch_login
from .ingest.ringbuffer import Segment
from .logs import event
from .pipeline import StreamSession
from .youtube import BotCheckError, channel_live_video, ydl_opts

log = logging.getLogger(__name__)
STATUS_EVERY_S = 300.0
RSS_EVERY_S = 60.0
KICK_RESTART_AFTER_S = 300.0  # also used for Twitch: its API can report a stream live briefly after it ended


def _rss_mb() -> float:
    import psutil

    return round(psutil.Process(os.getpid()).memory_info().rss / 2**20, 1)


def _dir_mb(p: Path) -> float:
    try:
        return round(sum(f.stat().st_size for f in p.iterdir() if f.is_file()) / 2**20, 1)
    except OSError:
        return 0.0


def _pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))], 1)


class _FaultMixin:
    """File-triggered simulated network drop / playlist expiry (A2 test), for any HLS source."""

    fault_until: float = 0.0

    def _check_fault(self) -> None:
        fe = self.dir / "FAULT_EXPIRE"
        if fe.exists():
            fe.unlink(missing_ok=True)
            event(log, "FAULT: simulating playlist expiry (HTTP 403)", console=True, level=logging.WARNING)
            from .ingest.hls import _Expired

            raise _Expired("HTTP 403 (simulated FAULT_EXPIRE)")
        f = self.dir / "FAULT_DROP"
        if f.exists():
            try:
                secs = float(f.read_text().strip() or "60")
            except ValueError:
                secs = 60.0
            f.unlink(missing_ok=True)
            self.fault_until = time.time() + secs
            event(log, f"FAULT: simulating a {secs:.0f}s network drop", console=True, level=logging.WARNING)
        if time.time() < self.fault_until:
            import httpx

            raise httpx.ConnectError("simulated network drop (FAULT_DROP)")

    async def _fetch_playlist(self, client, audio: bool = False):
        self._check_fault()
        return await super()._fetch_playlist(client, audio)


class _FaultyHls(_FaultMixin, LiveHlsSource):
    pass


class _FaultyKickHls(_FaultMixin, KickHlsSource):
    pass


class _FaultyTwitchHls(_FaultMixin, TwitchHlsSource):
    pass


def _kick_link(live: KickLive, uuid_box: list):
    """Sidecar `stream_url_at_t` for a Kick session: the VOD at the clip's offset once its uuid is known,
    else the channel page."""
    from .kick import vod_url

    def link(rec: dict) -> str:
        t = None
        if live.start_utc and rec.get("final_start_utc"):
            t = max(0, int(rec["final_start_utc"] - live.start_utc))
        return vod_url(live.slug, uuid_box[0], t)

    return link


def _twitch_link(live: TwitchLive):
    """Sidecar `stream_url_at_t` for a Twitch session: the archive VOD at the clip's offset (VOD offset 0 =
    its recordedAt), else the channel page when the channel doesn't save VODs."""
    from .twitch import vod_url

    def link(rec: dict) -> str:
        t = None
        base = live.vod_start_utc or live.start_utc
        if base and rec.get("final_start_utc"):
            t = max(0, int(rec["final_start_utc"] - base))
        return vod_url(live.vod_id, t, live.login)

    return link


class LiveSession:
    def __init__(self, s: Settings, video_id: str, channel: str, title: str, judge: bool = True,
                 max_s: float | None = None, shared=None, kick: KickLive | None = None,
                 twitch: TwitchLive | None = None):
        from .config import settings_for

        # this stream's settings: its channel's clip method (by title) and overrides (docs/clip-methods.md)
        try:
            self.s = settings_for(s, f"kick:{kick.slug}" if kick else f"twitch:{twitch.login}" if twitch else channel,
                                  title)
        except Exception as e:  # noqa: BLE001 — a bad channel_settings entry must not stop the stream
            event(log, f"{channel}: clip method settings failed ({e}); using moment", console=True,
                  level=logging.ERROR)
            self.s = s
        s = self.s
        self.kick = kick
        self.twitch = twitch
        self.label = f"kick:{kick.slug}" if kick else f"twitch:{twitch.login}" if twitch else channel
        self.shared = shared
        self.judge = judge
        self.max_s = max_s
        self.video_id = video_id
        self.channel = channel
        self.title = title
        self.buffer_dir = s.resolve(s.buffer.dir) / video_id
        self.stop = asyncio.Event()
        self.rss_history: list[tuple[float, float]] = []

    async def run(self) -> dict:
        s = self.s
        ck = s.ingest.cookies_file
        ck = s.resolve(ck) if ck else None
        if self.buffer_dir.exists():
            shutil.rmtree(self.buffer_dir, ignore_errors=True)  # stale segments from a crashed session
        hls_kw = dict(proxy=s.ingest.proxy, max_height=s.ingest.max_height, give_up_s=s.watch.session_end_grace_s,
                      backoff=(s.ingest.backoff_min_s, s.ingest.backoff_max_s))
        kl, tl = self.kick, self.twitch
        if kl:
            hls = _FaultyKickHls(kl.slug, kl.livestream_id, self.buffer_dir, **hls_kw)
        elif tl:
            hls = _FaultyTwitchHls(tl.login, tl.stream_id, self.buffer_dir, **hls_kw)
        else:
            hls = _FaultyHls(self.video_id, self.buffer_dir, cookies=ck, **hls_kw)
        # content time trails wall time by the ingest latency (~5–20s); start the warmup clock there
        sess = StreamSession(s, video_id=self.video_id, channel=self.channel, title=self.title, mode="live",
                             buffer_dir=self.buffer_dir, out_root=s.resolve(s.output_dir),
                             session_start_utc=time.time() - 10, judge=self.judge, render=self.judge)
        sess.rss_history = self.rss_history  # type: ignore[attr-defined]
        sess.shared = self.shared  # type: ignore[attr-defined]
        uuid_box: list = [None]
        if kl:
            sess.platform = "kick"  # type: ignore[attr-defined]
            sess.stream_link = _kick_link(kl, uuid_box)  # type: ignore[attr-defined]
        elif tl:
            sess.platform = "twitch"  # type: ignore[attr-defined]
            sess.stream_link = _twitch_link(tl)  # type: ignore[attr-defined]
        from .detect.session import attach_detection

        det = attach_detection(sess, replay=False, ingest_latency_s=5.0)
        runner = sess.runner  # type: ignore[attr-defined]
        if kl:
            from .ingest.chat_kick import KickChatSource

            chat = KickChatSource(kl.slug, kl.channel_id, kl.chatroom_id, s.ingest.proxy,
                                  s.ingest.backoff_min_s, s.ingest.backoff_max_s)
        elif tl:
            from .ingest.chat_twitch import TwitchChatSource

            chat = TwitchChatSource(tl.login, s.ingest.proxy, s.ingest.backoff_min_s, s.ingest.backoff_max_s)
        else:
            chat = LiveChatSource(self.video_id, ck, s.ingest.proxy, s.ingest.backoff_min_s, s.ingest.backoff_max_s)
        stats: dict = {"started_wall": time.time()}
        hls_stop_reason: list[str | None] = [None]
        event(log, f"session start {self.label} {self.video_id} \"{self.title}\" (clip method: {s.method})", console=True)

        async def kick_vod_uuid() -> None:  # the VOD id shows up in the channel's video list while live
            from .kick import live_video_uuid

            for _ in range(10):
                u = await asyncio.get_running_loop().run_in_executor(
                    None, live_video_uuid, kl.slug, kl.livestream_id, s.ingest.proxy)
                if u:
                    uuid_box[0] = u
                    return
                await _wait(self.stop, 120)

        async def on_segment(seg: Segment, pcm) -> None:
            sess.on_segment(seg)
            if pcm is not None and len(pcm):
                sess.audio.add_pcm(seg.pdt_utc, pcm)

        async def chat_pump() -> None:
            async for ev in chat.events():
                sess.on_chat(ev)

        async def ticker() -> None:
            last_t: int | None = None
            next_status = time.time() + 60
            next_rss = time.time()
            while not self.stop.is_set():
                head = hls.head_utc
                if head is not None:
                    if last_t is None:
                        last_t = math.floor(head) - 1
                    p50 = hls.stats.latency_p50()
                    if p50 is not None:
                        det.ingest_latency_s = p50
                    sess.chat_available = chat.connected or (time.time() - chat.last_ok) < s.ingest.chat_unavailable_after_s
                    while last_t < math.floor(head):
                        last_t += 1
                        cands = sess.tick(float(last_t))
                        await runner.on_tick(float(last_t), cands)
                now = time.time()
                if self.max_s and now - stats["started_wall"] >= self.max_s:
                    event(log, f"--minutes limit reached ({self.max_s / 60:.0f} min): stopping", console=True)
                    hls_stop_reason[0] = "time limit"
                    self.stop.set()
                if now >= next_rss:
                    self.rss_history.append((round(now), _rss_mb()))
                    next_rss = now + RSS_EVERY_S
                if now >= next_status:
                    self._status(sess, hls, chat, det, runner)
                    next_status = now + STATUS_EVERY_S
                await asyncio.sleep(0.5)

        await runner.start()
        tasks = [asyncio.create_task(chat_pump(), name="chat"), asyncio.create_task(ticker(), name="ticker")]
        if kl:
            tasks.append(asyncio.create_task(kick_vod_uuid(), name="kick-vod"))
        reason = "cancelled"
        try:
            reason = await hls.run(on_segment, self.stop)
            if hls_stop_reason[0]:
                reason = hls_stop_reason[0]
        finally:
            self.stop.set()
            chat.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if reason == "cancelled":  # Ctrl+C / shutdown: don't wait for in-flight clips
                await runner.cancel()
            else:  # stream ended: let queued clips finish (buffer is still on disk)
                try:
                    await asyncio.wait_for(runner.drain(), timeout=600)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    await runner.cancel()
            stats.update(self._final_stats(sess, hls, chat, det, runner, reason))
            sess.finalize(stats)  # type: ignore[attr-defined]
            shutil.rmtree(self.buffer_dir, ignore_errors=True)
            event(log, f"session end {self.label} {self.video_id}: {reason} " + json.dumps(
                {k: stats[k] for k in ("hours", "candidates", "accepted", "latency_p50_s", "latency_p95_s",
                                       "rss_max_mb") if k in stats}), console=True)
        return stats

    def _status(self, sess, hls, chat, det, runner) -> None:
        t = runner.totals
        event(log, f"[{self.label.lstrip('@')}] status: ingest lat {hls.stats.latency_p50()}s, lag {det.lag.lag_s:.1f}s, "
                   f"chat {'on' if sess.chat_available else 'OFF'} ({chat.n_events} msgs), cands {len(det.candidates)}, "
                   f"accepted {t['accepted']}, rejected {t['rejected']}, deferred {t['deferred']}, "
                   f"gaps {len(hls.stats.gaps)}, buffer {_dir_mb(self.buffer_dir)} MB, RSS {_rss_mb()} MB",
              console=True)

    def _final_stats(self, sess, hls, chat, det, runner, reason: str) -> dict:
        lat = [r["latency"]["total_from_peak_s"] for r in runner.records
               if r.get("status") == "accepted" and (r.get("latency") or {}).get("total_from_peak_s") is not None]
        rss = [m for _, m in self.rss_history]
        hours = (time.time() - sess.session_start_utc) / 3600
        return {"end_reason": reason, "hours": round(hours, 3), "hls": hls.stats.to_dict(), "hls_format": hls.format_desc,
                "chat": {"backend": chat.backend, "events": chat.n_events, "reconnects": chat.reconnects,
                         **({"backfilled": chat.backfilled} if hasattr(chat, "backfilled") else {})},
                **({"platform": "kick", "kick": {"slug": self.kick.slug, "livestream_id": self.kick.livestream_id,
                                                "channel_id": self.kick.channel_id}} if self.kick else {}),
                **({"platform": "twitch", "twitch": {"login": self.twitch.login, "stream_id": self.twitch.stream_id,
                                                    "vod_id": self.twitch.vod_id,
                                                    "ad_breaks": getattr(hls, "ad_breaks", 0)}} if self.twitch else {}),
                **det.summary(), "accepted": runner.totals["accepted"],
                "latency_from_peak_s": lat, "latency_p50_s": _pct(lat, 0.5), "latency_p95_s": _pct(lat, 0.95),
                "rss_max_mb": max(rss) if rss else None,
                "rss_median_mb": round(statistics.median(rss), 1) if rss else None}


async def _run_guarded(sess: LiveSession) -> None:
    """One session; a crash is logged and does not take the other sessions down."""
    try:
        await sess.run()
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("session %s crashed", sess.video_id)
        event(log, f"session {sess.video_id} crashed: {type(e).__name__}: {e}", console=True, level=logging.ERROR)


class Watcher:
    def __init__(self, s: Settings):
        from .clip.worker import SharedResources

        self.s = s
        self.sessions: dict[str, asyncio.Task] = {}
        self.stop = asyncio.Event()
        self.shared = SharedResources(s)
        self._kick_ids: dict[str, int] = {}  # kick:<slug> → livestream id of its current/last session
        self._twitch_ids: dict[str, str] = {}  # twitch:<login> → stream id of its current/last session
        self._botchecks: dict[str, int] = {}  # @handle → YouTube bot-checks in a row
        self._yt_vids: dict[str, str] = {}  # @handle → video id of its current/last session
        self._yt_started: dict[str, float] = {}  # video id → when its last session started
        self._yt_unverified_runs: dict[str, int] = {}  # video id → sessions started on a bot-checked live check

    async def poll_channel(self, handle: str) -> None:
        slug = kick_slug(handle)
        if slug:
            return await self.poll_kick(slug)
        login = twitch_login(handle)
        if login:
            return await self.poll_twitch(login)
        return await self.poll_youtube(handle)

    def _start(self, key: str, sess: "LiveSession") -> None:
        self.sessions[key] = asyncio.create_task(_run_guarded(sess), name=f"session-{sess.video_id}")
        n = sum(1 for x in self.sessions.values() if not x.done())
        event(log, f"live sessions running: {n}", console=True)

    async def poll_kick(self, slug: str) -> None:
        """Kick channel API poll. Keyed by channel: while a session for this slug runs (even across a
        restart that gave the stream a new livestream id), no second one is started."""
        s = self.s
        loop = asyncio.get_running_loop()
        key = f"kick:{slug}"
        ended: tuple[int, float] | None = None  # (livestream id, wall) of the last session that ended
        while not self.stop.is_set():
            t = self.sessions.get(key)
            if t is not None and t.done() and ended is None:
                ended = (self._kick_ids[key], time.time())
            if t is None or t.done():
                try:
                    live = await loop.run_in_executor(None, kick_channel_live, slug, s.ingest.proxy)
                except Exception as e:  # noqa: BLE001
                    event(log, f"{key}: live check failed: {type(e).__name__}: {str(e)[:200]}", level=logging.WARNING)
                    live = None
                # the channel API can report a stream live for a while after it ended: don't restart the
                # same livestream right away (a new livestream id, or KICK_RESTART_AFTER_S later, is fine)
                if live and ended and live.livestream_id == ended[0] and time.time() - ended[1] < KICK_RESTART_AFTER_S:
                    live = None
                if live:
                    event(log, f"{key} is LIVE: {live.video_id} \"{live.title}\" ({live.viewers} viewers)", console=True)
                    self._kick_ids[key] = live.livestream_id
                    ended = None
                    self._start(key, LiveSession(s, live.video_id, slug, live.title, shared=self.shared, kick=live))
            await _wait(self.stop, s.watch.poll_s)

    async def poll_twitch(self, login: str) -> None:
        """Twitch GQL poll, keyed by channel like poll_kick (one session per channel at a time)."""
        s = self.s
        loop = asyncio.get_running_loop()
        key = f"twitch:{login}"
        ended: tuple[str, float] | None = None  # (stream id, wall) of the last session that ended
        while not self.stop.is_set():
            t = self.sessions.get(key)
            if t is not None and t.done() and ended is None:
                ended = (self._twitch_ids[key], time.time())
            if t is None or t.done():
                try:
                    live = await loop.run_in_executor(None, twitch_channel_live, login, s.ingest.proxy)
                except Exception as e:  # noqa: BLE001
                    event(log, f"{key}: live check failed: {type(e).__name__}: {str(e)[:200]}", level=logging.WARNING)
                    live = None
                if live and ended and live.stream_id == ended[0] and time.time() - ended[1] < KICK_RESTART_AFTER_S:
                    live = None
                if live:
                    event(log, f"{key} is LIVE: {live.video_id} \"{live.title}\" ({live.viewers} viewers)", console=True)
                    self._twitch_ids[key] = live.stream_id
                    ended = None
                    self._start(key, LiveSession(s, live.video_id, login, live.title, shared=self.shared, twitch=live))
            await _wait(self.stop, s.watch.poll_s)

    async def poll_youtube(self, handle: str) -> None:
        s = self.s
        ck = s.resolve(s.ingest.cookies_file) if s.ingest.cookies_file else None
        opts = ydl_opts(ck, s.ingest.proxy)
        loop = asyncio.get_running_loop()
        while not self.stop.is_set():
            cur = self.sessions.get(self._yt_vids.get(handle, ""))
            if cur is not None and not cur.done():
                # Its stream is being clipped: don't ask YouTube again until the session ends. Every extra
                # request raises the odds of the bot-check, which would also block the session's re-resolves.
                await _wait(self.stop, s.watch.poll_s)
                continue
            try:
                r = await loop.run_in_executor(None, channel_live_video, handle, opts)
            except BotCheckError:
                # Often intermittent (one request passes, the next is checked): retry at the normal pace and
                # only shout about it once it has lasted a while.
                self._botchecks[handle] = self._botchecks.get(handle, 0) + 1
                n = self._botchecks[handle]
                event(log, f"{handle}: YouTube bot-check #{n}"
                           + (f". Export cookies to {s.ingest.cookies_file} (see README)" if n >= 10 else "")
                           + " — retrying in 60s", console=n in (1, 10) or n % 30 == 0,
                      level=logging.ERROR if n >= 10 else logging.INFO)
                await _wait(self.stop, 60)
                continue
            except Exception as e:  # noqa: BLE001
                event(log, f"{handle}: live check failed: {type(e).__name__}: {str(e)[:200]}", level=logging.WARNING)
                r = None
            self._botchecks.pop(handle, None)
            if r:
                vid, info = r
                t = self.sessions.get(vid)
                if not info.get("_unverified"):
                    self._yt_unverified_runs.pop(vid, None)
                # Unverified (bot-checked) restarts back off 5, 10, 20, 30 min: each attempt is more requests,
                # which keeps the bot-check going.
                n = self._yt_unverified_runs.get(vid, 0)
                hold = min(300.0 * 2 ** max(n - 1, 0), 1800.0)
                # counted from the session's start, which spends up to session_end_grace_s retrying the bot-check
                recent = time.time() - self._yt_started.get(vid, 0.0) < hold + s.watch.session_end_grace_s
                if info.get("_unverified") and t is not None and recent:
                    pass  # unverified id whose session just ended: wait, or for a verified check
                elif t is None or t.done():
                    title = info.get("title") or info.get("fulltitle") or ""
                    event(log, f"{handle} is LIVE: {vid} \"{title}\""
                               + (" (unverified: YouTube bot-check)" if info.get("_unverified") else ""), console=True)
                    self._yt_vids[handle] = vid
                    self._yt_started[vid] = time.time()
                    if info.get("_unverified"):
                        self._yt_unverified_runs[vid] = n + 1
                    self._start(vid, LiveSession(s, vid, handle, title, shared=self.shared))
            await _wait(self.stop, s.watch.poll_s)

    async def prune_cache(self) -> None:
        """Hourly: delete replayed VODs past cache_retention_days (replays run in other processes)."""
        from .pipeline import _prune_cache

        while not self.stop.is_set():
            await asyncio.get_running_loop().run_in_executor(None, _prune_cache, self.s)
            await _wait(self.stop, 3600.0)

    async def run(self) -> None:
        chans = self.s.channels
        if not chans:
            raise SystemExit("no channels configured (clipbot.yaml: channels: [...])")
        event(log, f"watching {', '.join(chans)} every {self.s.watch.poll_s:.0f}s (Ctrl+C to stop)", console=True)
        pollers = [asyncio.create_task(self.poll_channel(h), name=f"poll-{h}") for h in chans]
        pollers.append(asyncio.create_task(self.prune_cache(), name="cache-prune"))
        try:
            await asyncio.gather(*pollers)
        finally:
            self.stop.set()
            for p in pollers:
                p.cancel()
            live = [t for t in self.sessions.values() if not t.done()]
            for t in live:
                t.cancel()
            await asyncio.gather(*pollers, *live, return_exceptions=True)
            self.shared.close()


async def _wait(stop: asyncio.Event, s: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=s)
    except asyncio.TimeoutError:
        pass


def run_watch(s: Settings, video: str | None = None, judge: bool = True, minutes: float | None = None) -> int:
    """Watch the configured channels; with `video`, run a single session on that live video id/URL
    (YouTube), Kick channel URL / `kick:<slug>`, or Twitch channel URL / `twitch:<login>`."""
    max_s = minutes * 60 if minutes else None
    try:
        slug = kick_slug(video) if video else None
        login = twitch_login(video) if video and not slug else None
        if login:
            tw = twitch_channel_live(login, s.ingest.proxy)
            if tw is None:
                event(log, f"twitch:{login} is not live right now", console=True, level=logging.ERROR)
                return 1
            asyncio.run(LiveSession(s, tw.video_id, login, tw.title, judge=judge, max_s=max_s, twitch=tw).run())
        elif slug:
            live = kick_channel_live(slug, s.ingest.proxy)
            if live is None:
                event(log, f"kick:{slug} is not live right now", console=True, level=logging.ERROR)
                return 1
            asyncio.run(LiveSession(s, live.video_id, slug, live.title, judge=judge, max_s=max_s, kick=live).run())
        elif video:
            from .ingest.vod import parse_video_id
            from .youtube import extract

            vid = parse_video_id(video) or video
            ck = s.resolve(s.ingest.cookies_file) if s.ingest.cookies_file else None
            info = extract(f"https://www.youtube.com/watch?v={vid}", ydl_opts(ck, s.ingest.proxy), process=False)
            handle = info.get("uploader_id") or info.get("channel") or "@unknown"
            asyncio.run(LiveSession(s, vid, handle if handle.startswith("@") else "@" + handle,
                                    info.get("title") or "", judge=judge,
                                    max_s=max_s).run())
        else:
            asyncio.run(Watcher(s).run())
    except KeyboardInterrupt:
        event(log, "stopped (Ctrl+C); in-flight clips cancelled, run.json written", console=True)
    return 0
