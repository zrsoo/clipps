# clipbot — P0 spec

Watch a YouTube channel. When it goes live, ingest video + chat in real time, detect clip-worthy moments, and write finished vertical Shorts (cut, reframed, captioned) to local disk. No uploading in P0.

Target: runs natively on the user's machine (residential IP avoids YouTube's datacenter bot-check). Primary target: **Windows**, repo checked out at `C:\hustle\clipps`. The code stays cross-platform (macOS / Linux / Windows): use `pathlib` everywhere, never shell strings, and launch subprocesses with argument lists.

---

## 1. Scope

### In P0
- Live detection for 1..N configured channels (default `@IShowSpeed`).
- Real-time HLS video ingest into a bounded on-disk ring buffer.
- Real-time chat ingest.
- Signal scoring (chat + audio) → candidate moments.
- LLM judge (vision + transcript + chat) → accept/reject, trim points, title, hook text, layout.
- Render: 1080×1920 H.264 MP4 with burned-in animated word captions + hook banner, loudness-normalized.
- Write clip + metadata sidecar + thumbnail to disk. Log every candidate (accepted and rejected).
- Replay mode: run the identical pipeline against a past stream VOD + its chat replay (dev, test, eval).
- Eval harness + local review UI to measure recall/precision and tune.

### Out of P0 (P1 backlog, §14)
Uploading, face-tracked crop, audio event classifier, multi-platform output, web dashboard, cross-channel dedupe.

---

## 2. Runtime and dependencies

| Item | Choice |
|---|---|
| Language | Python 3.12, managed with `uv` |
| Package | `clipbot` (src layout), console entry point `clipbot` |
| System deps | `ffmpeg` ≥ 6 with libx264, libass, and libfreetype (`brew install ffmpeg` / `apt install ffmpeg` / `winget install ffmpeg`) |
| Stream resolve | `yt-dlp` (pinned, plus an `clipbot doctor --update` path that upgrades it) |
| HLS fetch | own async puller: `httpx` + `m3u8` |
| Chat | `chat-downloader` (live and replay). Fallback if broken: minimal innertube `get_live_chat` continuation poller in `ingest/chat_innertube.py` |
| ASR | `faster-whisper`; `large-v3-turbo` on CUDA, `small.en`→`small` on CPU/Apple (auto-select, overridable) |
| Audio/video math | `numpy`, ffmpeg subprocesses |
| LLM | Pluggable judge backend (§6.0). Default `claude_code`: Claude Agent SDK (`claude-agent-sdk`) using the machine's Claude Code login, which draws on the user's Claude subscription. Optional `api`: `anthropic` SDK, billed per token |
| Config | `pydantic-settings` + YAML |
| Async | `asyncio`; CPU-heavy work (ASR, render) in a `ProcessPoolExecutor` |
| Tests | `pytest`, `pytest-asyncio` |
| Fonts | Montserrat Black + Montserrat ExtraBold (SIL OFL) vendored in `assets/fonts/` |

Hardware encoder auto-detect at startup: `h264_videotoolbox` (macOS) → `h264_nvenc` (NVIDIA) → `h264_qsv` (Intel) → `h264_amf` (AMD) → `libx264`. Each candidate is probed with a 1-frame test encode, and the chosen encoder is recorded in `clipbot doctor` output.

Windows notes:
- ffmpeg via `winget install Gyan.FFmpeg` (full build, which includes libass).
- faster-whisper on CUDA needs the cuBLAS/cuDNN DLLs on PATH (`pip install nvidia-cublas-cu12 nvidia-cudnn-cu12`, or the CTranslate2-documented zip); `doctor` checks this and falls back to CPU.
- Ctrl+C / console close must shut down cleanly: cancel tasks, kill ffmpeg children, flush `candidates.jsonl`.

Secrets: `secrets/` is gitignored. The YouTube cookies file lives at `secrets/cookies.txt` (Netscape format). Credentials never go in config committed to git.

