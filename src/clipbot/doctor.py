"""`clipbot doctor`: environment checks. Exit code 0 iff no FAIL."""
from __future__ import annotations

import asyncio
import importlib.metadata as md
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import media
from .config import FONTS_DIR, LEXICON_PATH, Settings

OK, WARN, FAIL, INFO = "OK", "WARN", "FAIL", "INFO"


@dataclass
class Check:
    name: str
    status: str
    detail: str


def _ver(pkg: str) -> str:
    try:
        return md.version(pkg)
    except md.PackageNotFoundError:
        return "missing"


def check_python() -> Check:
    v = sys.version_info
    st = OK if (v.major, v.minor) == (3, 12) else WARN
    return Check("python", st, f"{platform.python_version()} ({sys.executable})")


def check_ffmpeg() -> list[Check]:
    out: list[Check] = []
    p = media.find_tool("ffmpeg")
    if not p:
        return [Check("ffmpeg", FAIL, "not found; winget install Gyan.FFmpeg / brew install ffmpeg / apt install ffmpeg")]
    line, ver = media.ffmpeg_version()
    out.append(Check("ffmpeg", OK if ver >= (6, 0) else FAIL, f"{line} @ {p}"))
    out.append(Check("ffprobe", OK if media.find_tool("ffprobe") else FAIL, str(media.find_tool("ffprobe"))))
    bc = media.ffmpeg_buildconf()
    libass = media.has_filter("subtitles") and media.has_filter("ass") and "--enable-libass" in bc
    out.append(Check("ffmpeg libass", OK if libass else FAIL, "subtitles/ass filters" if libass else "missing"))
    ft = "--enable-libfreetype" in bc
    out.append(Check("ffmpeg libfreetype", OK if ft else FAIL, "enabled" if ft else "missing"))
    x264 = media.has_encoder("libx264")
    out.append(Check("ffmpeg libx264", OK if x264 else FAIL, "present" if x264 else "missing"))
    ln = media.has_filter("loudnorm")
    out.append(Check("ffmpeg loudnorm", OK if ln else FAIL, "present" if ln else "missing"))
    return out


def check_encoder(pref: str) -> Check:
    try:
        enc, results = media.detect_encoder(pref)
    except Exception as e:
        return Check("encoder", FAIL, str(e))
    tried = ", ".join(f"{k}={v}" for k, v in results.items())
    return Check("encoder", OK, f"{enc.name}  [{tried}]")


def check_fonts(s: Settings) -> list[Check]:
    from PIL import ImageFont

    out = []
    for stem in (s.captions.font, s.captions.hook_font):
        p = FONTS_DIR / f"{stem}.ttf"
        if not p.exists():
            out.append(Check(f"font {stem}", FAIL, f"missing {p}"))
            continue
        fam, style = ImageFont.truetype(str(p), 40).getname()
        out.append(Check(f"font {stem}", OK, f"family='{fam}' style='{style}'"))
    ofl = FONTS_DIR / "OFL.txt"
    out.append(Check("font license", OK if ofl.exists() else WARN, str(ofl)))
    out.append(Check("lexicon", OK if LEXICON_PATH.exists() else FAIL, str(LEXICON_PATH)))
    return out


def check_ytdlp(s: Settings, update: bool) -> list[Check]:
    out = []
    if update:
        uv = shutil.which("uv")
        cmd = ([uv, "pip", "install", "--python", sys.executable, "-U", "yt-dlp[default]"] if uv
               else [sys.executable, "-m", "pip", "install", "-U", "yt-dlp[default]"])
        cp = subprocess.run(cmd, capture_output=True, text=True)
        out.append(Check("yt-dlp update", OK if cp.returncode == 0 else FAIL,
                         (cp.stdout + cp.stderr).strip().splitlines()[-1] if (cp.stdout + cp.stderr).strip() else "done"))
        out.append(Check("yt-dlp pin", INFO, "pyproject pins yt-dlp; bump the pin so `uv sync` keeps the update"))
    import importlib

    import yt_dlp.version

    importlib.reload(yt_dlp.version)
    out.append(Check("yt-dlp", OK, f"{yt_dlp.version.__version__} (ejs {_ver('yt-dlp-ejs')})"))
    from .youtube import js_runtimes

    js = js_runtimes()
    out.append(Check("yt-dlp js runtime", OK if js else WARN,
                     ", ".join(js) if js else "none (install deno or node for YouTube signature solving)"))
    out.append(Check("chat-downloader", OK if _ver("chat-downloader") != "missing" else FAIL, _ver("chat-downloader")))
    ck = s.ingest.cookies_file
    out.append(Check("cookies", INFO, f"{ck} present (used)" if ck.is_file() else f"{ck} absent (only needed on bot-check)"))
    return out


