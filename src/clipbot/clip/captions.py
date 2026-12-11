"""ASS captions (SPEC §7.3): animated per-word highlight, chunking, width auto-shrink, hook banner."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

from ..config import FONTS_DIR, CaptionsCfg

W, H = 1080, 1920
PUNCT_RE = re.compile(r"[.,!?;:…]$")


def ass_color(hex_rgb: str, alpha: int = 0) -> str:
    h = hex_rgb.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_time(t: float) -> str:
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def ass_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


@lru_cache(maxsize=8)
def font_info(stem: str) -> tuple[str, Path]:
    """(family name libass matches, path)."""
    p = FONTS_DIR / f"{stem}.ttf"
    from fontTools.ttLib import TTFont

    f = TTFont(p)
    fam = f["name"].getDebugName(1) or stem
    return fam, p


@lru_cache(maxsize=64)
def _pil_font(path: str, ass_size: int) -> ImageFont.FreeTypeFont:
    """Pillow font scaled like libass: ASS Fontsize = ascent + descent (VSFilter/libass semantics)."""
    probe = ImageFont.truetype(path, 1000)
    asc, desc = probe.getmetrics()
    em = ass_size * 1000 / (asc + desc)
    return ImageFont.truetype(path, max(1, round(em)))


def text_width(text: str, stem: str, size: int, outline: float = 0, scale: float = 1.0) -> float:
    _, p = font_info(stem)
    return (_pil_font(str(p), size).getlength(text) + 2 * outline) * scale


@dataclass
class Word:
    start: float
    end: float
    text: str


def clean_words(words: list[dict], min_prob: float, censor: bool, censor_list: list[str]) -> list[Word]:
    out = []
    bad = {w.lower() for w in censor_list}
    for w in words:
        t = w["word"].strip()
        if not t or w.get("prob", 1.0) < min_prob:
            continue
        if censor:
            core = re.sub(r"[^\w']", "", t)
            if core.lower() in bad and core:
                t = t.replace(core, core[0] + "*" * (len(core) - 1))  # first letter + *, punctuation kept
        out.append(Word(float(w["start"]), float(w["end"]), t.upper()))
    return out


def chunk_words(words: list[Word], max_words: int, max_chars: int, pause_s: float) -> list[list[Word]]:
    chunks: list[list[Word]] = []
    cur: list[Word] = []
    for i, w in enumerate(words):
        if cur:
            text_len = len(" ".join(x.text for x in cur + [w]))
            gap = w.start - cur[-1].end
            if len(cur) >= max_words or text_len > max_chars or gap > pause_s or PUNCT_RE.search(cur[-1].text):
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def wrap_hook(text: str, width: int = 20, max_lines: int = 2) -> str:
    words = text.upper().split()
    lines: list[str] = []
    cur = ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1:])]
    return "\\N".join(ass_escape(x) for x in lines)


HOOK_BOX_PAD = 18  # the Hook style's box outline: padding around the text


def hook_box_bottom(hook_text: str | None, cfg: CaptionsCfg) -> int | None:
    """Lowest pixel row of the hook banner (centred on hook_y, lines x hook_size tall plus the box padding;
    within 2 px of libass's render), or None without a hook."""
    if not hook_text:
        return None
    n = wrap_hook(hook_text, cfg.hook_wrap_chars).count("\\N") + 1
    return round(cfg.hook_y + (n * cfg.hook_size + 2 * HOOK_BOX_PAD) / 2)


def build_ass(words: list[dict], duration: float, cfg: CaptionsCfg, caption_y: int, hook_text: str | None,
              min_prob: float = 0.25) -> tuple[str, dict]:
    word_fam, _ = font_info(cfg.font)
    hook_fam, _ = font_info(cfg.hook_font)
    hl = ass_color(cfg.highlight)
    white = "&H00FFFFFF"
    outline, shadow = 9, 3
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Word,{word_fam},{cfg.size},{white},{white},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{outline},{shadow},5,{cfg.side_margin_px},{cfg.side_margin_px},0,1
Style: Hook,{hook_fam},{cfg.hook_size},&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,{HOOK_BOX_PAD},0,5,{cfg.side_margin_px},{cfg.side_margin_px},0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    stats = {"chunks": 0, "events": 0, "shrunk_chunks": 0, "max_chunk_px": 0.0, "min_font": cfg.size}
    if hook_text:
        events.append(f"Dialogue: 1,{ass_time(0)},{ass_time(duration)},Hook,,0,0,0,,"
                      f"{{\\an5\\pos({W // 2},{cfg.hook_y})\\fscx80\\fscy80\\t(0,150,\\fscx100\\fscy100)}}"
                      f"{wrap_hook(hook_text, cfg.hook_wrap_chars)}")
    ws = clean_words(words, min_prob, cfg.censor, cfg.censor_list)
    chunks = chunk_words(ws, cfg.max_words, cfg.max_chars, cfg.pause_break_s)
    max_w = cfg.max_width_px
    for ci, ch in enumerate(chunks):
        c0 = max(0.0, ch[0].start)
        nxt = chunks[ci + 1][0].start if ci + 1 < len(chunks) else duration
        c1 = min(max(ch[-1].end, c0 + 0.05) + cfg.linger_s, nxt, duration)
        if c1 <= c0:
            continue
        text = " ".join(w.text for w in ch)
        size = cfg.size
        while size > 40 and text_width(text, cfg.font, size, outline, 1.08) > max_w:  # 108% = pop peak
            size -= 2
        width = text_width(text, cfg.font, size, outline, 1.08)
        if size != cfg.size:
            stats["shrunk_chunks"] += 1
        stats["max_chunk_px"] = max(stats["max_chunk_px"], round(width, 1))
        stats["min_font"] = min(stats["min_font"], size)
        fs = f"\\fs{size}" if size != cfg.size else ""
        for wi, w in enumerate(ch):
            e0 = c0 if wi == 0 else max(c0, w.start)
            e1 = c1 if wi == len(ch) - 1 else max(e0 + 0.01, min(ch[wi + 1].start, c1))
            if e1 <= e0:
                continue
            parts = []
            for wj, x in enumerate(ch):
                col = hl if wj == wi else white
                alpha = "\\alpha&HFF&" if cfg.reveal_words and wj > wi else "\\alpha&H00&"  # not yet spoken: hidden
                parts.append(f"{{\\c{col}{alpha}}}{ass_escape(x.text)}")
            pop = "\\fscx80\\fscy80\\t(0,70,\\fscx108\\fscy108)\\t(70,140,\\fscx100\\fscy100)" if wi == 0 else ""
            events.append(f"Dialogue: 0,{ass_time(e0)},{ass_time(e1)},Word,,0,0,0,,"
                          f"{{\\an5\\pos({W // 2},{caption_y}){fs}{pop}}}" + " ".join(parts))
            stats["events"] += 1
        stats["chunks"] += 1
    return header + "\n".join(events) + "\n", stats
