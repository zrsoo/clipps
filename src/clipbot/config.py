"""Settings: clipbot.yaml + CLIPBOT_* env (nested with __), validated by pydantic."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"
LEXICON_PATH = ASSETS_DIR / "lexicon.yaml"
PROMPTS_DIR = Path(__file__).resolve().parent / "clip" / "prompts"


class WatchCfg(BaseModel):
    poll_s: float = 45.0
    session_end_grace_s: float = 300.0  # 5 min of failed reconnects ends a session


class BufferCfg(BaseModel):
    dir: Path = Path("buffer")
    retain_s: float = 600.0
    segment_s: float = 2.0
    min_coverage: float = 0.90
    # A window under min_coverage (a Twitch ad break inside a round) is cut from its longest unbroken stretch
    # instead, when that stretch is at least this long. 0 = reject such windows.
    min_run_s: float = 120.0


class IngestCfg(BaseModel):
    max_height: int = 1080
    cookies_file: Path = Path("secrets/cookies.txt")
    proxy: str | None = None
    backoff_min_s: float = 2.0
    backoff_max_s: float = 60.0
    chat_unavailable_after_s: float = 60.0


class LagCfg(BaseModel):
    refine_every_s: float = 120.0
    window_s: float = 600.0
    min_corr: float = 0.15
    ema_alpha: float = 0.3
    clamp_min_s: float = 2.0
    clamp_max_s: float = 45.0
    replay_max_lag_s: float = 15.0
    replay_reaction_prior_s: float = 3.0


class DetectCfg(BaseModel):
    weights: dict[str, float] = Field(
        # tuned in M2 on the eval set (eval/history.md); spec's initial guess was 0.40/0.35/0.20/0.05, hi 3.0
        default_factory=lambda: {"n_authors": 0.10, "react": 0.40, "loud": 0.45, "sc_usd": 0.05}
    )
    trigger_hi: float = 1.0
    trigger_lo: float = 0.5
    onset_level: float = 0.5
    peak_max_s: float = 20.0
    cooldown_s: float = 30.0
    warmup_s: float = 180.0
    max_candidates_per_hour: int = 40
    over_cap_step: float = 0.25
    over_cap_decay_s: float = 600.0
    pre_s: float = 30.0
    post_s: float = 10.0
    max_window_s: float = 60.0
    ready_margin_s: float = 2.0
    reaction_prior_s: float = 4.0
    z_window_s: float = 300.0
    z_exclude_s: float = 15.0
    chat_smooth_s: int = 5
    audio_smooth_s: int = 3
    audio_only_threshold_bump: float = 1.0
    max_queue: int = 5
    lag: LagCfg = Field(default_factory=LagCfg)


class PriceCfg(BaseModel):
    input: float = 4.0
    output: float = 20.0
    cache_read: float = 0.20


class JudgeCfg(BaseModel):
    backend: Literal["claude_code", "api"] = "claude_code"
    model: str = "claude-opus-5-5"  # api backend
    sdk_model: str = "opus"  # claude_code backend
    effort: Literal["low", "medium", "high", "max"] = "medium"
    min_score: int = 7
    dedupe_min_overlap_s: float = 10.0  # accepted clip sharing >= this many seconds with an earlier one → duplicate
    min_len_s: float = 10.0
    max_len_s: float = 20.0
    max_calls_per_hour: int = 40
    max_usd_per_day: float = 15.0
    price_per_mtok: PriceCfg = Field(default_factory=PriceCfg)
    timeout_s: float = 90.0
    sdk_timeout_s: float = 180.0
    n_frames: int = 10
    frame_width: int = 640
    frame_quality: int = 80
    max_chat_msgs: int = 150
    recent_titles: int = 5

    @field_validator("max_len_s")
    @classmethod
    def _max_len(cls, v: float) -> float:
        # Shorts, Reels and TikTok take up to 3 min; X caps accounts without Premium at 140 s
        if not 5 <= v <= 140:
            raise ValueError("judge.max_len_s must be within [5, 140]")
        return v


class AsrCfg(BaseModel):
    model: str = "auto"  # auto | any faster-whisper model name
    device: str = "auto"  # auto | cuda | cpu
    compute_type: str = "auto"
    min_word_prob: float = 0.25


class QueueCfg(BaseModel):
    """Hand-off to the post queue (src/clipbot/post_queue.py). Applies only to clips rendered into output_dir,
    not to eval runs or `replay --out`."""
    auto_queue: bool = True  # clips that clear judge.min_score are queued for posting, approved
    review_min_score: int | None = 6  # near misses (this score up to judge.min_score) render into review_dir
    review_dir: Path = Path("review")


class RenderCfg(BaseModel):
    encoder: str = "auto"
    # auto: the judge picks per clip (center_crop when the subject fits a 9:16 middle crop, else fill_blur,
    # which keeps the whole 16:9 frame); or force one layout for every clip. stack: the facecam box on top and
    # the main box (game/app) under it, each full width at its own aspect (for streams with a fixed screen
    # layout; set it per channel with the two boxes, never left to the judge)
    layout: Literal["auto", "center_crop", "fill_blur", "stack"] = "auto"
    stack_cam: tuple[float, float, float, float] = (0.77, 0.0, 0.23, 0.31)  # x, y, w, h as fractions of the frame
    stack_main: tuple[float, float, float, float] = (0.008, 0.0, 0.749, 1.0)
    stack_top_px: int = 200  # cam's top row (below the apps' top bar); the hook banner sits over the cam's top
    fps_max: int = 60
    fg_zoom: float = 1.15
    fg_center_y: int = 860
    center_bias_x: float = 0.0
    keep_rejected_raw: bool = False
    crf: int = 20
    x264_preset: str = "medium"
    hw_bitrate: str = "12M"
    hw_maxrate: str = "18M"
    hw_bufsize: str = "24M"
    audio_fade_s: float = 0.15
    loudnorm_i: float = -14.0
    loudnorm_tp: float = -1.0
    loudnorm_lra: float = 11.0
    # our social avatar, bottom-center on top of everything (scripts/make_watermark.py builds it). Left off clips
    # that match a campaign in the post queue: Reach's rules say "Logos of any kind are not allowed".
    watermark: Path | None = ASSETS_DIR / "brand" / "watermark.png"
    watermark_size_px: int = 140  # diameter on the 1080x1920 frame
    watermark_opacity: float = 0.5
    # bottom: centred, watermark_bottom_px above the bottom edge; under_hook: centred, watermark_gap_px under the
    # hook title banner (where the hook would sit when a clip has none)
    watermark_position: Literal["bottom", "under_hook"] = "bottom"
    watermark_bottom_px: int = 130  # gap between the circle and the bottom edge (clears creator tags like ISHOWSPEED)
    watermark_gap_px: int = 20  # gap between the hook banner and the circle
    watermark_campaign_clips: bool = False  # True also watermarks campaign clips (risks a Reach strike)


class BeatsCfg(BaseModel):
    """Meme sound effects / overlay images on the reaction beats the judge marks (assets/beats/README.md)."""
    enabled: bool = True
    dir: Path = ASSETS_DIR / "beats"
    max_per_clip: int = 5
    min_gap_s: float = 1.5  # beats closer than this to the previous one are dropped
    edge_margin_s: float = 0.3  # no beats in the first/last this many seconds of the clip
    max_sfx_s: float = 4.0  # safety cap on one sound's play time (it's also cut where the next one starts)
    cut_fade_s: float = 0.12  # fade when a sound is cut short
    sfx_rms_db: float = -16.0  # every sound is levelled to this loudness (dBFS RMS of its trimmed part)
    sfx_gain_db: float = 0.0  # then this extra gain on top
    duck_db: float = -6.0  # stream audio level change while a sound plays
    limiter_db: float = -1.0  # final peak limit after mixing
    img_dur_s: float = 0.5  # overlay image on-screen time from the beat
    img_width_frac: float = 0.55  # overlay width as a fraction of the 1080 px frame
    img_center_y: int = 760  # overlay vertical center (hook banner is at ~250, captions at ~1380)


class EffectsCfg(BaseModel):
    """Zoom punches on beats and the judge's speed span (clip/fx.py)."""
    zoom_enabled: bool = False  # off by default: punches on every beat read as twitchy
    zoom_amount: float = 0.15  # punch peak: 1.15x
    zoom_attack_s: float = 0.06  # time to reach the peak
    zoom_decay_s: float = 0.18  # ease-back time constant
    zoom_center_y: float = 0.42  # zoom anchor as a fraction of frame height (faces sit a bit above center)
    speed_enabled: bool = True
    slow_factor: float = 0.7  # slow_deep playback speed (tape-style: pitch drops with it)
    fast_factor: float = 1.5  # chipmunk playback speed (pitch rises with it)
    slow_zoom: float = 0.12  # slow zoom-in across a slow_deep span (0 = off)
    min_span_s: float = 0.6
    max_span_s: float = 4.0
    snap_s: float = 0.4  # span edges snap to word boundaries within this distance
    edge_margin_s: float = 0.3
    max_clip_s: float = 59.0  # drop the speed span if the warped clip would exceed this (Shorts limit)


