"""Beat edits: meme sound effects and overlay images dropped on the reaction moments the judge marks.

Library layout (assets/beats/README.md):  <tag>/sfx/*  <tag>/img/*  manifest.yaml
Each sound gets trim points, measured once by `clipbot beats analyze` and stored in the manifest
(edit them there to override):
  in   where the sound starts (leading dead air skipped)
  out  where it ends (trailing silence dropped)
  hit  the moment of impact; the renderer lines this up with the beat, so a build-up plays before it
  rms_db  loudness of the trimmed part, used to level sounds against each other
Originals are never modified; trimming happens inside the render's ffmpeg pass."""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import numpy as np
import yaml

from .. import media

log = logging.getLogger(__name__)

TAGS = ("shock", "laugh", "fail", "hype", "rage", "cringe", "awkward", "wholesome", "generic")
BeatTag = Literal["shock", "laugh", "fail", "hype", "rage", "cringe", "awkward", "wholesome", "generic"]
SFX_EXT = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus"}
IMG_EXT = {".png", ".gif", ".webp", ".jpg", ".jpeg"}
TRIM_KEYS = ("in", "out", "hit", "rms_db")

MANIFEST_HEADER = """\
# Where each beat asset came from, plus each sound's trim points.
# Paths are relative to assets/beats/. `clipbot beats analyze` adds new files and fills in
# in/out/hit/rms_db for sounds that don't have them; it never overwrites values already here,
# so edit any of them by hand to override (or delete them and re-run to re-measure).
#
# - file: shock/sfx/vine_boom.wav
#   source: https://example.com/page-you-got-it-from
#   license: unknown        # CC0, CC-BY (needs credit), royalty-free, unknown, ...
#   in: 0.12                # seconds: sound starts here (dead air before it is skipped)
#   out: 1.40               # sound ends here
#   hit: 0.20               # moment of impact, placed exactly on the beat
#   rms_db: -14.2           # loudness of in..out, used to level sounds
"""

# ----------------------------------------------------------------------------- analysis

HOP_S = 0.01


def decode_mono(path: Path, sr: int = 22050) -> np.ndarray:
    cp = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
                    "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"], timeout=60)
    return np.frombuffer(cp.stdout, dtype=np.float32)


def envelope_db(x: np.ndarray, sr: int) -> np.ndarray:
    hop = max(1, int(sr * HOP_S))
    n = len(x) // hop
    if n == 0:
        return np.full(1, -120.0)
    fr = x[: n * hop].reshape(n, hop).astype(np.float64)
    return 20 * np.log10(np.sqrt((fr ** 2).mean(axis=1)) + 1e-9)


def analyze_samples(x: np.ndarray, sr: int) -> dict:
    """Trim points for one sound. Active = within 35 dB of the loudest 10 ms frame (and above -60 dBFS).
    hit = start of the rise into the first frame within 6 dB of that peak."""
    db = envelope_db(x, sr)
    dur = len(x) / sr
    peak = float(db.max())
    if peak < -60:
        return {"in": 0.0, "out": round(dur, 3), "hit": 0.0, "rms_db": round(peak, 1)}
    active = db > max(peak - 35.0, -60.0)
    first = int(np.argmax(active))
    last = len(active) - 1 - int(np.argmax(active[::-1]))
    loud = int(np.argmax(db >= peak - 6.0))
    i = loud  # walk back up the attack, at most 0.1 s
    while i > first and loud - i < int(0.1 / HOP_S) and db[i - 1] < db[i] - 0.5:
        i -= 1
    t_in = max(0.0, first * HOP_S - 0.01)
    t_out = min(dur, (last + 1) * HOP_S + 0.03)
    t_hit = max(t_in, i * HOP_S)
    seg = db[first: last + 1]
    rms = float(10 * np.log10(np.mean(10 ** (seg / 10))))
    return {"in": round(t_in, 3), "out": round(t_out, 3), "hit": round(t_hit, 3), "rms_db": round(rms, 1)}


def analyze_file(path: Path) -> dict:
    sr = 22050
    return analyze_samples(decode_mono(path, sr), sr)


