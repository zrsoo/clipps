"""Render (SPEC §7): 1080x1920 H.264, layout (center_crop | fill_blur | stack), burned ASS captions + hook,
two-pass loudnorm to -14 LUFS, 0.15s audio fades, meme beats (sound effects + overlay images, beats.py),
zoom punches and an optional slowed/sped-up span (fx.py), thumbnail at peak, atomic writes."""
from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
from pathlib import Path

from .. import media
from ..config import FONTS_DIR, Settings
from ..store import atomic_write_bytes
from . import beats, fx
from .captions import W, H, build_ass, font_info, hook_box_bottom
from .methods import segments_of

log = logging.getLogger(__name__)


def source_info(path: Path) -> dict:
    pr = media.probe(path)
    v = next(s for s in pr["streams"] if s["codec_type"] == "video")
    num, den = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "30/1").split("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    return {"w": int(v["width"]), "h": int(v["height"]), "fps": fps,
            "has_audio": any(s["codec_type"] == "audio" for s in pr["streams"])}


def fg_geometry(src_w: int, src_h: int, fg_zoom: float, center_y: int) -> tuple[int, int]:
    """fill_blur foreground: (height, top y) after scaling to width 1080*fg_zoom and cropping to 1080 wide."""
    sw = round(W * fg_zoom / 2) * 2
    sh = round(sw * src_h / src_w / 2) * 2
    return sh, center_y - sh // 2


def stack_geometry(src_w: int, src_h: int, r) -> tuple[int, int, int]:
    """stack layout: (cam height, main height, cam top) at 1080 wide, each box at its own aspect (no stretch).
    The pair is moved up if it would run past the bottom edge."""
    def h(box):
        return round(W * (box[3] * src_h) / (box[2] * src_w) / 2) * 2
    cam_h, main_h = h(r.stack_cam), h(r.stack_main)
    return cam_h, main_h, max(0, min(r.stack_top_px, H - cam_h - main_h))


def video_filter(layout: str, si: dict, s: Settings, src: str = "0:v") -> tuple[str, int]:
    """Returns (filtergraph from [src] to [base], caption_y)."""
    r = s.render
    fps = f",fps={s.render.fps_max}" if si["fps"] > s.render.fps_max + 0.5 else ""
    if layout == "stack":
        (cx, cy, cw, ch), (mx, my, mw, mh) = r.stack_cam, r.stack_main
        cam_h, main_h, top = stack_geometry(si["w"], si["h"], r)
        crop = lambda x, y, w, h: f"crop=trunc(iw*{w}/2)*2:trunc(ih*{h}/2)*2:trunc(iw*{x}):trunc(ih*{y})"
        g = (f"[{src}]split=3[s0][s1][s2];"
             f"[s0]{crop(mx, my, mw, mh)},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
             f"gblur=sigma=30,eq=brightness=-0.15[bg];"
             f"[s1]{crop(cx, cy, cw, ch)},scale={W}:{cam_h}:flags=lanczos[cam];"
             f"[s2]{crop(mx, my, mw, mh)},scale={W}:{main_h}:flags=lanczos[main];"
             f"[bg][cam]overlay=x=0:y={top}[bc];[bc][main]overlay=x=0:y={top + cam_h},setsar=1{fps}[base]")
        return g, top + cam_h  # captions on the seam: over the top edge of the game, under her face
    if layout == "center_crop":
        bias = r.center_bias_x
        x = f"max(0\\,min(iw-ow\\,(iw-ow)/2+{bias}*iw))"
        g = (f"[{src}]crop=w=trunc(ih*9/16/2)*2:h=ih:x={x}:y=0,scale={W}:{H}:flags=lanczos,setsar=1{fps}[base]")
        cap_y = s.captions.center_crop_y
    else:
        sw = round(W * r.fg_zoom / 2) * 2
        fh, top = fg_geometry(si["w"], si["h"], r.fg_zoom, r.fg_center_y)
        g = (f"[{src}]split=2[b0][f0];"
             f"[b0]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},gblur=sigma=30,"
             f"eq=brightness=-0.15[bg];"
             f"[f0]scale={sw}:-2:flags=lanczos,crop={W}:ih:(iw-{W})/2:0[fg];"
             f"[bg][fg]overlay=x=0:y={top},setsar=1{fps}[base]")
        cap_y = min(H - 160, top + fh + s.captions.fill_blur_gap_px)
    return g, cap_y