---

## 3. Architecture

```
                      ┌─────────────────────────── per live stream ───────────────────────────┐
Watcher ──(live)──►   │ VideoIngest ─► RingBuffer (2s .ts segs + index{seq, pdt_utc, dur})     │
 (per channel)        │      │                                                                 │
                      │      └─► AudioFeatures (0.5s RMS dBFS, keyed by content UTC) ─┐        │
                      │ ChatIngest ─► ChatFeatures (1s bins, keyed by msg UTC) ────────┤        │
                      │                                         LagCalibrator ─────────┤        │
                      │                                                     Scorer ◄───┘        │
                      │                                                        │ Candidate      │
                      │                          ClipWorker pool: cut raw window → ASR → frames │
                      │                                        → Judge → Render → Store         │
                      └─────────────────────────────────────────────────────────────────────────┘
```

**Single time axis:** everything is keyed to *content UTC*, the wall-clock time the frame was captured, taken from the HLS `EXT-X-PROGRAM-DATE-TIME`. Chat timestamps (server receive UTC) are mapped onto content UTC by subtracting `chat_lag_s` (§5.3).

**Source abstraction:** `VideoSource`, `ChatSource`, and `Clock` are interfaces with `Live*` and `Replay*` implementations. Everything downstream of them is identical in both modes.

**Backpressure:** ingest never blocks on clip work. Clip workers default to `max(1, cpu_count//4)`. If the candidate queue holds more than 5 items, drop the lowest-score candidate and log it.

---

## 4. Module contracts

```
src/clipbot/
  cli.py                 watch | replay | eval | review | render | doctor
  config.py              Settings (pydantic), loads clipbot.yaml + env
  clock.py               WallClock, VirtualClock
  watcher.py             channel → live video_id
  ingest/video.py        LiveHlsSource, ReplayFileSource → RingBuffer
  ingest/ringbuffer.py   segment store, index, cut(t0_utc, t1_utc) -> mp4
  ingest/chat.py         LiveChatSource, ReplayChatSource → ChatEvent
  features/audio.py      per-segment decode → RMS series
  features/chat.py       binning, lexicon, author dedupe
  detect/lag.py          LagCalibrator
  detect/scorer.py       robust z-scores, composite, trigger FSM
  clip/asr.py            faster-whisper wrapper, word timestamps
  clip/frames.py         frame sampling → JPEG bytes
  clip/judge.py          Anthropic call, schema, budget guard
  clip/render.py         ffmpeg graph builder
  clip/captions.py       ASS generator
  store.py               output layout, candidates.jsonl, run manifest
  eval/heatmap.py        yt-dlp heatmap → ground-truth peaks
  eval/report.py         metrics + contact sheet
  eval/review_server.py  local HTTP review UI → labels.jsonl
assets/fonts/            Montserrat-Black.ttf, Montserrat-ExtraBold.ttf, OFL.txt
assets/lexicon.yaml      reaction tokens + weights
clipbot.example.yaml
tests/
```

### 4.1 Watcher
- Every `watch.poll_s` (default 45s) per channel: `yt_dlp.YoutubeDL({...}).extract_info("https://www.youtube.com/<handle>/live", download=False, process=False)`. Live iff `live_status == "is_live"`. Extract `video_id`.
- On live: spawn a `StreamSession(video_id)` unless one is already running for that video_id.
- On session end (stream ended, or 5 min of failed reconnects): tear down and resume polling.
- Uses no Data API quota.