# ----------------------------------------------------------------------------- library

@dataclass
class Sfx:
    path: Path
    rel: str
    tag: str
    in_s: float
    out_s: float
    hit_s: float
    rms_db: float


@dataclass
class Img:
    path: Path
    rel: str
    tag: str


@dataclass
class Library:
    root: Path
    sfx: dict[str, list[Sfx]] = field(default_factory=dict)
    img: dict[str, list[Img]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return any(self.sfx.values()) or any(self.img.values())

    def counts(self) -> dict[str, tuple[int, int]]:
        return {t: (len(self.sfx.get(t, [])), len(self.img.get(t, []))) for t in TAGS}


def scan(root: Path) -> dict[str, list[tuple[str, Path]]]:
    """{'sfx': [(rel, path)], 'img': [...]} for files under <tag>/sfx and <tag>/img."""
    out: dict[str, list[tuple[str, Path]]] = {"sfx": [], "img": []}
    for tag in TAGS:
        for kind, exts in (("sfx", SFX_EXT), ("img", IMG_EXT)):
            d = root / tag / kind
            if d.is_dir():
                for p in sorted(d.iterdir()):
                    if p.is_file() and p.suffix.lower() in exts:
                        out[kind].append((f"{tag}/{kind}/{p.name}", p))
    return out


def read_manifest(root: Path) -> list[dict]:
    p = root / "manifest.yaml"
    if not p.exists():
        return []
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return [a for a in (data.get("assets") or []) if isinstance(a, dict) and a.get("file")]


def write_manifest(root: Path, assets: list[dict]) -> None:
    order = ("file", "source", "license", "notes", *TRIM_KEYS)
    rows = [{**{k: a[k] for k in order if k in a}, **{k: v for k, v in a.items() if k not in order}}
            for a in sorted(assets, key=lambda a: a["file"])]
    body = yaml.safe_dump({"assets": rows}, sort_keys=False, allow_unicode=True, width=200)
    tmp = root / "manifest.yaml.tmp"
    tmp.write_text(MANIFEST_HEADER + body, encoding="utf-8")
    tmp.replace(root / "manifest.yaml")


def analyze_library(root: Path, force: bool = False) -> dict:
    """Add every asset file to the manifest and fill missing trim points (all of them with force).
    Returns {'analyzed': [rel], 'added': [rel], 'missing': [rel in manifest but not on disk]}."""
    files = scan(root)
    entries = {a["file"]: a for a in read_manifest(root)}
    added, analyzed = [], []
    on_disk = {rel for kind in files.values() for rel, _ in kind}
    for kind in ("sfx", "img"):
        for rel, path in files[kind]:
            e = entries.get(rel)
            if e is None:
                e = entries[rel] = {"file": rel, "source": "", "license": "unknown"}
                added.append(rel)
            if kind == "sfx" and (force or any(e.get(k) is None for k in TRIM_KEYS)):
                m = analyze_file(path)
                for k in TRIM_KEYS:
                    if force or e.get(k) is None:
                        e[k] = m[k]
                analyzed.append(rel)
    write_manifest(root, list(entries.values()))
    return {"analyzed": analyzed, "added": added, "missing": sorted(set(entries) - on_disk)}


def load_library(root: Path) -> Library:
    """Library from disk + manifest. Sounds without trim points are measured now (not saved; run
    `clipbot beats analyze` to store them)."""
    lib = Library(root)
    if not root.is_dir():
        return lib
    files = scan(root)
    entries = {a["file"]: a for a in read_manifest(root)}
    unmeasured = 0
    for rel, path in files["sfx"]:
        e = entries.get(rel, {})
        if any(e.get(k) is None for k in TRIM_KEYS):
            try:
                e = {**analyze_file(path), **{k: v for k, v in e.items() if v is not None}}
            except media.FFmpegError as ex:
                log.warning("beats: skipping unreadable sound %s: %s", rel, str(ex)[:200])
                continue
            unmeasured += 1
        s = Sfx(path, rel, rel.split("/")[0], float(e["in"]), float(e["out"]), float(e["hit"]), float(e["rms_db"]))
        if s.out_s - s.in_s < 0.05:
            log.warning("beats: %s has out <= in in the manifest; skipped", rel)
            continue
        s.hit_s = min(max(s.hit_s, s.in_s), s.out_s)
        lib.sfx.setdefault(s.tag, []).append(s)
    for rel, path in files["img"]:
        lib.img.setdefault(rel.split("/")[0], []).append(Img(path, rel, rel.split("/")[0]))
    if unmeasured:
        log.info("beats: measured %d sound(s) with no trim points; run `clipbot beats analyze` to save them", unmeasured)
    return lib


# ----------------------------------------------------------------------------- placement

@dataclass
class Placed:
    t: float  # beat time, clip-relative
    tag: str
    sfx: Sfx | None = None
    sfx_start: float = 0.0  # clip time the sound starts playing
    sfx_from: float = 0.0  # file time it plays from
    sfx_len: float = 0.0
    sfx_fade: float = 0.03
    img: Img | None = None
    img_start: float = 0.0
    img_end: float = 0.0

    def to_json(self) -> dict:
        return {"t": round(self.t, 3), "tag": self.tag,
                "sfx": self.sfx.rel if self.sfx else None, "sfx_start": round(self.sfx_start, 3),
                "sfx_len": round(self.sfx_len, 3),
                "img": self.img.rel if self.img else None}


def _choose(items: list, used: set[str], rng: random.Random):
    fresh = [x for x in items if x.rel not in used]
    pick = rng.choice(fresh or items)
    used.add(pick.rel)
    return pick


def place_beats(beats: list[tuple[float, str]], clip_dur: float, lib: Library, cfg, seed: str) -> list[Placed]:
    """beats: (clip-relative time, tag). Drops beats too close to the clip edges or to each other, caps the
    count, picks assets deterministically from `seed`, aligns each sound's hit on the beat and cuts it short
    (with a fade) where the next sound starts or the clip ends."""
    rng = random.Random(seed)
    lo, hi = cfg.edge_margin_s, clip_dur - cfg.edge_margin_s
    kept: list[tuple[float, str]] = []
    for t, tag in sorted(beats):
        if not lo <= t <= hi:
            continue
        if kept and t - kept[-1][0] < cfg.min_gap_s:
            continue
        kept.append((t, tag))
    kept = kept[: cfg.max_per_clip]
    used: set[str] = set()
    out: list[Placed] = []
    for t, tag in kept:
        p = Placed(t, tag)
        sounds = lib.sfx.get(tag) or lib.sfx.get("generic") or []
        if sounds:
            s = _choose(sounds, used, rng)
            start = t - (s.hit_s - s.in_s)
            p.sfx, p.sfx_from, p.sfx_start = s, s.in_s, start
            if start < 0:  # build-up longer than the time before the beat: skip into the sound
                p.sfx_from, p.sfx_start = s.in_s - start, 0.0
            p.sfx_len = s.out_s - p.sfx_from
        images = lib.img.get(tag) or lib.img.get("generic") or []
        if images:
            p.img = _choose(images, used, rng)
            p.img_start, p.img_end = max(0.0, t - 0.03), min(clip_dur, t + cfg.img_dur_s)
        out.append(p)
    with_sfx = [p for p in out if p.sfx]
    for i, p in enumerate(with_sfx):
        limit = min(cfg.max_sfx_s, clip_dur - p.sfx_start)
        if i + 1 < len(with_sfx):
            limit = min(limit, with_sfx[i + 1].sfx_start - p.sfx_start)
        if p.sfx_len > limit:
            p.sfx_len, p.sfx_fade = max(0.05, limit), min(cfg.cut_fade_s, max(0.05, limit) / 3)
        else:
            p.sfx_fade = min(0.03, p.sfx_len / 3)
    return out


# ----------------------------------------------------------------------------- ffmpeg

def ffmpeg_inputs(placed: list[Placed], first_index: int) -> tuple[list[str], dict[int, int], dict[int, int]]:
    """Extra `-i` args for the placed assets → (args, {beat i: sfx input index}, {beat i: img input index})."""
    args: list[str] = []
    sfx_idx: dict[int, int] = {}
    img_idx: dict[int, int] = {}
    n = first_index
    for i, p in enumerate(placed):
        if p.sfx:
            args += ["-i", str(p.sfx.path)]
            sfx_idx[i] = n
            n += 1
        if p.img:
            span = f"{p.img_end - p.img_start + 0.1:.3f}"
            if p.img.path.suffix.lower() == ".gif":
                args += ["-ignore_loop", "0", "-t", span, "-i", str(p.img.path)]
            else:
                args += ["-loop", "1", "-t", span, "-i", str(p.img.path)]
            img_idx[i] = n
            n += 1
    return args, sfx_idx, img_idx


def video_overlays(placed: list[Placed], img_idx: dict[int, int], src: str, dst: str, cfg, width: int) -> str:
    """Filtergraph overlaying each image over [src] during its beat → [dst]; '' when there are none."""
    if not img_idx:
        return ""
    parts = []
    cur = src
    w = round(width * cfg.img_width_frac / 2) * 2
    items = list(img_idx.items())
    for k, (i, n) in enumerate(items):
        p = placed[i]
        nxt = dst if k == len(items) - 1 else f"bv{k}"
        parts.append(f"[{n}:v]scale={w}:-2,format=rgba,setpts=PTS-STARTPTS+{p.img_start:.3f}/TB[bi{k}]")
        parts.append(f"[{cur}][bi{k}]overlay=x=(W-w)/2:y={cfg.img_center_y}-h/2:eof_action=pass"
                     f":enable='between(t,{p.img_start:.3f},{p.img_end:.3f})'[{nxt}]")
        cur = nxt
    return ";".join(parts)


def audio_mix(placed: list[Placed], sfx_idx: dict[int, int], src: str, dst: str, cfg) -> str:
    """Filtergraph mixing each trimmed, levelled sound into [src] (ducked while sounds play) → [dst]."""
    if not sfx_idx:
        return ""
    parts = []
    spans = "+".join(f"between(t,{placed[i].sfx_start:.3f},{placed[i].sfx_start + placed[i].sfx_len:.3f})"
                     for i in sfx_idx)
    parts.append(f"[{src}]volume=volume={cfg.duck_db}dB:enable='{spans}'[bduck]")
    labels = ["[bduck]"]
    for k, (i, n) in enumerate(sfx_idx.items()):
        p = placed[i]
        gain = min(max(cfg.sfx_rms_db - p.sfx.rms_db, -24.0), 24.0) + cfg.sfx_gain_db
        ms = int(round(p.sfx_start * 1000))
        parts.append(f"[{n}:a]atrim=start={p.sfx_from:.3f}:duration={p.sfx_len:.3f},asetpts=PTS-STARTPTS,"
                     f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,volume={gain:.2f}dB,"
                     f"afade=t=out:st={max(0.0, p.sfx_len - p.sfx_fade):.3f}:d={p.sfx_fade:.3f},"
                     f"adelay={ms}:all=1[bs{k}]")
        labels.append(f"[bs{k}]")
    parts.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:duration=first,"
                 f"alimiter=limit={10 ** (cfg.limiter_db / 20):.4f}:latency=1[{dst}]")
    return ";".join(parts)


def preview(root: Path, out_dir: Path, gap_s: float = 0.7) -> list[Path]:
    """One WAV per tag: every sound trimmed and levelled as the renderer plays it, with a gap between them."""
    lib = load_library(root)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    sr = 48000
    for tag, sounds in lib.sfx.items():
        chunks = []
        for s in sounds:
            seg = decode_mono(s.path, sr)[int(s.in_s * sr): int(s.out_s * sr)].astype(np.float64)
            chunks += [seg * 10 ** ((-16.0 - s.rms_db) / 20), np.zeros(int(gap_s * sr))]
        y = np.clip(np.concatenate(chunks), -1, 1).astype(np.float32)
        p = out_dir / f"{tag}.wav"
        media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "f32le",
                   "-ar", str(sr), "-ac", "1", "-i", "-", p], input=y.tobytes(), timeout=120)
        written.append(p)
    return written