class CaptionsCfg(BaseModel):
    font: str = "Montserrat-Black"  # file stem in assets/fonts
    size: int = 96
    highlight: str = "#FFE600"
    max_words: int = 3
    max_chars: int = 18
    pause_break_s: float = 0.35
    # each word of a chunk appears when it's spoken (later words are invisible placeholders, so the line doesn't
    # shift); off: the whole chunk shows at its first word, so viewers read up to max_words-1 words ahead
    reveal_words: bool = False
    linger_s: float = 0.25
    max_width_px: int = 900
    side_margin_px: int = 90
    center_crop_y: int = 1380
    fill_blur_gap_px: int = 140
    censor: bool = False
    censor_list: list[str] = Field(default_factory=list)
    hook_font: str = "Montserrat-ExtraBold"
    hook_size: int = 64
    hook_y: int = 250
    hook_wrap_chars: int = 20
    fallback_font: str = "NotoSans-Bold"  # non-Latin scripts, used if present


class RoundsCfg(BaseModel):
    """`rounds` clip method (docs/clip-methods.md): one clip per customer round of a store roleplay."""
    asr_chunk_s: float = 30.0  # rolling transcript: transcribe the buffer in chunks this long
    asr_overlap_s: float = 3.0  # each chunk re-reads this much of the previous one (words cut at the edge)
    asr_tail_s: float = 1.5  # segments ending this close to a chunk's end wait for the next chunk
    min_round_s: float = 45.0  # edges closer than this to the previous edge are merged into it
    max_round_s: float = 720.0  # no edge for this long: emit the window anyway (the judge rejects incomplete rounds)
    pre_s: float = 20.0  # window margin before the previous edge
    post_s: float = 10.0  # ... and after this edge
    max_window_s: float = 900.0
    # an utterance that is just this (her "next!") ends a round
    end_re: str = r"^\W*(next|next customer|next person|next in line|next please)\W*$"
    # a greeting starts one (when far enough from the previous edge)
    start_re: str = (r"\b(welcome to|hi,? welcome|hello,? welcome|welcome,? welcome|what can i get (you|for you)|"
                     r"what would you like|how can i help you)\b")