### 4.2 VideoIngest (live)
- Resolve the HLS variant via yt-dlp: prefer 1080p (`301` 1080p60, `96` 1080p30), else best ≤1080 with audio.
- Poll the media playlist every `target_duration/2`. Download new segments to `buffer/<video_id>/<seq>.ts`, recording `{seq, pdt_utc, duration, path, fetched_at}`. If the playlist omits PDT, derive it from the last PDT + cumulative durations.
- Retention: delete segments with `pdt_utc < now_content − buffer.retain_s` (default 600s).
- Manifest URL expiry or a 403/404 on the playlist: re-resolve via yt-dlp. Exponential backoff 2→60s. Log gaps.
- `RingBuffer.cut(t0, t1, out_path)`: concat the covering segments (`-f concat -c copy`), then frame-accurate trim during render. Raise `GapError` if coverage is under 90%.
- Ingest latency metric: `fetched_at − pdt_utc`, exported to the lag calibrator.

### 4.3 VideoIngest (replay)
- Input: a VOD URL or local file. Download with yt-dlp (≤1080p) to `cache/<video_id>.mp4` once.
- Segment with `ffmpeg -f segment -segment_time 2 -c copy` into the same ring buffer format. Synthetic `pdt_utc = stream_start_utc + offset` (stream start from yt-dlp `release_timestamp`, else epoch 0).
- Emit segments on the `VirtualClock` (as fast as consumers allow, or `--speed 1` for real-time).
- **No lookahead:** downstream sees only data with content UTC ≤ virtual now.

### 4.4 ChatIngest
- Live: `ChatDownloader().get_chat(url, message_groups=["messages","superchat"])`. Replay: same on the VOD; `time_in_seconds` → content UTC via the synthetic start.
- `ChatEvent{ts_utc, author_id, text, kind: text|superchat|membership, amount_usd?}`.
- Reconnect on exception with backoff. If chat is unavailable for more than 60s, the scorer runs audio-only (§5.4).

### 4.5 AudioFeatures
- Per new segment: `ffmpeg -i seg.ts -ac 1 -ar 16000 -f s16le -` → RMS dBFS per 0.5s window → series keyed by content UTC.

---

## 5. Detection

### 5.1 Chat features (1s bins, content UTC after lag shift)
- `n_msgs`; `n_authors` (unique authors); `react` = Σ lexicon weights over messages, counting at most one message per author per 3s.
- Lexicon (`assets/lexicon.yaml`, editable). Examples: `💀:2, 😭:2, 🤣:1.5, 😂:1, LMAO:2, LMFAO:2.5, CLIP:3, "CLIP IT":4, NAHH+:2, W:0.5, L:0.5, BRO:0.5, WTF:1.5, OMG:1, "?!+":0.5`. Also: all-caps message (≥5 letters) +0.5, repeated-char run ≥4 +0.5.
- `sc_usd`: Super Chat amount per bin.

### 5.2 Audio features
- `loud` = max RMS dBFS over 1s bin.

### 5.3 Lag calibration (chat UTC → content UTC)
- `chat_lag_s = ingest_latency + reaction_prior` (default reaction_prior 4s).
- Refine every 120s: cross-correlate `n_authors` with `loud` over the trailing 600s for lags in [0, 45]s. Adopt the argmax lag if its correlation ≥ 0.15, smoothed with an EMA (α=0.3). Clamp to [2, 45]. Log the value.
- Replay: `time_in_seconds` from chat replay is already on the video timeline, so the lag search runs in [0, 15] with reaction_prior 3s.

### 5.4 Scorer
- Robust z per feature: `(x − median) / (1.4826·MAD + ε)` over the trailing 300s, excluding the last 15s.
- Smoothing: chat features use a rolling 5s sum before z; audio uses a rolling 3s max.
- `S = 0.40·z(n_authors) + 0.35·z(react) + 0.20·z(loud) + 0.05·z(sc_usd)` (weights in config).
- Audio-only mode (chat unavailable): `S = z(loud)`, threshold +1.
- Trigger FSM:
  - Arm when `S ≥ trigger_hi` (default 3.0).
  - Peak = argmax S until S < `trigger_lo` (1.0) or 20s elapsed.
  - Onset = last time before the peak where S < 1.5.
  - Emit `Candidate{id, video_id, onset_utc, peak_utc, score_max, features_snapshot}`.
  - Cooldown 60s after the peak.
  - Warmup: no triggers for the first 180s of a session.
  - Hard cap: `max_candidates_per_hour` (default 40); when exceeded, raise the threshold by 0.25 per extra candidate and decay back over 10 min.
