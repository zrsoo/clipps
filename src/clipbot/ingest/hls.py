"""LiveHlsSource (SPEC §4.2): YouTube live HLS → RingBuffer segments + audio RMS, keyed by content UTC.

- Resolve via yt-dlp: muxed 301 (1080p60) / 96 (1080p30) if offered; otherwise (current YouTube) the best
  video-only HLS <= max_height + the best audio-only HLS (234/233). Split playlists share media sequence,
  PDT and durations; each sequence's video .ts + ADTS audio are stream-copied into one .ts, with a
  PDT-derived output timestamp offset so concatenated cuts have continuous timestamps.
- Poll every target_duration/2; download new segments to buffer/<video_id>/<seq>.ts with
  {seq, pdt_utc (EXT-X-PROGRAM-DATE-TIME), duration, path, fetched_at}. Missing PDT → last PDT + durations.
- 403/404/410 or manifest expiry → re-resolve via yt-dlp; network errors → exponential backoff 2→60s.
  Gaps are logged; `give_up_s` (default 300) of continuous failure ends the session.
- EXT-X-ENDLIST, or yt-dlp reporting the stream not live any more → ended.
- Ingest latency = fetched_at − pdt_utc (median exported to the lag calibrator).
"""
from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import httpx
import m3u8

from ..features.audio import decode_pcm
from ..logs import event
from ..youtube import BotCheckError, NotLiveError, extract, ydl_opts
from .ringbuffer import Segment

log = logging.getLogger(__name__)
PREFERRED_FORMATS = ("301", "96")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


class StreamEnded(Exception):
    pass


def pick_hls_formats(formats: list[dict], max_height: int = 1080) -> tuple[dict | None, dict | None]:
    """(video-or-muxed format, separate audio format or None)."""
    hls = [f for f in formats if str(f.get("protocol", "")).startswith("m3u8") and f.get("url")]
    by_id = {str(f.get("format_id")): f for f in hls}
    for fid in PREFERRED_FORMATS:
        if fid in by_id:
            return by_id[fid], None
    def key(f):
        return (f.get("height") or 0), (f.get("fps") or 0), (f.get("tbr") or 0)
    has_v = [f for f in hls if f.get("vcodec") not in (None, "none") and (f.get("height") or 0) <= max_height]
    muxed = [f for f in has_v if f.get("acodec") not in (None, "none")]
    vonly = [f for f in has_v if f.get("acodec") in (None, "none")]
    aonly = [f for f in hls if f.get("vcodec") in (None, "none") and f not in has_v]
    if muxed and (not vonly or key(max(muxed, key=key)) >= key(max(vonly, key=key))):
        return max(muxed, key=key), None
    if not vonly:
        return None, None
    a = by_id.get("234") or by_id.get("233") or (max(aonly, key=lambda f: f.get("tbr") or 0) if aonly else None)
    return max(vonly, key=key), a


def pick_variant(master: m3u8.M3U8, max_height: int = 1080):
    """Best variant of a master playlist with height <= max_height (by height, fps, bandwidth); the
    smallest one if all are taller. Audio-only variants (no resolution) are ignored when video exists."""
    def h(p):
        return (p.stream_info.resolution or (0, 0))[1]

    def key(p):
        si = p.stream_info
        return h(p), float(getattr(si, "frame_rate", None) or 0), si.bandwidth or 0

    vs = [p for p in master.playlists if h(p) > 0] or list(master.playlists)
    if not vs:
        return None
    fit = [p for p in vs if h(p) <= max_height]
    return max(fit, key=key) if fit else min(vs, key=key)


def variant_desc(p) -> str:
    fps = getattr(p.stream_info, "frame_rate", None)
    return f"{(p.stream_info.resolution or (0, 0))[1]}p{int(fps) if fps else ''}"


@dataclass
class HlsStats:
    segments: int = 0
    bytes: int = 0
    resolves: int = 0
    playlist_errors: int = 0
    segment_errors: int = 0
    skipped_segments: int = 0  # deliberately not stored (e.g. Twitch stitched ads)
    skipped_s: float = 0.0
    gaps: list[dict] = field(default_factory=list)  # {after_seq, missing_s, at_utc}
    latencies: deque = field(default_factory=lambda: deque(maxlen=300))

    def latency_p50(self) -> float | None:
        return round(statistics.median(self.latencies), 2) if self.latencies else None

    def to_dict(self) -> dict:
        lat = sorted(self.latencies)
        p95 = lat[int(0.95 * (len(lat) - 1))] if lat else None
        return {"segments": self.segments, "mb": round(self.bytes / 1e6, 1), "resolves": self.resolves,
                "playlist_errors": self.playlist_errors, "segment_errors": self.segment_errors,
                "skipped_segments": self.skipped_segments, "skipped_s": round(self.skipped_s, 1),
                "gaps": self.gaps[-50:], "n_gaps": len(self.gaps), "ingest_latency_p50_s": self.latency_p50(),
                "ingest_latency_p95_s": round(p95, 2) if p95 is not None else None}