class ChannelSettingsCfg(BaseModel):
    method: str = "moment"
    when_title: str | None = None  # regex on the stream title; no match → moment (overrides still apply)
    overrides: dict[str, Any] = Field(default_factory=dict)  # settings sections, e.g. {beats: {enabled: false}}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CLIPBOT_", env_nested_delimiter="__", extra="ignore")

    channels: list[str] = Field(default_factory=lambda: ["@IShowSpeed", "@adinross"])
    output_dir: Path = Path("clips")
    cache_dir: Path = Path("cache")
    # replayed VODs (cache/<key>.*) are deleted this many days after the replay that clipped them; 0 keeps them
    cache_retention_days: float = 2.0
    logs_dir: Path = Path("logs")
    ffmpeg_path: Path | None = None
    workers: int | Literal["auto"] = "auto"
    watch: WatchCfg = Field(default_factory=WatchCfg)
    buffer: BufferCfg = Field(default_factory=BufferCfg)
    ingest: IngestCfg = Field(default_factory=IngestCfg)
    detect: DetectCfg = Field(default_factory=DetectCfg)
    judge: JudgeCfg = Field(default_factory=JudgeCfg)
    asr: AsrCfg = Field(default_factory=AsrCfg)
    render: RenderCfg = Field(default_factory=RenderCfg)
    captions: CaptionsCfg = Field(default_factory=CaptionsCfg)
    beats: BeatsCfg = Field(default_factory=BeatsCfg)
    effects: EffectsCfg = Field(default_factory=EffectsCfg)
    queue: QueueCfg = Field(default_factory=QueueCfg)
    rounds: RoundsCfg = Field(default_factory=RoundsCfg)
    # clip method per channel (docs/clip-methods.md); keys are channel entries as in `channels`
    channel_settings: dict[str, ChannelSettingsCfg] = Field(default_factory=dict)
    methods: dict[str, dict[str, Any]] = Field(default_factory=dict)  # per-method settings overrides

    _yaml_path: Path | None = None
    method: str = "moment"  # the clip method this Settings object was built for (settings_for)

    @field_validator("channels")
    @classmethod
    def _channels(cls, v: list[str]) -> list[str]:
        """YouTube `@handle`s pass through; Kick entries (`kick:<slug>` or a kick.com URL) become `kick:<slug>`,
        Twitch entries (`twitch:<login>` or a twitch.tv channel URL) become `twitch:<login>`."""
        from .kick import kick_slug
        from .twitch import twitch_login

        out = []
        for c in v:
            c = str(c).strip()
            slug = kick_slug(c)
            login = twitch_login(c)
            if slug:
                c = f"kick:{slug}"
            elif c.lower().startswith("kick:") or "kick.com/" in c.lower():
                raise ValueError(f"bad Kick channel {c!r}: use kick:<slug> or https://kick.com/<slug>")
            elif login:
                c = f"twitch:{login}"
            elif c.lower().startswith("twitch:") or "twitch.tv/" in c.lower():
                raise ValueError(f"bad Twitch channel {c!r}: use twitch:<login> or https://www.twitch.tv/<login>")
            if c and c not in out:
                out.append(c)
        return out

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # precedence: explicit overrides (init) > CLIPBOT_* env > clipbot.yaml > defaults
        return (init_settings, env_settings, _YamlSource(settings_cls))

    @property
    def n_workers(self) -> int:
        if self.workers == "auto":
            return max(1, (os.cpu_count() or 4) // 4)
        return max(1, int(self.workers))

    def config_hash(self) -> str:
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True).encode()
        return hashlib.sha256(blob).hexdigest()[:16]

    def resolve(self, p: Path) -> Path:
        """Relative paths are relative to the current working directory."""
        return p if p.is_absolute() else (Path.cwd() / p)