SEG_FADE_S = 0.03  # audio fade at each cut between kept segments (no clicks)
# Fill the source's audio gaps with silence before any audio filter. Trims cut audio by timestamp, but a gap
# isn't time in the samples, so past a gap the audio plays early against the video (2026-12-11: Twitch VOD
# windows lose ~1.2% of their audio to gaps, ~0.5 s across a 40 s kept segment).
AUDIO_FILL = "aresample=async=1:first_pts=0"


def join_segments(lens: list[float], has_audio: bool) -> str:
    """Filtergraph: inputs 0..n-1 are the kept segments in play order (each its own input, seeked to its start
    with -ss/-t: see segment_inputs) joined → [vc]/[ac]. One input split n ways instead made ffmpeg hold every
    decoded frame until the segment that wanted it: a cold open from late in the window kept all the frames
    before it, gigabytes at 1080p (2026-12-11: 7-8 GB per render, machine paging)."""
    n = len(lens)
    g = [f"[{i}:v]trim=duration={d:.3f},setpts=PTS-STARTPTS[v{i}]" for i, d in enumerate(lens)]
    if has_audio:
        f = SEG_FADE_S
        g += [f"[{i}:a]{AUDIO_FILL},atrim=duration={d:.3f},asetpts=PTS-STARTPTS,afade=t=in:d={f},"
              f"afade=t=out:st={max(0.0, d - f):.3f}:d={f}[a{i}]" for i, d in enumerate(lens)]
        g.append("".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vc][ac]")
    else:
        g.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vc]")
    return ";".join(g)


def segment_inputs(raw: Path, ws_file: float, segs: list[tuple[float, float]]) -> list[str]:
    """ffmpeg input args for join_segments: the raw window seeked to each kept segment (window time) in turn.
    Input-side seek with re-encoding is frame-accurate (decodes from the previous keyframe, drops frames
    before ss)."""
    out: list[str] = []
    for a, b in segs:
        out += ["-ss", f"{ws_file + a:.3f}", "-t", f"{b - a:.3f}", "-i", str(raw)]
    return out


def out_time(segs: list[tuple[float, float]], t: float) -> float:
    """Window time → output time: where `t` first plays in the joined segments (the nearest edge if cut)."""
    off = 0.0
    best = (float("inf"), 0.0)
    for a, b in segs:
        if a <= t <= b:
            return off + t - a
        d = min(abs(t - a), abs(t - b))
        if d < best[0]:
            best = (d, off + (0.0 if t < a else b - a))
        off += b - a
    return best[1]


def plan_clip_beats(s: Settings, seed: str, dec, start_s: float, dur: float,
                    tm: fx.TimeMap | None = None) -> list[beats.Placed]:
    """The judge's beats (window time) placed on this clip with assets from the library, in output time
    (after the speed span, if any; `dur` is the output duration); [] when beats are off, the judge marked
    none, or the library is empty."""
    marks = getattr(dec, "beats", None) or []
    if not (s.beats.enabled and marks):
        return []
    lib = beats.load_library(s.resolve(s.beats.dir))
    if not lib:
        return []
    tm = tm or fx.TimeMap()
    return beats.place_beats([(tm.out(b.t_s - start_s), b.tag) for b in marks], dur, lib, s.beats, seed)


def measure_loudness(path: Path, ss: float, dur: float, s: Settings) -> dict:
    r = s.render
    cp = media.run([media.ffmpeg(), "-hide_banner", "-nostdin", "-ss", f"{ss:.3f}", "-t", f"{dur:.3f}", "-i", path,
                    "-vn", "-af", f"loudnorm=I={r.loudnorm_i}:TP={r.loudnorm_tp}:LRA={r.loudnorm_lra}:print_format=json",
                    "-f", "null", "-"], timeout=300)
    err = cp.stderr.decode("utf-8", "replace")
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    if not m:
        raise media.FFmpegError("loudnorm measure: no JSON")
    return json.loads(m.group(0))


