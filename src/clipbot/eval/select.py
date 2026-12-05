"""Eval set selection (SPEC §10.3): most recent N stream VODs per channel that are
was_live, >= 90 min, have chat replay and a heatmap. Writes eval/vods.txt with skip reasons."""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from ..youtube import extract, ydl_opts

MIN_DURATION_S = 90 * 60


def check_vod(video_id: str, opts: dict) -> tuple[bool, str, dict]:
    info = extract(f"https://www.youtube.com/watch?v={video_id}", opts)
    reasons = []
    if info.get("live_status") != "was_live":
        reasons.append(f"live_status={info.get('live_status')}")
    dur = info.get("duration") or 0
    if dur < MIN_DURATION_S:
        reasons.append(f"duration={dur / 60:.0f}min<90")
    if "live_chat" not in (info.get("subtitles") or {}):
        reasons.append("no chat replay")
    if not info.get("heatmap"):
        reasons.append("no heatmap")
    return (not reasons), "; ".join(reasons), info


def list_streams(handle: str, opts: dict, limit: int = 40) -> list[dict]:
    o = dict(opts, extract_flat="in_playlist", playlistend=limit)
    info = extract(f"https://www.youtube.com/{handle}/streams", o)
    return [e for e in (info.get("entries") or []) if e.get("id")]


def select(handles: list[str], per_channel: int = 2, scan: int = 40, cookies: Path | None = None) -> list[str]:
    opts = ydl_opts(cookies)
    lines = [f"# eval set selected {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%MZ} by clipbot.eval.select",
             "# criteria: was_live, duration >= 90 min, chat replay available, heatmap present",
             "# most recent first; skipped entries listed with reasons"]
    for h in handles:
        lines.append(f"# --- {h}")
        chosen = 0
        for e in list_streams(h, opts, scan):
            vid = e["id"]
            if e.get("live_status") in ("is_live", "is_upcoming"):
                lines.append(f"# skip {vid}: {e.get('live_status')}")
                continue
            try:
                ok, why, info = check_vod(vid, opts)
            except Exception as ex:
                lines.append(f"# skip {vid}: error {type(ex).__name__}: {str(ex)[:120]}")
                print(lines[-1], file=sys.stderr)
                continue
            title = (info.get("title") or "").replace("\n", " ")[:70]
            if ok:
                lines.append(f"{vid}  # {h} | {info.get('upload_date')} | {info['duration'] / 60:.0f} min | {title}")
                chosen += 1
            else:
                lines.append(f"# skip {vid} ({info.get('upload_date')}, {title}): {why}")
            print(lines[-1], file=sys.stderr)
            if chosen >= per_channel:
                break
        if chosen < per_channel:
            lines.append(f"# WARNING: only {chosen}/{per_channel} qualifying VODs in the last {scan} streams of {h}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("handles", nargs="*", default=["@IShowSpeed", "@adinross"])
    ap.add_argument("--per-channel", type=int, default=2)
    ap.add_argument("--scan", type=int, default=40)
    ap.add_argument("--out", type=Path, default=Path("eval/vods.txt"))
    a = ap.parse_args(argv)
    lines = select(a.handles, a.per_channel, a.scan, Path("secrets/cookies.txt"))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