def check_youtube(s: Settings) -> list[Check]:
    from .youtube import BotCheckError, channel_live_video, ydl_opts

    from .kick import kick_slug
    from .twitch import twitch_login

    out = []
    opts = ydl_opts(s.ingest.cookies_file, s.ingest.proxy)
    for ch in s.channels:
        if kick_slug(ch) or twitch_login(ch):  # checked by check_kick / check_twitch
            continue
        t = time.time()
        try:
            live = channel_live_video(ch, opts)
            st = f"LIVE video_id={live[0]}" if live else "not live"
            out.append(Check(f"youtube {ch}", OK, f"{st} ({time.time() - t:.1f}s)"))
        except BotCheckError:
            out.append(Check(f"youtube {ch}", FAIL, "bot-check: export cookies to secrets/cookies.txt (Netscape)"))
        except Exception as e:
            out.append(Check(f"youtube {ch}", WARN, f"{type(e).__name__}: {str(e)[:200]}"))
    return out


def check_kick(s: Settings) -> list[Check]:
    from .kick import channel_live, kick_slug

    out = []
    for ch in s.channels:
        slug = kick_slug(ch)
        if not slug:
            continue
        t = time.time()
        try:
            live = channel_live(slug, s.ingest.proxy)
            st = f"LIVE {live.video_id} ({live.viewers} viewers)" if live else "not live"
            out.append(Check(f"kick {slug}", OK, f"{st} ({time.time() - t:.1f}s)"))
        except Exception as e:  # noqa: BLE001
            out.append(Check(f"kick {slug}", WARN, f"{type(e).__name__}: {str(e)[:200]}"))
    return out


def check_twitch(s: Settings) -> list[Check]:
    """Live check per twitch:<login>; for a live channel also the playback token + master playlist."""
    from . import twitch

    out = []
    for ch in s.channels:
        login = twitch.twitch_login(ch)
        if not login:
            continue
        t = time.time()
        try:
            live = twitch.channel_live(login, s.ingest.proxy)
            if live is None:
                out.append(Check(f"twitch {login}", OK, f"not live ({time.time() - t:.1f}s)"))
                continue
            import httpx
            import m3u8

            from .ingest.hls import pick_variant, variant_desc

            url = twitch.playback_url(login, s.ingest.proxy)
            r = httpx.get(url, headers={"User-Agent": twitch.UA}, timeout=20, proxy=s.ingest.proxy)
            r.raise_for_status()
            v = pick_variant(m3u8.loads(r.text, uri=url), s.ingest.max_height)
            vod = f", VOD {live.vod_id}" if live.vod_id else ", no VOD archive"
            out.append(Check(f"twitch {login}", OK, f"LIVE {live.video_id} ({live.viewers} viewers), "
                                                   f"{variant_desc(v) if v else '?'}{vod} ({time.time() - t:.1f}s)"))
        except Exception as e:  # noqa: BLE001
            out.append(Check(f"twitch {login}", WARN, f"{type(e).__name__}: {str(e)[:200]}"))
    return out


def check_asr(s: Settings, load_model: bool) -> list[Check]:
    from . import gpu

    out = []
    dlls = gpu.setup_cuda_dlls()
    n = gpu.cuda_device_count()
    out.append(Check("cuda", OK if n else WARN, f"{n} device(s); dll dirs: {len(dlls)}" if n else "no CUDA device; CPU ASR"))
    model, device, ct = gpu.pick_asr(s.asr.model, s.asr.device, s.asr.compute_type)
    if not load_model:
        out.append(Check("asr", INFO, f"{model} on {device}/{ct} (not loaded: --quick)"))
        return out
    try:
        import numpy as np

        t = time.time()
        m = gpu.load_whisper(model, device, ct)
        tl = time.time() - t
        sr = 16000
        tt = np.arange(sr * 2) / sr
        audio = (0.1 * np.sin(2 * np.pi * 440 * tt)).astype(np.float32)
        t = time.time()
        segs, _ = m.transcribe(audio, word_timestamps=True, vad_filter=False, language="en")
        list(segs)
        out.append(Check("asr", OK, f"{model} on {m.model.device}/{ct}: load {tl:.1f}s, 2s test {time.time() - t:.2f}s"))
    except Exception as e:
        out.append(Check("asr", FAIL, f"{model} on {device}: {type(e).__name__}: {e}"))
    return out