def integrated_lufs(path: Path) -> float | None:
    cp = media.run([media.ffmpeg(), "-hide_banner", "-nostdin", "-i", path, "-vn", "-af", "ebur128=peak=true",
                    "-f", "null", "-"], timeout=300, check=False)
    err = cp.stderr.decode("utf-8", "replace")
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", err)
    return float(m[-1]) if m else None


def watermark_for(s: Settings, base: Path) -> tuple[Path | None, str]:
    """The watermark image for the clip stored at `base` (<root>/<date>/<channel>/<video_id>/<title>), and why.
    Clips that match a campaign in the post queue get none (Reach bans logos) unless watermark_campaign_clips."""
    r = s.render
    if not r.watermark:
        return None, "off"
    wm = s.resolve(r.watermark)
    if not wm.exists():
        log.warning("watermark %s missing (python scripts/make_watermark.py); rendering without it", wm)
        return None, "missing"
    if r.watermark_campaign_clips:
        return wm, "on"
    from ..post_queue import Paths, campaign_for, clip_origin, load

    try:
        camp = campaign_for(load(Paths()), *clip_origin(base.with_name(base.name + ".mp4")))
    except Exception as e:  # noqa: BLE001 — unknown campaign: leave it off rather than risk a logo strike
        log.warning("watermark skipped: could not read the post queue's campaigns (%s)", e)
        return None, "skipped: post queue unreadable"
    return (None, f"skipped: campaign {camp}") if camp else (wm, "on")


def watermark_top(s: Settings, hook_text: str | None) -> int | None:
    """Top row of the watermark for render.watermark_position under_hook (None: bottom)."""
    r = s.render
    if r.watermark_position != "under_hook":
        return None
    bottom = hook_box_bottom(hook_text, s.captions)
    if bottom is None:  # no hook: take its place
        return s.captions.hook_y - round(r.watermark_size_px / 2)
    return bottom + r.watermark_gap_px


def watermark_filter(idx: int, src: str, dst: str, r, top: int | None = None) -> str:
    """[idx:v] scaled to a circle of watermark_size_px at watermark_opacity over [src] → [dst], centred
    horizontally: at row `top`, or watermark_bottom_px above the bottom edge when top is None."""
    d = round(r.watermark_size_px / 2) * 2
    y = f"{top}" if top is not None else f"H-h-{r.watermark_bottom_px}"
    return (f"[{idx}:v]scale={d}:{d}:flags=lanczos,format=rgba,colorchannelmixer=aa={r.watermark_opacity:.3f}[wm];"
            f"[{src}][wm]overlay=x=(W-w)/2:y={y}:format=auto:eof_action=repeat[{dst}]")


async def render_clip(sess, job, dec, fin, asr: dict, base_path: Path | None = None) -> dict:
    """Render the accepted clip; returns paths + render info for the candidate record.
    base_path (no suffix) overwrites an existing clip's files instead of allocating a new name."""
    import asyncio

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _render_sync, sess, job, dec, fin, asr, base_path)