def _norm_channel(ch: str) -> str:
    """'twitch:Login' / 'kick:slug' / '@Handle' / 'login' → 'login' (lowercase, no prefix)."""
    ch = str(ch).strip().lower().lstrip("@")
    return ch.split(":", 1)[1] if ch.startswith(("twitch:", "kick:")) else ch


def _deep_merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def channel_cfg(s: Settings, channel: str) -> ChannelSettingsCfg | None:
    key = _norm_channel(channel)
    return next((c for k, c in s.channel_settings.items() if _norm_channel(k) == key), None)


def method_for(s: Settings, channel: str, title: str | None) -> str:
    """The clip method a stream of `channel` titled `title` runs (docs/clip-methods.md)."""
    import re

    cs = channel_cfg(s, channel)
    if cs is None or cs.method == "moment":
        return "moment"
    if cs.when_title and not re.search(cs.when_title, title or ""):
        return "moment"
    return cs.method


def settings_for(s: Settings, channel: str, title: str | None, method: str | None = None) -> Settings:
    """Settings for one stream session: base → the method's built-in defaults → `methods.<name>` → the
    channel's `overrides`. `method` forces a method (replay --method)."""
    from .clip.methods import METHODS

    m = method or method_for(s, channel, title)
    if m not in METHODS:
        raise ValueError(f"unknown clip method {m!r} (known: {', '.join(METHODS)})")
    cs = channel_cfg(s, channel)
    layers = [METHODS[m].defaults, s.methods.get(m, {}), cs.overrides if cs else {}]
    if m == s.method and not any(layers):
        return s
    data = s.model_dump()
    for layer in layers:
        _deep_merge(data, json.loads(json.dumps(layer, default=str)))
    data["method"] = m
    out = Settings.model_validate(data)
    out._yaml_path = s._yaml_path
    return out


_YAML_DATA: dict[str, Any] = {}


class _YamlSource(PydanticBaseSettingsSource):
    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return _YAML_DATA.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(_YAML_DATA)


def load_settings(path: Path | None = None, overrides: dict[str, Any] | None = None) -> Settings:
    """Load clipbot.yaml (explicit path, else ./clipbot.yaml if present), CLIPBOT_* env, overrides."""
    global _YAML_DATA
    if path is None and Path("clipbot.yaml").exists():
        path = Path("clipbot.yaml")
    data: dict[str, Any] = {}
    if path is not None:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    _YAML_DATA = data
    try:
        s = Settings(**(overrides or {}))
    finally:
        _YAML_DATA = {}
    s._yaml_path = path
    return s
