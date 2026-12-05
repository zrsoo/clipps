# Eval history

Each entry: date, run dir (`eval/runs/…`, gitignored), config diff vs previous, metrics. Recall@10 is
reported under two rules (see `src/clipbot/eval/heatmap.py`):

- **point** (SPEC §10.3): GT heatmap-bin *center* lies in the candidate's `[onset−10, peak+10]`
  (clipped to the window the judge actually sees).
- **bin**: that window overlaps the GT bin. YouTube heatmaps always have 100 bins, so bin width =
  VOD length / 100 (67–110 s on this set, 429 s on the 12 h VOD).

`chance` = analytic expected recall of the same number of uniformly placed windows of the same mean
length (`eval.tune.chance`); `lift` = recall − chance.

## 2026-12-05 · M2 baseline (spec initial config)

Run `eval/runs/m2-series3` (3 VODs, 7.9 h: WwZx1LvNwas, EmzR_UZI5tQ, 4FfnxFDr1rE; RpYRP1PloN0 still
downloading). Config = SPEC defaults: weights n_authors .40 / react .35 / loud .20 / sc_usd .05,
trigger_hi 3.0, trigger_lo 1.0, onset_level 1.5, cooldown 60 s.

| metric | value |
|---|---|
| candidates/h (mean, max) | 2.6, 3.7 |
| candidate recall@10 point / bin | 0.033 / 0.20 |
| chance point / bin | 0.018 / 0.088 |

Diagnosis: S = Σ wᵢ·zᵢ is a weighted *average* of robust z-scores; the features are only partially
correlated, so S rarely reaches 3.0 even when each feature spikes. Far too few candidates.

## 2026-12-05 · M2 tuning (`python -m clipbot.eval.tune`)

Exact offline replay of `TriggerFSM` over the saved per-feature z-series (`<vid>_series.npz`);
verified identical to the full pipeline (tuned config: simulator 0.567/0.767 = pipeline 0.567/0.767).
Grid: weights on a 0.1 simplex (sc_usd ∈ {0, .05}) × trigger_hi {1.0…3.0} × cooldown {30,45,60} ×
onset_level {0.5,1.0,1.5} = 6,897 configs; constraint ≤ 40 candidates/h on every VOD.

Top by point recall (all ≤ 40/h):

| n_authors | react | loud | sc | hi | cd | onset | point | bin | /h (max) |
|---|---|---|---|---|---|---|---|---|---|
| 0.0 | 0.6 | 0.35 | .05 | 1.0 | 30 | 0.5 | 0.600 | 0.800 | 34.0 (37.1) |
| 0.1 | 0.4 | 0.5 | 0 | 1.0 | 30 | 0.5 | 0.600 | 0.800 | 29.8 (33.9) |
| 0.5 | 0.2 | 0.3 | 0 | 1.0 | 30 | 0.5 | 0.600 | 0.800 | 37.1 (38.9) |
| **0.1** | **0.4** | **0.45** | **.05** | **1.0** | **30** | **0.5** | **0.567** | **0.767** | **28.7 (33.9)** |

Top by bin-lift (min bin ≥ 0.7 per VOD): react .4 / loud .55 / sc .05, hi 1.0, cd 60 → point 0.40,
bin 0.80 at 20.5/h (lift_bin 0.31). Fewer candidates, lower point recall.

**Chosen default** (bold row): within 0.033 of the best point recall, keeps all four signals
(robustness on unseen streams; superchats are rare in replays but matter live), mean 28.7/h,
max 33.9/h — under both the 40/h candidate cap and the judge's 40 calls/h.
Diff: weights .40/.35/.20/.05 → .10/.40/.45/.05; trigger_hi 3.0 → 1.0; trigger_lo 1.0 → 0.5;
onset_level 1.5 → 0.5; cooldown_s 60 → 30.

## 2026-12-05 · M2 pre-judge eval (tuned default) — gate

Run `eval/runs/m2-prejudge` (copied to `eval/m2/report_prejudge.md`, `metrics_prejudge.json`).
Config hash `ccd92f8ae93e298c`.

| VOD | h | cands | /h | point | bin | chance point | chance bin | bin width | 1-window point ceiling |
|---|---|---|---|---|---|---|---|---|---|
| WwZx1LvNwas | 1.86 | 63 | 33.9 | 0.6 | 0.8 | 0.215 | 0.585 | 67 s | 0.38 |
| EmzR_UZI5tQ | 3.01 | 81 | 26.9 | 0.5 | 0.7 | 0.187 | 0.641 | 108 s | 0.25 |
| 4FfnxFDr1rE | 3.06 | 77 | 25.2 | 0.6 | 0.8 | 0.161 | 0.615 | 110 s | 0.23 |
| **macro** | 7.92 | 221 | **27.9** | **0.567** | **0.767** | 0.188 | 0.614 | | 0.29 |

Gate (SPEC §12 M2: candidate recall@10 ≥ 70% on 3 VODs, ≤ 40 candidates/h):
- ≤ 40/h: **pass** (max 33.9/h).
- bin rule: **pass** (0.767 mean, ≥ 0.7 on every VOD), but only +0.15 over chance at this candidate
  density — bins are 67–110 s wide, so ~28 windows/h cover a lot of the timeline by luck.
- point rule: **fail** (0.567; 3.0× chance). The heatmap only localizes a moment to a 67–110 s bin;
  even a perfect detector placing one ~26 s window on the true moment contains the bin *center* only
  ~23–38 % of the time (column "1-window point ceiling"). 70 % under the point rule is reachable only
  by firing many overlapping windows, i.e. by spamming the judge.