def _render_sync(sess, job, dec, fin, asr: dict, base_path: Path | None = None) -> dict:
    s: Settings = sess.s
    c = job.cand
    raw = Path(job.raw_path)
    ws_file = c.window_start_utc - job.raw_start_utc + job.raw_video_offset  # file time of window t=0
    segs = segments_of(fin)
    multi = len(segs) > 1  # several kept segments (clip methods, e.g. rounds): trimmed and joined in order
    if multi:
        a0 = min(a for a, _ in segs)
        ss = ws_file + a0
        in_len = max(b for _, b in segs) - a0  # the input span the segments are trimmed from
        rel = [(a - a0, b - a0) for a, b in segs]
        dur = sum(b - a for a, b in segs)  # output length (no speed span with segments)
    else:
        ss = ws_file + fin.start_s
        dur = in_len = fin.end_s - fin.start_s
    si = source_info(raw)
    layout = dec.layout
    enc, _ = media.detect_encoder(s.render.encoder)
    # captions from window words shifted to clip time; trim error <= 1 frame (< 50 ms) → reuse words
    frame_err_ms = 1000.0 / max(1.0, min(si["fps"], s.render.fps_max))
    words = []
    if multi:  # window words, per kept segment, in output time
        off = 0.0
        for a, b in segs:
            for sg in asr.get("segments", []):
                for w in sg.get("words", []):
                    if w["end"] > a and w["start"] < b:
                        words.append({**w, "start": off + max(0.0, w["start"] - a), "end": off + min(b, w["end"]) - a})
            off += b - a
        cap_source = "window_words"
    elif frame_err_ms < 50:
        for sg in asr.get("segments", []):
            for w in sg.get("words", []):
                if w["end"] > fin.start_s and w["start"] < fin.end_s:
                    words.append({**w, "start": w["start"] - fin.start_s, "end": w["end"] - fin.start_s})
        cap_source = "window_words"
    else:
        from .asr import transcribe_file

        a2 = transcribe_file(str(raw), ss, dur)
        words = [w for sg in a2["segments"] for w in sg["words"]]
        cap_source = "rerun_asr"
    # speed span: warp the raw input first, so everything below works in output time (tm.out)
    span = None if multi else fx.plan_speed(getattr(dec, "speed_fx", None) or [], fin.start_s, dur, words, s.effects)
    tm = fx.TimeMap(span)
    odur = tm.duration(dur)
    out_fps = s.render.fps_max if si["fps"] > s.render.fps_max + 0.5 else si["fps"]
    graph, cap_y = video_filter(layout, si, s, "vw" if span else "vc" if multi else "0:v")
    if span:
        graph = fx.warp_video(span, "0:v", "vw", si["fps"]) + ";" + graph
    if multi:
        graph = join_segments([b - a for a, b in segs], si["has_audio"]) + ";" + graph
    words = [{**w, "start": tm.out(w["start"]), "end": tm.out(w["end"])} for w in words]
    placed = [] if multi else plan_clip_beats(s, c.id, dec, fin.start_s, odur, tm)
    zexpr = fx.zoom_expr([p.t for p in placed], (tm.out(span.start), tm.out(span.end), span.kind) if span else None,
                         s.effects)
    vbase = "base"
    if zexpr:
        graph += ";" + fx.zoom_filter(zexpr, "base", "basez", W, H, out_fps, s.effects.zoom_center_y)
        vbase = "basez"
    n_in = len(segs) if multi else 1  # inputs before the extras: the raw window, or one per kept segment
    extra_inputs, sfx_idx, img_idx = beats.ffmpeg_inputs(placed, n_in)
    ass, cap_stats = build_ass(words, odur, s.captions, cap_y, dec.hook_text, s.asr.min_word_prob)
    base = base_path or sess.store.clip_base(c.peak_utc, dec.title)
    out_mp4, out_json, out_jpg = (base.with_name(base.name + x) for x in (".mp4", ".json", ".jpg"))  # titles may contain dots
    tmpdir = Path(tempfile.mkdtemp(prefix="clipbot_render_"))
    try:
        (tmpdir / "captions.ass").write_text(ass, encoding="utf-8")
        fonts = tmpdir / "fonts"
        fonts.mkdir()
        for stem in {s.captions.font, s.captions.hook_font}:
            shutil.copy(font_info(stem)[1], fonts / f"{stem}.ttf")
        r = s.render
        af = None
        lufs_in = None
        if si["has_audio"]:
            ln = measure_loudness(raw, ss, in_len, s)
            lufs_in = float(ln["input_i"]) if ln["input_i"] not in ("-inf", "inf") else None
            fade = r.audio_fade_s
            af = (f"[0:a]{AUDIO_FILL}[af];" + fx.warp_audio(span, "af", "aw") + ";[aw]" if span
                  else "[ac]" if multi else f"[0:a]{AUDIO_FILL},") + (
                  f"loudnorm=I={r.loudnorm_i}:TP={r.loudnorm_tp}:LRA={r.loudnorm_lra}"
                  f":measured_I={ln['input_i']}:measured_TP={ln['input_tp']}:measured_LRA={ln['input_lra']}"
                  f":measured_thresh={ln['input_thresh']}:offset={ln['target_offset']}:linear=true,"
                  f"aresample=48000,afade=t=in:st=0:d={fade},afade=t=out:st={max(0.0, odur - fade):.3f}:d={fade}[a0]")
        elif sfx_idx:  # silent source: the sound effects still play
            af = f"aevalsrc=0:s=48000:c=stereo:d={odur:.3f}[a0]"
        if af:
            mix = beats.audio_mix(placed, sfx_idx, "a0", "a", s.beats)
            af += ";" + mix if mix else ";[a0]anull[a]"
        ov = beats.video_overlays(placed, img_idx, vbase, "basefx", s.beats, W)
        wm, wm_why = watermark_for(s, base)
        if wm:
            extra_inputs += ["-i", str(wm)]
            wm_idx = n_in - 1 + extra_inputs.count("-i")  # the raw input(s), then the extra inputs in order
        fg = (graph + (";" + ov if ov else "") + f";[{'basefx' if ov else vbase}]subtitles=captions.ass:fontsdir=fonts"
              + (f"[vs];{watermark_filter(wm_idx, 'vs', 'v', r, watermark_top(s, dec.hook_text))}" if wm else "[v]")
              + (";" + af if af else ""))
        tmp_out = tmpdir / "out.mp4"
        # input-side seek: filter time (captions, fades) starts at 0 = clip start; with re-encoding ffmpeg
        # decodes from the previous keyframe and drops frames before ss, so the cut stays frame-accurate
        cmd = [media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               *(segment_inputs(raw, ws_file, segs) if multi else ["-ss", f"{ss:.3f}", "-t", f"{in_len:.3f}", "-i", str(raw)]),
               *extra_inputs, "-filter_complex", fg,
               "-map", "[v]"]
        if af:
            cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
        cmd += enc.args(r.crf, r.x264_preset, r.hw_bitrate, r.hw_maxrate, r.hw_bufsize)
        cmd += ["-movflags", "+faststart", "out.mp4"]
        cp = media.subprocess.run(cmd, capture_output=True, cwd=tmpdir, timeout=600,
                                  creationflags=media.CREATE_NO_WINDOW)
        if cp.returncode != 0 and enc.hardware:  # hardware encoder hiccup → software fallback
            log.warning("render with %s failed (%s); retrying libx264", enc.name, cp.stderr[-300:])
            enc = media.Encoder("libx264")
            cmd = cmd[: cmd.index("-c:v")] + enc.args(r.crf, r.x264_preset) + ["-movflags", "+faststart", "out.mp4"]
            cp = media.subprocess.run(cmd, capture_output=True, cwd=tmpdir, timeout=900,
                                      creationflags=media.CREATE_NO_WINDOW)
        if cp.returncode != 0:
            raise media.FFmpegError(cp.stderr.decode("utf-8", "replace")[-2000:])
        peak_rel = min(max(0.0, out_time(segs, fin.peak_s) if multi else tm.out(fin.peak_s - fin.start_s)),
                       max(0.0, odur - 0.05))
        thumb = tmpdir / "thumb.jpg"
        media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-ss", f"{peak_rel:.3f}",
                   "-i", tmp_out, "-frames:v", "1", "-q:v", "2", thumb], timeout=60)
        pr = media.probe(tmp_out)
        v = next(x for x in pr["streams"] if x["codec_type"] == "video")
        lufs_out = integrated_lufs(tmp_out) if af else None
        atomic_write_bytes(out_jpg, thumb.read_bytes())
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        tmp_final = out_mp4.with_name(out_mp4.name + ".tmp")
        shutil.move(str(tmp_out), tmp_final)
        tmp_final.replace(out_mp4)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    render = {"layout": layout, "encoder": enc.name, "lufs": lufs_out, "lufs_in": lufs_in,
              "width": int(v["width"]), "height": int(v["height"]), "duration": float(pr["format"]["duration"]),
              "src": f"{si['w']}x{si['h']}@{si['fps']:.2f}", "caption_y": cap_y, "captions": cap_stats,
              "caption_source": cap_source, "trim_error_bound_ms": round(frame_err_ms, 1),
              "beats": [p.to_json() for p in placed], "speed_fx": span.to_json() if span else None,
              "zoom_punches": len(placed) if zexpr and s.effects.zoom_enabled else 0, "watermark": wm_why,
              "segments": [[round(a, 3), round(b, 3)] for a, b in segs]}
    return {"clip_path": str(out_mp4), "sidecar_path": str(out_json), "thumb_path": str(out_jpg), "render": render,
            "final_words": words}
