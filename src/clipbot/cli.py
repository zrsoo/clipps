"""clipbot CLI: watch | replay | eval | review | render | beats | doctor."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_settings


def _hms(s: str | None) -> float | None:
    if s is None:
        return None
    parts = [float(p) for p in s.split(":")]
    v = 0.0
    for p in parts:
        v = v * 60 + p
    return v


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clipbot", description="Live YouTube / Kick / Twitch stream → vertical Shorts")
    p.add_argument("--config", type=Path, default=None, help="clipbot.yaml (default ./clipbot.yaml if present)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="check ffmpeg/libass, encoder, fonts, yt-dlp, ASR model, Claude auth")
    d.add_argument("--update", action="store_true", help="upgrade yt-dlp")
    d.add_argument("--quick", action="store_true", help="skip network, model load and judge ping")
    d.add_argument("--json", type=Path, default=None, help="also write results as JSON")
    d.add_argument("--bench", action="store_true",
                   help="also time ASR and a render on a real clip: can this computer run the whole pipeline?")
    d.add_argument("--bench-src", type=Path, default=None, help="--bench input (default: largest raw window in output_dir)")

    w = sub.add_parser("watch", help="long-running live mode (all configured YouTube @handles, kick:<slug> and twitch:<login> channels)")
    w.add_argument("--video", default=None, help="run one live session on this live stream instead: YouTube video id/URL, a Kick channel URL (https://kick.com/<slug>) / kick:<slug>, or a Twitch channel URL (https://www.twitch.tv/<login>) / twitch:<login>")
    w.add_argument("--no-judge", action="store_true", help="--video only: detect candidates, no judge/render")
    w.add_argument("--minutes", type=float, default=None, help="--video only: stop the session after N minutes")

    r = sub.add_parser("replay", help="run the pipeline on a past stream VOD + chat replay")
    r.add_argument("source", help="YouTube VOD URL / video id, Twitch VOD URL (https://www.twitch.tv/videos/<id>) / twitch:v<id>, or local file")
    r.add_argument("--speed", default="max", help="max | 1 (real time) | any float multiplier")
    r.add_argument("--start", default=None, help="HH:MM:SS offset into the VOD")
    r.add_argument("--end", default=None, help="HH:MM:SS offset into the VOD")
    r.add_argument("--chat", type=Path, default=None, help="chat replay JSONL (for local files)")
    r.add_argument("--no-judge", action="store_true", help="stop after candidate detection")
    r.add_argument("--no-render", action="store_true", help="judge but do not render")
    r.add_argument("--out", type=Path, default=None, help="override output_dir")
    r.add_argument("--features-png", type=Path, default=None, help="plot feature series to PNG at the end")
    r.add_argument("--method", default=None, help="clip method to run (moment | rounds); default: the channel's "
                                                  "(clipbot.yaml channel_settings, docs/clip-methods.md)")

    e = sub.add_parser("eval", help="run the eval set and report recall/precision/cost")
    e.add_argument("--vods", type=Path, default=Path("eval/vods.txt"))
    e.add_argument("--out", type=Path, default=None)
    e.add_argument("--no-judge", action="store_true", help="candidates only (pre-judge eval)")
    e.add_argument("--limit", type=int, default=None, help="use only the first N VODs")
    e.add_argument("--reuse", type=Path, default=None, help="reuse candidates from a previous run dir")

    v = sub.add_parser("review", help="local review UI at http://127.0.0.1:8765, writes labels.jsonl")
    v.add_argument("--dir", type=Path, default=None, help="eval run dir (default: latest under eval/runs)")
    v.add_argument("--near-misses", action="store_true",
                   help="rate the near misses in queue.review_dir (review/); a 👍 queues the clip for posting")
    v.add_argument("--port", type=int, default=8765)
    v.add_argument("--no-browser", action="store_true")

    rd = sub.add_parser("render", help="re-render, or judge-then-render, a stored candidate")
    rd.add_argument("candidate", type=Path, help="candidate .json (sidecar or deferred candidate record)")
    rd.add_argument("--judge", action="store_true", help="run the judge first (deferred/rejected:budget candidates)")
    rd.add_argument("--layout", choices=["center_crop", "fill_blur"], default=None)
    rd.add_argument("--fresh-asr", action="store_true",
                    help="transcribe the window again (not the saved transcript); with --judge the judge sees the new "
                         "transcript and the clip is written under its new title (old files removed)")

    c = sub.add_parser("cache", help="list cached VODs with size and when retention deletes them; --prune deletes the expired ones now")
    c.add_argument("--prune", action="store_true", help="delete VODs clipped more than cache_retention_days ago")
    c.add_argument("--dry-run", action="store_true", help="with --prune: only list what would be deleted")

    b = sub.add_parser("beats", help="meme sound/image library: measure trim points, preview sounds")
    bsub = b.add_subparsers(dest="beats_cmd", required=True)
    ba = bsub.add_parser("analyze", help="add new asset files to manifest.yaml and measure sounds' in/out/hit")
    ba.add_argument("--force", action="store_true", help="re-measure every sound, overwriting manifest values")
    bp = bsub.add_parser("preview", help="write one WAV per tag with every sound trimmed as the renderer plays it")
    bp.add_argument("--out", type=Path, default=Path("cache/beats_preview"))
    return p


def main(argv: list[str] | None = None) -> int:
    import os

    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    args = build_parser().parse_args(argv)
    s = load_settings(args.config)
    from .logs import setup_logging
    from .media import set_ffmpeg_dir

    set_ffmpeg_dir(s.ffmpeg_path)
    setup_logging(s.resolve(s.logs_dir), verbose=args.verbose)
    if s.judge.backend == "claude_code":
        from .claude_env import sanitize_env_for_claude_code

        sanitize_env_for_claude_code()

    if args.cmd == "doctor":
        from .doctor import print_checks, run_doctor

        checks, summary = run_doctor(s, update=args.update, quick=args.quick, bench=args.bench, bench_src=args.bench_src)
        print_checks(checks)
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return 0 if all(c.status != "FAIL" for c in checks) else 1

    if args.cmd == "watch":
        from .live import run_watch

        return run_watch(s, video=args.video, judge=not args.no_judge, minutes=args.minutes)

    if args.cmd == "replay":
        from .pipeline import run_replay

        overrides_out = args.out
        return run_replay(
            s, args.source, speed=args.speed, start_s=_hms(args.start), end_s=_hms(args.end),
            chat_path=args.chat, judge=not args.no_judge, render=not args.no_render,
            out_dir=overrides_out, features_png=args.features_png, method=args.method,
        )

    if args.cmd == "eval":
        from .eval.runner import run_eval

        return run_eval(s, args.vods, out=args.out, judge=not args.no_judge, limit=args.limit, reuse=args.reuse)

    if args.cmd == "review":
        from .eval.review_server import serve

        return serve(s, args.dir, port=args.port, open_browser=not args.no_browser, near_misses=args.near_misses)

    if args.cmd == "render":
        from .rerender import rerender

        return rerender(s, args.candidate, judge=args.judge, layout=args.layout, fresh_asr=args.fresh_asr)

    if args.cmd == "beats":
        return _beats(s, args)

    if args.cmd == "cache":
        return _cache(s, args)

    return 2


def _cache(s, args) -> int:
    import time

    from . import cache as vod_cache

    cache, days = s.resolve(s.cache_dir), s.cache_retention_days
    if args.prune:
        freed = vod_cache.prune(cache, days, dry_run=args.dry_run)
        verb = "would delete" if args.dry_run else "deleted"
        for k, n in freed:
            print(f"{verb} {k} ({n / 2**30:.1f} GB)")
        print(f"{verb} {len(freed)} VOD(s), {sum(n for _, n in freed) / 2**30:.1f} GB")
        return 0
    now = time.time()
    ents = vod_cache.status(cache, days)
    for e in ents:
        if e.inuse:
            state = "in use (replay running)"
        elif e.expires_at is None:
            state = "kept (not clipped)"
        elif e.expires_at <= now:
            state = "expired, deleted at the next prune"
        else:
            state = f"deleted in {(e.expires_at - now) / 3600:.0f} h ({time.strftime('%b %d %H:%M', time.localtime(e.expires_at))})"
        print(f"{e.bytes / 2**30:7.1f} GB  {e.key:<28} {state}")
    print(f"{sum(e.bytes for e in ents) / 2**30:7.1f} GB  total in {cache}  (retention: {days:g} days after clipping)")
    return 0


def _beats(s, args) -> int:
    from .clip import beats

    root = s.resolve(s.beats.dir)
    if not root.is_dir():
        print(f"no beats folder at {root}")
        return 1
    if args.beats_cmd == "analyze":
        r = beats.analyze_library(root, force=args.force)
        lib = beats.load_library(root)
        for tag in beats.TAGS:
            snd = lib.sfx.get(tag, [])
            print(f"{tag:10s} {len(snd):2d} sounds, {len(lib.img.get(tag, [])):2d} images")
            for x in snd:
                mark = "*" if x.rel in r["analyzed"] else " "
                print(f"   {mark} {x.path.name:48s} in {x.in_s:5.2f}  hit {x.hit_s:5.2f}  out {x.out_s:5.2f}"
                      f"  ({x.out_s - x.in_s:4.2f}s)")
        print()
        print(f"{len(r['analyzed'])} sound(s) measured (*), {len(r['added'])} file(s) added to {root / 'manifest.yaml'}")
        for m in r["missing"]:
            print(f"  in manifest but not on disk: {m}")
        return 0
    if args.beats_cmd == "preview":
        out = s.resolve(args.out)
        for p in beats.preview(root, out):
            print(p)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
