"""KickHlsSource: Kick live HLS → RingBuffer segments + audio RMS (same interface/stats as LiveHlsSource).

Kick serves each channel through AWS IVS: `playback_url` (channel API) is a tokenized master m3u8 with
muxed renditions (1080p60 / 720p60 / 480p30 / 360p30 / 160p30: h264 + AAC 48 kHz + timed ID3 in one
MPEG-TS, 2 s segments, EXT-X-PROGRAM-DATE-TIME). So no per-segment audio mux is needed: segments are
stored as fetched, and the base class's poll / gap / backoff / give-up logic applies unchanged.

Resolve = channel API → master → best variant <= max_height. A 403/404/410 (expired IVS token) re-resolves.
The stream counts as ended when the channel goes offline or a different livestream id is live (the
watcher then starts a fresh session for the new one).
"""
from __future__ import annotations

import logging

import httpx
import m3u8

from .. import kick
from .hls import LiveHlsSource, StreamEnded, pick_variant, variant_desc

log = logging.getLogger(__name__)


class KickHlsSource(LiveHlsSource):
    def __init__(self, slug: str, livestream_id: int, buffer_dir, **kw):
        kw.pop("cookies", None)  # Kick needs none
        super().__init__(f"kick-{livestream_id}", buffer_dir, **kw)
        self.slug = slug
        self.livestream_id = int(livestream_id)
        self.live: kick.KickLive | None = None

    def resolve(self) -> str:
        try:
            live = kick.channel_live(self.slug, self.proxy)
        except kick.KickError as e:
            if "not found" in str(e):
                raise StreamEnded(str(e)) from e
            raise
        if live is None:
            raise StreamEnded(f"kick:{self.slug} is offline")
        if live.livestream_id != self.livestream_id:
            raise StreamEnded(f"kick:{self.slug} livestream {self.livestream_id} replaced by {live.livestream_id}")
        self.live = live
        with httpx.Client(headers={"User-Agent": kick.UA}, proxy=self.proxy, timeout=20,
                          follow_redirects=True) as c:
            r = c.get(live.playback_url)
        if r.status_code in (403, 404):
            raise StreamEnded(f"kick:{self.slug} playback HTTP {r.status_code} (stream over)")
        r.raise_for_status()
        master = m3u8.loads(r.text, uri=live.playback_url)
        if master.is_variant:
            v = pick_variant(master, self.max_height)
            if v is None:
                raise StreamEnded("kick master playlist has no variants")
            self.url = v.absolute_uri
            self.variant_desc = variant_desc(v)
        else:
            self.url = live.playback_url
            self.variant_desc = "single"
        self.audio_url = None
        self.format_desc = f"kick IVS {self.variant_desc} (muxed)"
        self.stats.resolves += 1
        return self.url