def check_claude(s: Settings, ping: bool) -> list[Check]:
    out = []
    b = s.judge.backend
    out.append(Check("judge backend", INFO, f"{b} (claude-agent-sdk {_ver('claude-agent-sdk')}, anthropic {_ver('anthropic')})"))
    if b == "api":
        st = OK if os.environ.get("ANTHROPIC_API_KEY") else FAIL
        out.append(Check("anthropic auth", st, "ANTHROPIC_API_KEY set" if st == OK else "ANTHROPIC_API_KEY missing"))
        return out
    from .claude_env import auth_status, bundled_cli, sanitize_env_for_claude_code

    had_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    removed = sanitize_env_for_claude_code()
    if had_key:
        out.append(Check("api key", INFO, "ANTHROPIC_API_KEY ignored for claude_code backend (no per-token billing)"))
    if removed:
        out.append(Check("env", INFO, f"stripped {len(removed)} host/billing vars for the judge subprocess"))
    st = auth_status()
    logged = bool(st.get("loggedIn"))
    method = st.get("authMethod")
    sub_ok = logged and method not in (None, "none", "api_key", "apiKey")
    detail = f"cli {bundled_cli().name if bundled_cli() else '?'}: loggedIn={logged} authMethod={method}"
    if st.get("subscriptionType"):
        detail += f" subscription={st.get('subscriptionType')}"
    if st.get("error"):
        detail += f" error={st['error'][:200]}"
    out.append(Check("claude login", OK if sub_ok else FAIL, detail + ("" if sub_ok else "  -> run: claude auth login")))
    if sub_ok and ping:
        out.append(_judge_ping(s))
    return out


def _judge_ping(s: Settings) -> Check:
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    schema = {"type": "object", "properties": {"pong": {"type": "boolean"}}, "required": ["pong"],
              "additionalProperties": False}

    async def go():
        opts = ClaudeAgentOptions(model=s.judge.sdk_model, tools=[], allowed_tools=[], max_turns=2,
                                  output_format={"type": "json_schema", "schema": schema}, setting_sources=[])
        res = None
        async for m in query(prompt="Reply with pong=true.", options=opts):
            if isinstance(m, ResultMessage):
                res = m
        return res

    t = time.time()
    try:
        res = asyncio.run(asyncio.wait_for(go(), 120))
    except Exception as e:
        return Check("judge ping", FAIL, f"{type(e).__name__}: {e}")
    dt = time.time() - t
    if res is None or res.is_error or not (res.structured_output or {}).get("pong"):
        return Check("judge ping", FAIL, f"result={getattr(res, 'subtype', None)} errors={getattr(res, 'errors', None)}")
    mu = res.model_usage or {}
    models = ", ".join(
        f"{k}(out={(v.get('outputTokens') if isinstance(v, dict) else getattr(v, 'output_tokens', '?'))})"
        for k, v in mu.items()) or s.judge.sdk_model
    return Check("judge ping", OK, f"structured output ok in {dt:.1f}s; models: {models}")


def check_disk(s: Settings) -> Check:
    p = s.resolve(s.output_dir)
    probe_dir = p if p.exists() else Path.cwd()
    free = shutil.disk_usage(probe_dir).free / 1e9
    return Check("disk free", OK if free >= 20 else WARN, f"{free:.0f} GB at {probe_dir}")


def run_doctor(s: Settings, update: bool = False, quick: bool = False) -> tuple[list[Check], dict]:
    checks: list[Check] = [check_python()]
    checks += check_ffmpeg()
    if media.find_tool("ffmpeg"):
        checks.append(check_encoder(s.render.encoder))
    checks += check_fonts(s)
    checks += check_ytdlp(s, update)
    if not quick:
        checks += check_youtube(s)
        checks += check_kick(s)
        checks += check_twitch(s)
    checks += check_asr(s, load_model=not quick)
    checks += check_claude(s, ping=not quick)
    checks.append(check_disk(s))
    summary = {c.name: {"status": c.status, "detail": c.detail} for c in checks}
    return checks, summary


def print_checks(checks: list[Check]) -> None:
    w = max(len(c.name) for c in checks)
    for c in checks:
        print(f"[{c.status:>4}] {c.name:<{w}}  {c.detail}")
    n_fail = sum(c.status == FAIL for c in checks)
    n_warn = sum(c.status == WARN for c in checks)
    print(f"\ndoctor: {'PASS' if n_fail == 0 else 'FAIL'} ({n_fail} fail, {n_warn} warn)")