- Raw window: `[onset − 30s, peak + 10s]`, clamped to a 60s maximum. A clip worker starts once the buffer covers `peak + 10s + 2s`.

---

## 6. Judge

### 6.0 Backends
`judge.backend` selects one of two implementations behind the same `Judge.decide(JudgeInput) -> ClipDecision` interface:

| Backend | How | Billing | Notes |
|---|---|---|---|
| `claude_code` (default) | Claude Agent SDK `query()` using the machine's Claude Code login; `model: opus`, no tools except `Read`, scoped to the candidate's temp dir | User's Claude subscription usage limits; no per-token spend | Images: pass as image content blocks via streaming input if the installed SDK supports it; otherwise write frames to the temp dir and instruct the model to `Read` them. Output: ask for one JSON object matching §6.3, parse and validate with pydantic, retry once on invalid output. Verify SDK signatures against code.claude.com/docs/en/agent-sdk at build time. Adds ~5–20s per call. If subscription limits are hit, candidates queue as `deferred:rate_limited` with their raw window kept, and `clipbot render --judge` processes them later. |
| `api` | `anthropic` SDK, §6.2 | Per-token API billing | For when the subscription limits are not enough |

Both backends share §6.1 inputs, the §6.3 schema, and §6.3 post-validation.

### 6.1 Inputs, built per candidate
- **Transcript:** faster-whisper on the raw window audio. Settings: `word_timestamps=True`, `vad_filter=True`, language auto. Rendered as lines `[t=12.4s] text` (segment-level) relative to the window start.
- **Frames:** 10 frames evenly spaced across the window. JPEG, 640px wide, q=80. Each is preceded by a text block `frame @ t=…s`.
- **Chat:** up to 150 messages inside the window (lag-shifted), stratified by second, prefixed with relative time. Plus the per-second `n_authors` series as a compact list.
- **Audio:** per-second `loud` series.
- **Context:** channel name, stream title, titles of the last 5 accepted clips (for dedupe), `min_len_s`/`max_len_s`.

### 6.2 Call (`api` backend)
- `client.messages.parse(...)` with `model="claude-opus-5-5"`, `output_config={"effort": "medium", "format": <ClipDecision schema>}`, `max_tokens=16000`.
- Server-side refusal fallback: `betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`. Check `stop_reason` before reading the content; on `refusal`, record the candidate as `rejected:refusal`.
- No `thinking` param (adaptive by default on this model). No forced `tool_choice` (it returns a 400 on this model).
- Cache the system prompt (stable, ~1.5k tokens) with `cache_control`.
- SDK retries left at their default. Timeout 90s. Failure → candidate `rejected:judge_error`, never crash.
- Before writing `judge.py`, read the current `anthropic` Python SDK docs for the exact `messages.parse` + `fallbacks` signature; do not guess.

### 6.3 Output schema `ClipDecision`
```json
{
  "clip_worthy": "bool",
  "score": "int 0-10",
  "category": "funny|hype|rage|fail|skill|shocking|wholesome|other",
  "start_s": "float, relative to window start",
  "end_s": "float",
  "peak_s": "float",
  "title": "str ≤ 70 chars, no hashtags, no clickbait lies",
  "hook_text": "str ≤ 32 chars, punchy, uppercase-friendly",
  "layout": "center_crop|fill_blur",
  "duplicate_of_recent": "bool",
  "reason": "str ≤ 300 chars"
}
```
- Accept iff `clip_worthy && score ≥ judge.min_score (7) && !duplicate_of_recent`.
- Post-validate: clamp to the window, enforce `min_len_s` (10) ≤ length ≤ `max_len_s` (20, configurable up to 59). If too short, extend symmetrically around `peak_s`; if too long, keep `[peak_s − 0.7L, peak_s + 0.3L]`.
- Snap `start_s` back to the nearest ASR word or segment boundary within 1.0s and `end_s` forward to one, so speech isn't cut mid-word.
- System prompt (in `clip/prompts/judge_system.md`) covers: what makes a Short clip-worthy (self-contained payoff, reaction peak, quotable line, visual spectacle); prefer starting 3–6s before the trigger for setup; reject chat-spam artifacts (raids, copypasta, giveaways, "first"), dead air, and sponsor reads; `layout=center_crop` when the subject is centered and the main action fits a 9:16 center crop, else `fill_blur`.