class LiveHlsSource:
    def __init__(self, video_id: str, buffer_dir: Path, *, cookies: Path | None = None, proxy: str | None = None,
                 max_height: int = 1080, start_back_s: float = 20.0, give_up_s: float = 300.0,
                 backoff: tuple[float, float] = (2.0, 60.0)):
        self.video_id = video_id
        self.dir = buffer_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cookies = cookies
        self.proxy = proxy
        self.max_height = max_height
        self.start_back_s = start_back_s
        self.give_up_s = give_up_s
        self.backoff = backoff
        self.url: str | None = None
        self.audio_url: str | None = None
        self.ts_base: float | None = None  # first PDT → output timestamp 0
        self.format_desc = ""
        self.last_seq: int | None = None
        self.last_end_utc: float | None = None  # pdt + duration of the last stored segment
        self.head_utc: float | None = None
        self.target_duration = 2.0
        self.stats = HlsStats()
        self.ended_reason: str | None = None
        self.variant_desc = ""
        self.seq_offset = 0  # added to playlist media sequence numbers after a sequence reset

    # ------------------------------------------------------------------ resolve
    def resolve(self) -> str:
        info = extract(f"https://www.youtube.com/watch?v={self.video_id}", ydl_opts(self.cookies, self.proxy))
        if info.get("live_status") not in ("is_live", "post_live", None):
            raise StreamEnded(f"live_status={info.get('live_status')}")
        formats = info.get("formats") or []
        avoid = getattr(self, "avoid_formats", set())
        if avoid:  # an audio playlist that stopped advancing: another audio track, or a muxed format
            formats = [x for x in formats if str(x.get("format_id")) not in avoid]
        f, a = pick_hls_formats(formats, self.max_height)
        if avoid and f is not None and a is None and f.get("acodec") in (None, "none"):
            muxed = [x for x in formats if str(x.get("protocol", "")).startswith("m3u8") and x.get("url")
                     and x.get("vcodec") not in (None, "none") and x.get("acodec") not in (None, "none")]
            if muxed:  # no other audio track: a muxed format of any height beats video without sound
                f = max(muxed, key=lambda x: ((x.get("height") or 0) <= self.max_height, x.get("height") or 0))
        self.audio_fid = str(a.get("format_id")) if a else None
        self._landed_wall = time.time()
        if not f:
            raise StreamEnded("no HLS format (stream over or not live)")
        self.url = f["url"]
        self.audio_url = a["url"] if a else None
        self.format_desc = f"{f.get('format_id')} {f.get('height')}p{int(f.get('fps') or 0)}" + \
            (f" + audio {a.get('format_id')}" if a else " (muxed)")
        self.stats.resolves += 1
        return self.url

    async def _resolve_async(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.resolve)
        event(log, f"live HLS {self.video_id}: {self.format_desc} (resolve #{self.stats.resolves})",
              console=self.stats.resolves == 1)

    # ------------------------------------------------------------------ main loop
    async def run(self, on_segment: Callable[[Segment, "object"], Awaitable[None] | None],
                  stop: asyncio.Event) -> str:
        """Feeds on_segment(seg, pcm) until the stream ends, stop is set, or give_up_s of failure.
        Returns the end reason."""
        fail_since: float | None = None
        delay = self.backoff[0]
        async with httpx.AsyncClient(headers={"User-Agent": UA}, proxy=self.proxy, timeout=20,
                                     follow_redirects=True) as client:
            while not stop.is_set():
                try:
                    if self.url is None:
                        await self._resolve_async()
                    pl = await self._fetch_playlist(client)
                    apl = await self._fetch_playlist(client, audio=True) if self.audio_url else None
                    n_new = await self._ingest(client, pl, apl, on_segment)
                    fail_since, delay = None, self.backoff[0]
                    if pl.is_endlist:
                        self.ended_reason = "endlist"
                        return self.ended_reason
                    wait = max(0.5, self.target_duration / 2) if n_new == 0 else 0.25
                    await _wait(stop, wait)
                    continue
                except StreamEnded as e:
                    self.ended_reason = f"ended: {e}"
                    return self.ended_reason
                except NotLiveError as e:
                    self.ended_reason = f"not live: {e}"
                    return self.ended_reason
                except _Expired as e:
                    self.stats.playlist_errors += 1
                    event(log, f"live HLS {self.video_id}: playlist {e} → re-resolve", level=logging.WARNING)
                    self.url = None
                except BotCheckError as e:  # YouTube asks for this intermittently: retry, give up like any failure
                    self.stats.playlist_errors += 1
                    event(log, f"live HLS {self.video_id}: YouTube bot-check (retry in {delay:.0f}s)",
                          level=logging.WARNING)
                    self.url = None
                    if fail_since and time.time() - fail_since > self.give_up_s:
                        raise BotCheckError(str(e)) from e
                except Exception as e:  # noqa: BLE001  network, parse, yt-dlp hiccups
                    self.stats.playlist_errors += 1
                    event(log, f"live HLS {self.video_id}: {type(e).__name__}: {str(e)[:200]} "
                               f"(retry in {delay:.0f}s)", level=logging.WARNING)
                    if not isinstance(e, httpx.TransportError):
                        self.url = None  # unknown failure: re-resolve on the next attempt
                fail_since = fail_since or time.time()
                if time.time() - fail_since > self.give_up_s:
                    self.ended_reason = f"gave up after {self.give_up_s:.0f}s of failures"
                    return self.ended_reason
                await _wait(stop, delay)
                delay = min(delay * 2, self.backoff[1])
        self.ended_reason = self.ended_reason or "stopped"
        return self.ended_reason

    async def _fetch_playlist(self, client: httpx.AsyncClient, audio: bool = False) -> m3u8.M3U8:
        url = self.audio_url if audio else self.url
        r = await client.get(url)
        if r.status_code in (403, 404, 410):
            raise _Expired(f"HTTP {r.status_code}")
        r.raise_for_status()
        pl = m3u8.loads(r.text, uri=url)
        if pl.is_variant and not audio:  # master playlist: take the best variant <= max_height
            v = pick_variant(pl, self.max_height)
            if v is None:
                raise StreamEnded("master playlist has no video variants")
            self.url = v.absolute_uri
            self.variant_desc = variant_desc(v)
            return await self._fetch_playlist(client)
        if pl.target_duration:
            self.target_duration = float(pl.target_duration)
        return pl

    async def _ingest(self, client: httpx.AsyncClient, pl: m3u8.M3U8, apl: m3u8.M3U8 | None, on_segment) -> int:
        seq0 = (pl.media_sequence or 0) + self.seq_offset
        if self.last_seq is not None and pl.segments and seq0 + len(pl.segments) - 1 < self.last_seq - 5:
            # media sequence jumped backwards (broadcaster reconnected → new IVS/HLS session): renumber so
            # the new segments continue after the old ones instead of being skipped as already seen
            shift = self.last_seq + 1 - seq0
            self.seq_offset += shift
            seq0 += shift
            event(log, f"live HLS {self.video_id}: media sequence reset (stream restarted); "
                       f"renumbering by +{shift}", console=True, level=logging.WARNING)
        amap = {(apl.media_sequence or 0) + self.seq_offset + i: sg for i, sg in enumerate(apl.segments)} if apl else None
        segs = list(enumerate(pl.segments))
        if self.last_seq is None:  # join near the live edge
            tail, acc = [], 0.0
            for i, sg in reversed(segs):
                tail.append((i, sg))
                acc += float(sg.duration or 0)
                if acc >= self.start_back_s:
                    break
            segs = list(reversed(tail))
        n = 0
        prev_pdt_end: float | None = None
        for i, sg in segs:
            seq = seq0 + i
            dur = float(sg.duration or self.target_duration)
            pdt = sg.current_program_date_time or sg.program_date_time
            pdt_utc = pdt.timestamp() if pdt else None
            if self.last_seq is not None and seq <= self.last_seq:
                continue
            if pdt_utc is None:  # derive from previous PDT + cumulative durations
                base = prev_pdt_end if prev_pdt_end is not None else self.last_end_utc
                pdt_utc = base if base is not None else time.time() - dur
            if self.last_seq is not None and seq > self.last_seq + 1 and self.last_end_utc is not None:
                miss = pdt_utc - self.last_end_utc
                self.stats.gaps.append({"after_seq": self.last_seq, "missing_segments": seq - self.last_seq - 1,
                                        "missing_s": round(miss, 2), "at_utc": pdt_utc})
                event(log, f"live HLS {self.video_id}: gap of {seq - self.last_seq - 1} segments "
                           f"({miss:.1f}s) after seq {self.last_seq}", console=True, level=logging.WARNING)
            if amap is not None and seq not in amap:
                self._audio_behind = (seq, max(amap) if amap else None)
                break  # audio playlist not there yet: next poll
            if self._skip_segment(sg):  # not content (ad): consumed without a network gap; the ring buffer
                self.stats.skipped_segments += 1  # sees the PDT jump to the next stored segment
                self.stats.skipped_s += dur
                self.last_seq = seq
                self._landed_wall = time.time()
                continue
            data = await self._download(client, sg.absolute_uri)
            adata = await self._download(client, amap[seq].absolute_uri) if amap is not None and data else None
            if data is None or (amap is not None and adata is None):
                self.stats.segment_errors += 1
                continue  # skip; recorded as a gap when the next one lands
            if self.ts_base is None:
                self.ts_base = pdt_utc
            path = self.dir / f"{seq}.ts"
            if adata is None:
                if not await self._store(client, sg, data, pdt_utc, path):
                    self.stats.segment_errors += 1
                    continue
            else:
                ok = await asyncio.get_running_loop().run_in_executor(
                    None, _mux, self.dir, seq, data, adata, pdt_utc - self.ts_base, path)
                if not ok:
                    self.stats.segment_errors += 1
                    continue
                data = data + adata
            fetched = time.time()
            seg = Segment(seq, pdt_utc, dur, path, fetched)
            self.stats.segments += 1
            self.stats.bytes += len(data)
            self.stats.latencies.append(fetched - pdt_utc)
            self.last_seq = seq
            self._landed_wall = fetched
            self._audio_behind = None
            self.last_end_utc = pdt_utc + dur
            self.head_utc = self.last_end_utc
            prev_pdt_end = self.last_end_utc
            pcm = await asyncio.get_running_loop().run_in_executor(None, _decode, path)
            res = on_segment(seg, pcm)
            if asyncio.iscoroutine(res):
                await res
            n += 1
        self._check_stuck(seq0 + len(pl.segments) - 1 if pl.segments else None, n)
        return n

    STUCK_S = 30.0  # the playlist moves on but no segment lands for this long: re-resolve

    def _check_stuck(self, newest_seq: int | None, landed: int) -> None:
        """The video playlist keeps advancing while nothing lands: every segment fails (YouTube answering the
        old segment URLs with 403) or the separate audio playlist stopped advancing (seen 2026-12-07: video
        went on, audio 234 stayed at one sequence). Re-resolve for fresh URLs; if the audio was behind, avoid
        that audio format from now on (another audio track, or a muxed format)."""
        now = time.time()
        if landed or newest_seq is None or (self.last_seq is not None and newest_seq <= self.last_seq + 2):
            return
        since = getattr(self, "_landed_wall", None)
        if since is None:
            self._landed_wall = now
            return
        if now - since <= self.STUCK_S:
            return
        self._landed_wall = now
        behind = getattr(self, "_audio_behind", None)
        why = f"no segment landed for {self.STUCK_S:.0f}s (video at seq {newest_seq}, last stored {self.last_seq}"
        if behind and getattr(self, "audio_fid", None):
            self.avoid_formats = getattr(self, "avoid_formats", set()) | {self.audio_fid}
            why += f"; audio {self.audio_fid} stuck at seq {behind[1]}, avoiding it"
        event(log, f"live HLS {self.video_id}: {why})", console=True, level=logging.WARNING)
        raise _Expired(why + ")")

    def _skip_segment(self, sg) -> bool:
        """True for playlist segments that are not stream content (subclasses: ads)."""
        return False

    async def _store(self, client: httpx.AsyncClient, sg, data: bytes, pdt_utc: float, path: Path) -> bool:
        """Write one muxed MPEG-TS segment to path (subclasses may convert other containers first)."""
        path.write_bytes(data)
        return True

    async def _download(self, client: httpx.AsyncClient, url: str):
        for attempt in range(3):
            try:
                r = await client.get(url)
                if r.status_code == 200:
                    return r.content
                if r.status_code in (403, 404, 410):
                    return None
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.5 * (attempt + 1))
        return None


class _Expired(Exception):
    pass


def _mux(d: Path, seq: int, v: bytes, a: bytes, ts_offset: float, out: Path) -> bool:
    """Stream-copy video .ts + ADTS audio into one MPEG-TS whose timestamps start at ts_offset."""
    from .. import media

    vp, ap = d / f".v{seq}.ts", d / f".a{seq}.aac"
    vp.write_bytes(v)
    ap.write_bytes(a)
    try:
        cp = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", vp,
                        "-f", "aac", "-i", ap, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                        "-output_ts_offset", f"{ts_offset:.6f}", "-muxdelay", "0", "-muxpreload", "0",
                        "-f", "mpegts", out], timeout=60, check=False)
        if cp.returncode != 0:
            log.warning("mux seq %s failed: %s", seq, cp.stderr.decode("utf-8", "replace")[-300:])
            return False
        return True
    finally:
        vp.unlink(missing_ok=True)
        ap.unlink(missing_ok=True)


def _decode(path: Path):
    try:
        return decode_pcm(path)
    except Exception as e:  # noqa: BLE001
        log.warning("audio decode failed for %s: %s", path.name, e)
        return None


async def _wait(stop: asyncio.Event, s: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=s)
    except asyncio.TimeoutError:
        pass
