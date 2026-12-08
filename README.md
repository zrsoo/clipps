# clipbot

clipbot watches YouTube, Kick and Twitch live streams and cuts vertical Shorts automatically. Ingest follows the HLS
stream and the live chat. Detection finds spikes in chat activity, reaction words and loudness. Each
candidate window is then sent to Claude together with the transcript, sampled frames and the chat. If
Claude accepts it, the clip is rendered at 1080×1920 with animated captions, a hook banner and
loudness set to −14 LUFS. The same pipeline replays past VODs for evaluation and tuning.

`SPEC.md` is the design document. `eval/history.md` records every tuning run and its metrics.

## Install (Windows; macOS/Linux work the same way)

```powershell
winget install Gyan.FFmpeg        # ffmpeg 7+ with libass, libx264 (+ nvenc/qsv/amf when the GPU has them)
winget install astral-sh.uv
winget install OpenJS.NodeJS.LTS  # JS runtime yt-dlp uses for YouTube's player challenges
git clone https://github.com/zrsoo/clipps; cd clipps
uv sync --extra cuda              # drop --extra cuda without an NVIDIA GPU (ASR then runs on CPU)
copy clipbot.example.yaml clipbot.yaml
uv run clipbot doctor
```

`doctor` checks:
- Python, ffmpeg and its libraries.
- The encoder, picked with a 1-frame probe test. The order is videotoolbox > nvenc > qsv > amf > libx264.
- The fonts, yt-dlp, its JS runtime, and whether YouTube is reachable for each channel.
- CUDA and an ASR model load with a 2 s transcription.
- The Claude login, with a live structured-output judge call, and free disk space.