### 6.4 Budget guard
- `claude_code` backend: `judge.max_calls_per_hour` only, since the subscription limits are the real cap. Log per-call duration and any rate-limit events.
- `api` backend: track `usage` per call. `judge.max_calls_per_hour` (default 40) and `judge.max_usd_per_day` (default 15; prices in config: $4/M input, $20/M output, $0.20/M cache read).
- Over budget: candidates are logged as `rejected:budget` with their raw window saved, so `clipbot render --judge <candidate>` can process them later.
- Expected cost: ~6–9k input tokens (10 images ≈ 4–5k, chat 2–3k, transcript ~0.3k) + ~1–3k output/thinking per call ≈ **$0.05–0.10 per call → ~$1–3 per stream hour** at 10–30 candidates/hour.

---

## 7. Render

### 7.1 Video
- Canvas 1080×1920, source fps capped at 60, `yuv420p`, H.264 High.
- Bitrate: CRF 20 (libx264, preset `medium`), or 12 Mbps VBR for hardware encoders. `+faststart`.
- `center_crop`: crop the 9:16 region `ih*9/16 × ih` centered horizontally, offset by `layout.center_bias_x` (default 0), then scale to 1080×1920.
- `fill_blur`:
  - Background = source scaled to cover the canvas, `gblur=sigma=30`, `eq=brightness=-0.15`.
  - Foreground = source scaled to width `1080·fg_zoom` (default 1.15) and center-cropped to 1080 wide, vertically centered at y=860.
- Frame-accurate trim of the raw concat: `-ss` after `-i`, start/end from the judge.
- 0.15s audio fade in and out. No video fades.

### 7.2 Audio
- `loudnorm=I=-14:TP=-1.0:LRA=11`, two-pass (measure, then apply). AAC 192k, 48 kHz stereo.

