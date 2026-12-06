"""TwitchHlsSource: Twitch live HLS → RingBuffer segments + audio RMS (same interface/stats as LiveHlsSource).

Resolve = GQL live check → playback access token → usher master → best H.264 variant <= max_height
(1080p60 / 720p60 / 480p30 / … ; video + AAC muxed in one stream, 2 s segments, EXT-X-PROGRAM-DATE-TIME).

Twitch differences from Kick (verified 2026-12-06):
- **Ads.** Anonymous viewers get a ~30 s stitched pre-roll on every new playlist session and mid-rolls when
  the streamer runs ads. Ad segments are served in place of the stream (EXTINF title `Amazon|…` instead of
  `live`, inside a `twitch-stitched-ad` DATERANGE). They are skipped: the stream content they replace is lost,
  and the ring buffer records the PDT jump as a gap. `stats.skipped_s` totals the ad time.
- **Container.** Depending on the channel/edge, segments are MPEG-TS or fragmented MP4 (EXT-X-MAP init
  segment + moof/mdat). Every segment is stream-copied to MPEG-TS with a PDT-derived timestamp offset
  (like the YouTube video+audio mux), so concatenated cuts have continuous timestamps either way, also
  across broadcaster reconnects that reset the source timestamps.
- The token lasts ~20 min, but the variant playlist URL keeps working; a 403/404 re-resolves (new token,
  new pre-roll). The stream counts as ended when the channel goes offline or a different stream id is live.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import m3u8

from .. import twitch
from ..logs import event
from .hls import LiveHlsSource, StreamEnded, pick_variant, variant_desc

log = logging.getLogger(__name__)
AD_DATERANGE_CLASS = "twitch-stitched-ad"


def is_ad_segment(sg) -> bool:
    """Twitch stitched-ad segment: EXTINF title other than `live…` (ads are titled `Amazon|<id>`), or a
    segment that opens a `twitch-stitched-ad` DATERANGE."""
    title = (getattr(sg, "title", None) or "").strip()
    if title and not title.lower().startswith("live"):
        return True
    for dr in getattr(sg, "dateranges", None) or []:
        if (getattr(dr, "class_", None) or "") == AD_DATERANGE_CLASS:
            return True
    return False


class TwitchHlsSource(LiveHlsSource):
    def __init__(self, login: str, stream_id: str, buffer_dir, **kw):
        kw.pop("cookies", None)  # anonymous playback
        super().__init__(f"twitch-{stream_id}", buffer_dir, **kw)
        self.login = login
        self.stream_id = str(stream_id)
        self.live: twitch.TwitchLive | None = None
        self._init_cache: dict[str, bytes] = {}
        self._in_ad = False
        self._ad_started_s = 0.0
        self.ad_breaks = 0

    # ------------------------------------------------------------------ resolve
    def resolve(self) -> str:
        try:
            live = twitch.channel_live(self.login, self.proxy)
        except twitch.TwitchError as e:
            if "not found" in str(e):
                raise StreamEnded(str(e)) from e
            raise
        if live is None:
            raise StreamEnded(f"twitch:{self.login} is offline")
        if live.stream_id != self.stream_id:
            raise StreamEnded(f"twitch:{self.login} stream {self.stream_id} replaced by {live.stream_id}")
        self.live = live
        url = twitch.playback_url(self.login, self.proxy)
        with httpx.Client(headers={"User-Agent": twitch.UA}, proxy=self.proxy, timeout=20,
                          follow_redirects=True) as c:
            r = c.get(url)
        if r.status_code in (403, 404):
            raise StreamEnded(f"twitch:{self.login} usher HTTP {r.status_code} (offline or restricted)")
        r.raise_for_status()
        master = m3u8.loads(r.text, uri=url)
        if master.is_variant:
            v = pick_variant(master, self.max_height)
            if v is None:
                raise StreamEnded("twitch master playlist has no variants")
            self.url = v.absolute_uri
            self.variant_desc = variant_desc(v)
        else:
            self.url = url
            self.variant_desc = "single"
        self.audio_url = None
        self.format_desc = f"twitch {self.variant_desc} (muxed)"
        self.stats.resolves += 1
        return self.url

    # ------------------------------------------------------------------ ads
    def _skip_segment(self, sg) -> bool:
        ad = is_ad_segment(sg)
        if ad and not self._in_ad:
            self._in_ad, self._ad_started_s = True, self.stats.skipped_s
            self.ad_breaks += 1
            event(log, f"twitch:{self.login}: ad break #{self.ad_breaks} (stream content is skipped)",
                  console=self.ad_breaks <= 3)
        elif not ad and self._in_ad:
            self._in_ad = False
            event(log, f"twitch:{self.login}: ad break over, {self.stats.skipped_s - self._ad_started_s:.0f}s "
                       "of stream skipped", console=self.ad_breaks <= 3)
        return ad

    # ------------------------------------------------------------------ container
    async def _store(self, client: httpx.AsyncClient, sg, data: bytes, pdt_utc: float, path: Path) -> bool:
        init = b""
        isec = getattr(sg, "init_section", None)
        if isec is not None and getattr(isec, "absolute_uri", None):
            uri = isec.absolute_uri
            if uri not in self._init_cache:
                got = await self._download(client, uri)
                if got is None:
                    log.warning("twitch:%s: init segment download failed", self.login)
                    return False
                if len(self._init_cache) > 8:
                    self._init_cache.clear()
                self._init_cache[uri] = got
            init = self._init_cache[uri]
        offset = pdt_utc - (self.ts_base if self.ts_base is not None else pdt_utc)
        return await asyncio.get_running_loop().run_in_executor(None, remux_to_ts, self.dir, init + data,
                                                                 "mp4" if init else "mpegts", offset, path)


def remux_to_ts(d: Path, data: bytes, fmt: str, ts_offset: float, out: Path) -> bool:
    """Stream-copy one (init+)segment to MPEG-TS whose timestamps start at ts_offset."""
    from .. import media

    tmp = d / f".in{out.stem}.{'mp4' if fmt == 'mp4' else 'ts'}"
    tmp.write_bytes(data)
    try:
        cp = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", fmt, "-i", tmp,
                        "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-output_ts_offset", f"{ts_offset:.6f}",
                        "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", out], timeout=60, check=False)
        if cp.returncode != 0:
            log.warning("twitch remux %s failed: %s", out.name, cp.stderr.decode("utf-8", "replace")[-300:])
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)