Use `doctor --quick` to skip the network checks, the model load and the judge ping. `doctor --bench` also times speech recognition and a render on a real raw window and says whether this computer can run the whole pipeline (thresholds and MEGATRON's numbers: `docs/posting-setup.md`).

## Auth

**Judge, default `claude_code` backend.** It uses the Claude Agent SDK with this machine's Claude Code
login, so calls count against your Claude subscription and there is no per-token spend.
1. Install the Claude Code CLI: `irm https://claude.ai/install.ps1 | iex`.
2. Run `claude auth login` with the account that has the subscription.
3. Run `clipbot doctor` to confirm the login works.

clipbot removes `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and any host-injected proxy variables
before it starts the SDK, so a stray API key can never switch billing to pay-per-token. If the
subscription limit is hit, candidates are saved as `deferred:rate_limited`, with their raw window
kept, for `clipbot render --judge`.

**Judge, `api` backend (off by default).** Set `judge.backend: api` and `ANTHROPIC_API_KEY`. Spending
is capped by `judge.max_calls_per_hour` and `judge.max_usd_per_day`.

**YouTube.** No API key is needed. Cookies are only needed if yt-dlp hits "Sign in to confirm you're
not a bot" (see Troubleshooting).

## Commands

| command | what it does |
|---|---|
| `clipbot watch` | Long-running live mode. Polls every configured channel every `watch.poll_s` (YouTube `@handle`: its `/live` page; Kick `kick:<slug>`: the Kick channel API; Twitch `twitch:<login>`: Twitch's GraphQL API) and runs one session per live stream; several channels live at once, platforms mixed, run concurrently in one process. Ctrl+C stops it cleanly and writes `run.json`. Clips that clear the bar go to the post queue's **live** queue and are posted as soon as they're ready (see `docs/posting-runbook.md`, "Live runs"); only campaign clips cut from past VODs wait for the nightly peak-hour runs. |
| `clipbot watch --video <id/url> [--no-judge] [--minutes N]` | One live session on a given live stream: a YouTube video id/URL, a Kick channel URL (`https://kick.com/<slug>`, or `kick:<slug>`), or a Twitch channel URL (`https://www.twitch.tv/<login>`, or `twitch:<login>`). Useful for testing on any busy stream. |
| `clipbot replay <vod-url/id/file> [--start HH:MM:SS --end ...] [--speed max\|1] [--no-judge] [--no-render] [--features-png f.png]` | Runs the full pipeline on a past stream: a YouTube VOD, a Twitch VOD (`https://www.twitch.tv/videos/<id>` or `twitch:v<id>`), or a local file. The VOD and its chat replay are downloaded to `cache/` once. Nothing is released before its timestamp (no lookahead). Kick VODs are not supported yet. |
| `clipbot eval [--vods eval/vods.txt] [--no-judge] [--out dir]` | Replays the eval set and scores recall@10 against YouTube's "most replayed" heatmap. Writes `report.md`, `metrics.json` and `contact_sheet.html` under `eval/runs/<ts>/`. |
| `python -m clipbot.eval.tune eval/runs/<run>` | Offline detector tuner. It re-runs the trigger state machine over the saved z-series for about 7k weight/threshold configs and compares each to a chance baseline. |
| `clipbot review [--dir eval/runs/<run>]` | Local review UI at http://127.0.0.1:8765. Plays each accepted clip with 👍/👎 and a note, writes `labels.jsonl`, and shows precision. |
| `clipbot review --near-misses` | The same UI over `review/`: clips that scored just under the judge's bar (6). A 👍 queues the clip for posting, approved. Clips that clear the bar are queued automatically (see `docs/posting-runbook.md`). |
| `clipbot render <clip.json \| <cid>.pending.json> [--judge] [--layout center_crop\|fill_blur]` | Re-renders a clip in place (for example to change the layout), or judges and then renders a deferred or over-budget candidate. |
| `clipbot doctor [--update] [--quick] [--bench]` | Environment checks. `--update` upgrades yt-dlp; `--bench` times ASR and a render (can this computer run everything?). |

### Running the watcher in the background (Windows)

`scripts/install-watcher-task.ps1` registers the scheduled task `clipbot-watch` for the current user (no admin
needed). It starts `clipbot watch` at logon through `scripts/run-watcher.ps1`, restarts it a minute after a
failure, keeps it running on battery and never times it out. Output goes to `logs/watch.out` and
`logs/watch.err`; each restart after an exit is logged in `logs/watch-restarts.log`, and the log of the run
that exited is kept as `logs/watch.err.prev`. Starting the task stops any other `clipbot watch` (with its worker
processes), so there's only ever one.

- Restart (after a config or code change): `Stop-ScheduledTask clipbot-watch; Start-ScheduledTask clipbot-watch`
- Stop until the next logon: `Stop-ScheduledTask clipbot-watch; Stop-Process -Name clipbot`. Stopping the task
  alone leaves `clipbot watch` running; the next start replaces it, so a restart doesn't need this.
- Turn off / on: `Disable-ScheduledTask clipbot-watch` / `Enable-ScheduledTask clipbot-watch` (turning it off
  doesn't stop a running watcher either)

Before restarting, check `logs/watch.err` that no stream is live: a restart cuts a running session short.

### Output

Clips go to `<output_dir>/<YYYY-MM-DD>/<channel>/<video_id>/` (default `./clips`). For Kick, `<channel>` is
the slug and `<video_id>` is `kick-<livestream id>`; for Twitch, the login and `twitch-<stream id>` (live) or
`twitch-v<vod id>` (replay):

- `HHMMSS_<title-slug>.mp4`: 1080×1920 H.264 + AAC 48 kHz at −14 LUFS, 10–20 s.
- `.json` sidecar: candidate, judge decision, transcript words, latency, render info, and a source link at the timestamp (`stream_url_at_t`; for Kick the stream's VOD at `?t=<offset>` once Kick lists it, for Twitch the archive VOD at `?t=1h2m3s`, else the channel page).
- `.jpg`: thumbnail at the peak.
- `candidates.jsonl`: every candidate and what happened to it.
- `run.json`: config hash, tool versions, encoder, lag history, totals, ingest stats, RSS history.

Concurrent live sessions share one ASR model (one copy in GPU memory) and one judge budget, so the caps
and a subscription rate-limit pause cover all streams together. Each stream costs about 2.3 GB/h of
download at 1080p60, a 0.3–0.4 GB ring buffer and ~200 MB of RAM (measured).

Raw windows of accepted and deferred clips are kept under `<output_dir>/_raw/<video_id>/` so they can be re-rendered.

`replay` keeps each VOD's download, segments and chat in `cache/` (12–30 GB a VOD). They are deleted
`cache_retention_days` (default 2) after the replay that clipped them finishes; `watch` checks hourly and every
`replay` checks at start. VODs never clipped (eval runs, a replay that crashed) are kept, and re-replaying a VOD
restarts its clock. `clipbot cache` lists what's cached and when each VOD goes; `clipbot cache --prune` deletes
the expired ones now.

## Config

Copy `clipbot.example.yaml` to `clipbot.yaml`. Precedence is: CLI overrides > `CLIPBOT_<SECTION>__<KEY>`
environment variables (for example `CLIPBOT_JUDGE__MIN_SCORE=6`) > `clipbot.yaml` > defaults.

| key | default | notes |
|---|---|---|
| `channels` | `["@IShowSpeed", "@adinross"]` | channels polled by `watch`: YouTube `@handle`s, Kick `kick:<slug>` and Twitch `twitch:<login>` (`https://kick.com/<slug>` / `https://www.twitch.tv/<login>` URLs are accepted too), e.g. `["@IShowSpeed", "kick:xqc", "twitch:lacy"]` |
| `detect.weights` | n_authors .10, react .40, loud .45, sc_usd .05 | tuned on the eval set (see `eval/history.md`) |
| `detect.trigger_hi` / `trigger_lo` / `onset_level` / `cooldown_s` | 1.0 / 0.5 / 0.5 / 30 | composite robust-z thresholds |
| `detect.max_candidates_per_hour` | 40 | above this, the threshold rises temporarily |
| `judge.backend` | `claude_code` | or `api` |
| `judge.min_score` | 7 | accept iff `clip_worthy && score >= min_score && !duplicate` |
| `judge.min_len_s` / `max_len_s` | 10 / 20 | max can go up to 59 |
| `judge.max_calls_per_hour` | 40 | live: one cap across all concurrent streams (wall clock); replay: per hour of stream (content time) |
| `render.encoder` | `auto` | or `libx264`, `h264_nvenc`, … |
| `captions.*` | Montserrat Black 96 px, highlight `#FFE600`, max 3 words | `censor: true` masks `censor_list` words |
| `ingest.cookies_file` | `secrets/cookies.txt` | only used if the file exists |
| `buffer.retain_s` | 600 | rolling ring buffer on disk: ~0.12 GB at 1080p30 (measured), up to ~0.7 GB for 9 Mbps 1080p60 |

### Kick

Kick needs no login, cookies or browser: plain HTTP with a browser User-Agent.

- **Live check:** `GET kick.com/api/v2/channels/<slug>` (livestream id, title, chatroom id, IVS `playback_url`).
- **Video:** the AWS IVS master playlist; the best rendition <= `ingest.max_height` (1080p60 at ~8.4 Mbps, else
  720p60 / 480p30 / 360p30). Video and audio come muxed in 2 s MPEG-TS segments with `PROGRAM-DATE-TIME`, so
  segments are stored as fetched. An expired IVS token (403) re-resolves through the API; the session ends
  when the channel goes offline. While a Kick session runs, its channel isn't polled again, so a stream
  restart can't start a second session.
- **Chat:** Kick's Centrifugo websocket as a guest (`web.kick.com/api/v1/realtime/...`): chat messages plus
  subscription / gifted-sub / Kicks events, which count toward `sc_usd` at rough rates ($5 per sub,
  1 Kick = $0.01). The guest token is refreshed before it expires. After a reconnect, the last ~25 messages
  from the chat history endpoint fill the hole, deduplicated by message id.
- **Not used:** yt-dlp's Kick extractor, which needs `curl_cffi` impersonation.

### Twitch

Twitch needs no login, cookies or developer app either: Twitch's web GraphQL endpoint with the web player's
public Client-ID (the route yt-dlp and streamlink use), plus anonymous IRC chat.

- **Live check:** `users(logins) { stream { id title createdAt archiveVideo { id recordedAt } } }`. The archive
  VOD id is known from the start, so sidecar links point at the VOD at the clip's offset.
- **Video:** a playback access token (~20 min; the variant playlist outlives it) → usher master playlist → the
  best H.264 rendition <= `ingest.max_height` (1080p60 at ~8 Mbps; anonymous viewers are capped at 1080p).
  Segments are MPEG-TS or fragmented MP4 depending on the channel; each one is stream-copied to MPEG-TS
  with a PDT-based timestamp offset.
- **Ads:** anonymous viewers get a ~30 s stitched pre-roll at the start of a session (and after any
  re-resolve) and mid-rolls whenever the streamer runs ads. Ad segments (EXTINF `Amazon|…`) are skipped, so
  **the stream content they replace is lost**: the buffer records it as a gap, `run.json` reports
  `hls.skipped_s` and `twitch.ad_breaks`, and a clip whose window overlaps an ad is dropped by the coverage
  check like any other gap.
- **Chat:** anonymous IRC over websocket (`justinfan<digits>`). Messages carry server timestamps; bits count
  toward `sc_usd` at $0.01 each, subs/gifted subs at ~$5/$10/$25 by tier. There is no guest history
  endpoint, so messages during a reconnect are lost.
- **Replay:** `clipbot replay https://www.twitch.tv/videos/<id>`. The video comes via yt-dlp. Chat replay is
  paged by offset (cursor paging needs a browser integrity token), 2 workers, about 3 min per 5–6 h of a
  busy stream. Twitch quietly returns empty pages when throttled; those are retried with backoff. VOD chat
  is ~97–99% complete compared with live chat. Twitch deletes VODs after 7 days (60 for partners), and
  sub-only VODs need a login (not supported).

## Troubleshooting

- **"Sign in to confirm you're not a bot".**
  1. Export your YouTube cookies in Netscape format, with a browser extension such as "Get cookies.txt LOCALLY", to `secrets/cookies.txt`.
  2. `secrets/` is gitignored, and clipbot never logs the cookie contents.
  3. If YouTube still blocks you, use PO tokens. The yt-dlp plugin `bgutil-ytdlp-pot-provider` is a project
     dependency; it needs its token server running on 127.0.0.1:4416. Build the server once at the
     plugin's version (Node 22+):
     `git clone --depth 1 --branch <plugin version> https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git C:\hustle\bgutil-pot`,
     then in its `server` folder `npm ci` and `npx tsc`. `scripts/run-watcher.ps1` starts it (`node build/main.js`)
     whenever it isn't answering; set `BGUTIL_SERVER` if it lives elsewhere. Or set `ingest.proxy`.

  Running from a cloud or datacenter IP triggers this check far more often than a home connection. On a
  home connection it often comes and goes (one request passes, the next is checked): `watch` retries it
  (the live check every minute, a session's stream lookup with backoff) and only asks for cookies after 10
  live checks in a row fail. A newer yt-dlp often gets past it too (`clipbot doctor --update`; 2026.12.6
  did on 2026-12-07).
- **Twitch channel not picked up.** Check it with `clipbot watch --video twitch:<login> --no-judge --minutes 1`, or `clipbot doctor` (live state, rendition, VOD id). If Twitch changes its web Client-ID or starts requiring integrity tokens for playback, update yt-dlp first and see `twitch.py`.
- **Kick channel not picked up.** Check the slug with `clipbot watch --video https://kick.com/<slug> --no-judge --minutes 1`. A 403 from `kick.com/api` means Cloudflare is blocking this IP; set `ingest.proxy`. If Kick changes its realtime API, chat goes quiet (`chat OFF` in the status line) and detection falls back to audio only.
- **yt-dlp errors after a YouTube change.** Run `clipbot doctor --update` (upgrades yt-dlp), then bump the pin in `pyproject.toml` and run `uv lock --upgrade-package yt-dlp`, then `uv sync --extra cuda` (plain `uv sync` uninstalls the CUDA libraries and ASR fails with "cublas64_12.dll is not found"). Live chat and chat replay use clipbot's own innertube client (`ingest/chat_innertube.py`); chat-downloader is only a fallback.
- **No ffmpeg / wrong ffmpeg.** clipbot looks on `PATH` first, then in the WinGet links and packages folders. It needs the `subtitles` (libass), `loudnorm` and `ebur128` filters; `doctor` names any that are missing.
- **Encoder fallback.** `render.encoder: auto` uses the first hardware encoder that passes a 1-frame probe. If a hardware encode fails mid-run, that clip is re-encoded with libx264 and a warning is logged. To force software encoding, set `render.encoder: libx264`.
- **Judge says "not logged in" or bills an API key.** Run `claude auth status`; it should show `authMethod: claude.ai`. clipbot removes API-key variables for the `claude_code` backend and starts the SDK with `setting_sources=[]`, so no settings file can switch it to an API key.
- **Rate-limited.** Candidates are marked `deferred:rate_limited` in `candidates.jsonl`. After the reset, run `clipbot render <out>/_raw/<vid>/<cid>.pending.json`.
- **CUDA / cuDNN DLL errors.** Run `uv sync --extra cuda`. Without a GPU, ASR falls back to `small` on CPU (int8).
- **Captions in a non-Latin script show as boxes.** Montserrat only covers Latin scripts. Add a Noto Sans font for that script to `assets/fonts/` and set `captions.font`.

## Tests

```powershell
uv run pytest                    # unit tests
uv run pytest -m integration     # 10-min VOD slice end-to-end (fixture cached in tests/.fixtures; skipped offline)
$env:CLIPBOT_LIVE_JUDGE=1; uv run pytest -m integration   # same, with the real judge instead of a recorded response
```

## License

Montserrat is under the SIL Open Font License (`assets/fonts/OFL.txt`).