### 7.3 Captions: ASS via libass, generated from ASR word timestamps
- Re-run ASR on the final trimmed audio, or offset the window words. Use the window words when |offset error| < 50ms; otherwise re-run.
- Style `Word`: Montserrat Black, 96px, UPPERCASE, white `&H00FFFFFF`, outline 9px black, shadow 3px `&H80000000`, bold.
- Chunking: 1 line, ≤ 3 words and ≤ 18 characters per chunk. Break at punctuation or pauses > 0.35s. A chunk is visible from its first word's start to its last word's end, extended by up to 0.25s while the next chunk hasn't started.
- Active-word highlight: the current word is yellow `&H0000E6FF` (#FFE600); the others are white. Done with per-word `\c` overrides, one event per word-state.
- Pop: each chunk starts at scale 80%, eases to 108% at 70ms, then 100% at 140ms (`\t` transforms on `\fscx\fscy`).
- Position: `center_crop` → centered at x=540, y=1380. `fill_blur` → x=540, y = foreground bottom + 140.
- Safe area: 90px side margins. Auto-shrink the font size so no chunk exceeds 900px wide (measured with Pillow + the same TTF).
- `captions.censor` (default `false`): when true, words in `captions.censor_list` render as first letter + `*`.
- Hook banner: style `Hook`, Montserrat ExtraBold, 64px, black text on a white opaque box (`BorderStyle=3`, outline 18 used as padding). Centered at y=250, max 2 lines (wrap at 20 characters). Visible for the whole clip, popping in over 150ms.
- ffmpeg: `subtitles=captions.ass:fontsdir=assets/fonts`.

### 7.4 Thumbnail
- Rendered frame at `peak_s`, saved as JPEG.

---

## 8. Output on disk

```
<output_dir>/                           default ./clips
  <YYYY-MM-DD>/<channel_handle>/<video_id>/
    <HHMMSS>_<slug>.mp4                 final short (HHMMSS = peak content UTC, local tz)
    <HHMMSS>_<slug>.json                sidecar (below)
    <HHMMSS>_<slug>.jpg                 thumbnail
    candidates.jsonl                    every candidate: features, decision or rejection reason, timings, cost
    run.json                            session manifest: config hash, versions, encoder, lag history, totals
  _raw/<video_id>/<candidate_id>.mp4    raw windows (accepted always; rejected only if keep_rejected_raw)
```

Sidecar fields: `candidate_id, video_id, stream_url_at_t (https://youtu.be/<id>?t=<s>), onset_utc, peak_utc, window, final_start_utc, final_end_utc, duration, score_max, judge{...ClipDecision, model, usage, cost_usd}, transcript_words, latency{trigger_s, ready_s, judge_s, render_s, total_from_peak_s}, render{layout, encoder, lufs}`.

Writes are atomic: write to `*.tmp`, then rename.

---

## 9. CLI and config

```
clipbot doctor [--update]               check ffmpeg/libass, encoder, fonts, yt-dlp version, ASR model, Anthropic auth; --update upgrades yt-dlp
clipbot watch [--config clipbot.yaml]   long-running live mode (all configured channels)
clipbot replay <url|file> [--speed max|1] [--start 01:20:00] [--end 02:00:00]
clipbot eval --vods eval/vods.txt [--out eval/runs/<ts>]
clipbot review [--dir eval/runs/<ts>]   local UI at http://127.0.0.1:8765, writes labels.jsonl
clipbot render <candidate.json> [--judge] [--layout ...]   re-render, or judge-then-render, a stored candidate
```

`clipbot.example.yaml`:
```yaml
channels: ["@IShowSpeed", "@adinross"]
output_dir: ./clips
watch: {poll_s: 45}
buffer: {dir: ./buffer, retain_s: 600, segment_s: 2}
ingest: {max_height: 1080, cookies_file: secrets/cookies.txt, proxy: null}   # cookies used only if present
detect:
  weights: {n_authors: 0.40, react: 0.35, loud: 0.20, sc_usd: 0.05}
  trigger_hi: 3.0
  trigger_lo: 1.0
  cooldown_s: 60
  warmup_s: 180
  max_candidates_per_hour: 40
  pre_s: 30
  post_s: 10
  reaction_prior_s: 4
judge:
  backend: claude_code            # claude_code | api
  model: claude-opus-5-5          # api backend; claude_code backend uses "opus"
  effort: medium
  min_score: 7
  min_len_s: 10
  max_len_s: 20
  max_calls_per_hour: 40
  max_usd_per_day: 15
  price_per_mtok: {input: 4.0, output: 20.0, cache_read: 0.20}
asr: {model: auto, device: auto}
render: {encoder: auto, fps_max: 60, fg_zoom: 1.15, keep_rejected_raw: false}
captions: {font: Montserrat-Black, size: 96, highlight: "#FFE600", max_words: 3, censor: false, censor_list: []}
workers: auto
```

Logging: structured JSON lines to `logs/clipbot.log` (rotating), plus a concise human console line per candidate:
`[speed 14:03:22] cand#17 S=4.8 → ACCEPT 8/10 "Speed falls off the treadmill" 16.2s ready in 58s ($0.07)`.

---

## 10. Test and eval harness

### 10.1 Unit tests
- Scorer on synthetic series: known spikes fire exactly once, cooldown and warmup are respected, MAD handles regime shifts.
- Lag calibrator recovers an injected lag of ±1s.
- Ring buffer cut math and gap detection.
- Window and duration clamping and word snapping.
- ASS generator: chunking, highlight events, width auto-shrink.
- Judge: schema post-validation and budget guard, with a mocked client.

### 10.2 Integration
- Fixture: a 10-minute VOD slice (downloaded at test time and cached; skipped offline).
- Run `clipbot replay --speed max`, then assert that at least 1 candidate was produced, every accepted clip is 1080×1920, and its duration is in bounds. Judge runs live only with `CLIPBOT_LIVE_JUDGE=1`; otherwise a recorded response is used.

### 10.3 Eval
- `eval/vods.txt`: 4 VODs: the **2 most recent IShowSpeed** and the **2 most recent Adin Ross** YouTube stream VODs (`/@IShowSpeed/streams`, `/@adinross/streams`) that meet all of these:
  - `live_status == was_live`
  - duration ≥ 90 min
  - chat replay available
  - heatmap present
  Skip entries that fail any check and take the next. Record the chosen IDs and the reason for each skip in `eval/vods.txt` comments.
- Ground truth: yt-dlp `heatmap` → local maxima with ≥ 60s separation → top 10 per VOD.
- Metrics per VOD and overall:
  - candidate recall@10: a GT peak counts as hit if it is in `[onset−10, peak+10]`.
  - accepted recall@10: hit if inside a final clip ±10s.
  - candidates/hour, accepted/hour, judge $/hour.
  - clip-worker time per clip (P50/P95).
- Report: `report.md` + `contact_sheet.html` (thumbnail, title, score, reason, play button per clip).
- Review UI: plays each accepted clip with 👍/👎 + optional note, written to `labels.jsonl`. Precision = 👍 / rated.
- Tuning loop: adjust `detect.*` weights/thresholds and `judge.min_score` against eval; keep a `eval/history.md` of runs with config diffs and metrics.

---

## 11. Acceptance criteria (P0 done)

| # | Criterion |
|---|---|
| A1 | `clipbot doctor` passes on the user's machine from a fresh clone (`uv sync`, ffmpeg installed). |
| A2 | Live: detects go-live within 90s; runs ≥ 4h continuous without crash; RSS < 2 GB and stable; buffer disk bounded (≤ ~1.5 GB at 1080p60); playlist expiry/network drop recovered with a ≤ 30s gap; session closes within 5 min of stream end, then watching resumes. |
| A3 | Latency (live): peak content time → final MP4 on disk: P50 ≤ 75s, P95 ≤ 150s. |
| A4 | Recall (eval set): accepted recall@10 ≥ 50%; candidate recall@10 ≥ 70%. |
| A5 | Precision: ≥ 70% 👍 on the user's review of eval-set accepted clips; volume 3–10 accepted clips/hour at defaults. |
| A6 | Output quality: 1080×1920; plays in QuickTime, VLC, and iOS/Android Photos; captions in sync (spot-check: no visible lead/lag > ~150ms); no text outside safe area; integrated loudness −14 ± 1 LUFS; duration within `[min_len_s, max_len_s]`. |
| A7 | Cost: `claude_code` backend runs a full live session within subscription limits, and rate-limit deferral works (tested with a mocked limit). `api` backend: ≤ $3 per stream hour at defaults; caps enforced (mocked clock). |
| A8 | Tests: unit + integration suites pass; README covers install, auth, config, commands, troubleshooting (bot-check/cookies, yt-dlp update, encoder fallback). |

A2/A3 are verified on any live high-chat YouTube stream if the target channel isn't live during the build window, plus once on the target channel when it next streams.

---

## 12. Execution plan (handoff)

**Mode:** Claude Code works directly in `C:\hustle\clipps` on the user's Windows machine. That is either a local Claude Code session started in that folder, or a cloud session attached to it via Remote Control. Build, run, and test happen there, with the machine's OS, GPU, and residential IP. Commits are pushed to `zrsoo/clipps`. Do not build in a cloud container: YouTube bot-checks cloud IPs, which blocks real ingest testing.

| Milestone | Work | Gate (verified by me before moving on) |
|---|---|---|
| M0 | Repo scaffold, config, `doctor`, font vendoring, encoder detect | `doctor` green on the user's machine |
| M1 | Replay video + chat sources, ring buffer, virtual clock, audio/chat features | 30-min replay: buffer index continuous; feature series plotted to PNG and sanity-checked |
| M2 | Lag calibrator, scorer, candidate emission, heatmap ground truth, eval report (pre-judge) | candidate recall@10 ≥ 70% on 3 VODs; ≤ 40 candidates/hour |
| M3 | ASR, frame sampling, judge with schema, budget guard | judge decisions on M2 candidates; cost/call measured; accepted recall@10 ≥ 50% |
| M4 | Render: layouts, ASS captions, hook banner, loudnorm, sidecar/thumb | Render 10 clips; inspect frames at 0/25/50/75% (screenshots), check ffprobe dims, loudness, duration |
| M5 | Live sources, watcher, reconnect logic, worker pool, latency metrics | ≥ 1h on a live high-chat stream with clips written; forced network drop recovers; latency P50/P95 measured |
| M6 | Review UI, tuning pass, README, tests | User reviews the eval clips → A5 measured; all A1–A8 reported with evidence |

At the end of each milestone I post a short status with evidence (metrics, screenshots, sample clip paths).

With the default `claude_code` backend, all dev and eval judge calls run on the user's Claude subscription; no API spend. One eval pass is ≈ 4 VODs × ~3h × 10–30 calls/h ≈ 120–360 judge calls. Spread tuning passes across usage-limit windows if needed.

---

## 13. Kickoff inputs required from the user

1. **Working folder:** `C:\hustle\clipps`, a clone of `zrsoo/clipps`, with ≥ 20 GB free disk. ffmpeg gets installed during M0 if missing.
2. **Claude Code on that machine is logged in to the same Claude account** that runs these sessions (the `claude_code` judge backend uses that login).
3. **YouTube cookies:** put them at `C:\hustle\clipps\secrets\cookies.txt` (Netscape format, gitignored). Use them only if the bot-check appears without them.
4. Eval set: fixed (§10.3).
5. *(Optional)* Style overrides: caption font/color, `max_len_s`, caption censoring.

---

## 14. Risks and mitigations

| Risk | Mitigation |
|---|---|
| yt-dlp / chat-downloader break on YouTube changes | Pin versions; `doctor --update`; innertube chat fallback module; ingest errors surface loudly in the console |
| Bot-check even on residential IP | `ingest.cookies_file`, `ingest.proxy`; PO-token plugin for yt-dlp documented in README |
| Chat sampling/slow mode on huge streams distorts rates | Robust z on trailing window; `n_authors` over raw counts; audio term |
| Whisper hallucinates on screaming/music | `vad_filter`; drop words with probability < 0.25 from captions; judge sees frames, so it isn't transcript-only |
| Judge latency spikes | 90s timeout; candidates are independent; queue drop policy |
| Non-English IRL segments | ASR language auto-detect; captions rendered in the detected language; Montserrat covers Latin-script languages only, so use a Noto Sans fallback font for other scripts |
| Long streams (8h+) | Bounded buffer; log rotation; periodic RSS check in `run.json` |

---

## 15. P1 backlog

1. YouTube upload (`videos.insert`, start the API audit early; quota 1,600 units/upload) + TikTok/IG.
2. Face/subject-tracked 9:16 crop (MediaPipe) as a third layout.
3. Audio event classifier (laughter/scream/cheer via PANNs) as a scorer term.
4. Multiple variants per clip (layouts, hook texts) for A/B.
5. Web dashboard: live session status, candidate stream, one-click approve-to-upload.
6. Learn scorer weights from `labels.jsonl` (logistic regression on features).