Held-out check pending: RpYRP1PloN0 (12 h) was not used for tuning.

## 2026-12-05 · M3 judge run (claude_code backend, Opus) — gate

Run `eval/runs/m3` (copied to `eval/m3/report.md`). Same 3 VODs / 221 candidates; 219 judged
(2 dropped at stream end). Judge prompt `src/clipbot/clip/prompts/judge_system.md`, min_score 7.

| metric | value |
|---|---|
| judge calls | 219, 0 retries for invalid output, 0 refusals, 0 rate-limit events |
| call duration | p50 7.0 s, p95 11.2 s, max 15.3 s |
| cost | $0 (subscription); API-price equivalent $0.090/call, $2.48 per stream-hour |
| clip-worker time | p50 9.5 s, p95 21.7 s (cut → ASR → frames → judge → render) |
| accepted | 13 (1.64/h) |
| accepted recall@10 point / bin | 0.033 / 0.167 |

Score distribution: 1:7, 2:76, 3:58, 4:22, 5:24, 6:19 (9 clip_worthy), 7:13 (all clip_worthy).
The judge is strict: GT-peak candidates got e.g. 6/10 for an actual Argentina goal, 6/10 for a
long-range goal + celebration, 6/10 for a player knocked down. Under the spec accept rule
(`clip_worthy && score >= min_score`), `clip_worthy` tracks "7+" in the prompt, so min_score below 6
changes nothing:

| rule | clips/h | accepted recall point | bin |
|---|---|---|---|
| spec rule, min_score 7 | 1.64 | 0.033 | 0.167 |
| spec rule, min_score 6 | 2.78 | 0.133 | 0.300 |
| score-only ≥ 6 | 4.0 | 0.200 | 0.400 |
| score-only ≥ 5 | 7.1 | 0.300 | 0.533 |
| all candidates | 27.6 | 0.533 | 0.733 |

Gate: judge decisions + cost/call **done**; accepted recall@10 ≥ 50% **fail**. The heatmap also
rewards moments that are not clips (e.g. GT#2 on 4FfnxFDr1rE: "nothing happens, Speed watches at 1-1"),
so precision is judged by the user's review (A5), not by this metric.

## 2026-12-05 · M4 render check

Bug found and fixed: render used output-side `-ss`, so filters ran on the raw file's timeline — fades
(and the whole audio) landed before the clip start and ASS captions never showed. Now input-side seek.
All 13 accepted clips re-rendered in place with `clipbot render <sidecar>`:
13/13 at 1080×1920 h264 yuv420p + AAC 48 kHz, 13.2–20.0 s, −14.2…−13.6 LUFS; frame strips at
0/25/50/75 % in `eval/m4/*.jpg`, numbers in `eval/m4/checks.json`.

## 2026-12-06 · M2 held-out check: RpYRP1PloN0 (11.9 h, never used for tuning)

Run `eval/runs/m2-holdout`, tuned defaults, no judge: 357 candidates = **29.96/h** (tuning set 27.9/h,
so the rate generalizes), max well under 40/h. Recall@10 point 0.2 / bin 1.0 vs chance 0.198 / 0.978:
with 429 s heatmap bins (11.9 h / 100) the GT cannot separate detector from chance on a VOD this long.
The full replay of 11.9 h with 671,543 chat messages took 27 s of wall time.

## 2026-12-06 · M3b: recalibrated judge prompt — gate

Prompt diff: explicit score anchors for a high-volume highlights channel (7–8 = "you would post it":
goal/win/clutch with visible reaction, confrontation/security, punchline exchange, fan interaction with
payoff, eruption at something on screen; 5–6 weak; 3–4 nothing pays off; 0–2 dead air/spam/ads) and
`clip_worthy` = "you would post it (7+)". Accept rule and min_score 7 unchanged (spec §6.3).
Run `eval/runs/m3b` (report in `eval/m3b/`), same 221 candidates, 221 judge calls ($0 actual).

| | M3 (spec prompt) | M3b (recalibrated) |
|---|---|---|
| accepted | 13 (1.64/h) | **30 (3.79/h)** — per VOD 2.15 / 6.99 / 1.64 |
| accepted recall@10 point / bin | 0.033 / 0.167 | **0.233 / 0.333** |
| score ≥ 7 | 13 | 30 (12 of the old 13 kept); mean shift +0.71 on the same 219 candidates |
| worker p50 / p95 | 9.5 / 21.7 s | 9.4 / 19.7 s |

Threshold trade-off on M3b scores (score-only rule, for reference):

| min score | clips/h | acc recall point | bin |
|---|---|---|---|
| 7 (default) | 3.8 | 0.233 | 0.333 |
| 6 | 5.3 | 0.267 | 0.400 |
| 5 | 9.3 | 0.367 | 0.567 |
| 4 | 16.5 | 0.500 | 0.633 |

Gate: accepted recall@10 ≥ 50% **not met**. Reaching 0.5 under the point rule needs ~16.5 clips/h,
above A5's 3–10/h volume band; at the band's top (min 5, 9.3/h) the bin rule gives 0.567. The
default stays at 7 (3.8/h) pending the user's 👍/👎 precision review (A5).
M4 checks on all 30 clips: 30/30 at 1080×1920, 15.2–20.0 s, −14.2…−13.5 LUFS.
