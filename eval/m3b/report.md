# clipbot eval 20261206-001933

config hash `ccd92f8ae93e298c`, judge=on

Recall@10 rules: **point** = SPEC §10.3 (GT bin center inside [onset−10, peak+10]); **bin** = candidate window overlaps the GT heatmap bin (YouTube heatmaps have 100 bins, so bin width = VOD length / 100).

## Overall (macro average over VODs)

| metric | value |
|---|---|
| vods | 3 |
| hours | 7.92 |
| candidates_per_hour | 27.9 |
| candidate_recall_point | 0.567 |
| candidate_recall_bin | 0.767 |
| accepted_recall_point | 0.233 |
| accepted_recall_bin | 0.333 |
| accepted_per_hour | 3.79 |
| judge_usd | 0.0 |
| judge_usd_per_hour | 0.0 |
| judge_calls | 221 |
| worker_s_p50_median | 9.4 |
| worker_s_p95_max | 19.7 |

## Per VOD

| vod | hours | candidates | candidates_per_hour | candidate_recall_point | candidate_recall_bin | accepted | accepted_per_hour | accepted_recall_point | accepted_recall_bin | judge_calls | judge_usd_per_hour | worker_s_p50 | worker_s_p95 | lag_final_s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| [WwZx1LvNwas](https://youtu.be/WwZx1LvNwas) | 1.86 | 63 | 33.88 | 0.6 | 0.8 | 4 | 2.15 | 0.2 | 0.3 | 63 | 0.0 | 9.4 | 16.7 | 6.61 |
| [EmzR_UZI5tQ](https://youtu.be/EmzR_UZI5tQ) | 3.006 | 81 | 26.95 | 0.5 | 0.7 | 21 | 6.99 | 0.4 | 0.5 | 81 | 0.0 | 10.5 | 19.7 | 2.47 |
| [4FfnxFDr1rE](https://youtu.be/4FfnxFDr1rE) | 3.056 | 77 | 25.2 | 0.6 | 0.8 | 5 | 1.64 | 0.1 | 0.2 | 77 | 0.0 | 8.8 | 13.5 | 4.74 |

## Ground truth peaks and hits

### WwZx1LvNwas: 🔥LIT STREAM + IRL OHIO STATE VS TEXAS🔥

| rank | t | bin | value | cand point | cand bin | acc point | acc bin |
|---|---|---|---|---|---|---|---|
| 1 | [1:49:55](https://youtu.be/WwZx1LvNwas?t=6595) | 1:49:22–1:50:29 | 1.00 | ✔ | ✔ |  |  |
| 2 | [0:48:32](https://youtu.be/WwZx1LvNwas?t=2912) | 0:47:59–0:49:06 | 0.69 | ✔ | ✔ | ✔ | ✔ |
| 3 | [0:28:27](https://youtu.be/WwZx1LvNwas?t=1707) | 0:27:54–0:29:00 | 0.63 | ✔ | ✔ |  |  |
| 4 | [0:30:41](https://youtu.be/WwZx1LvNwas?t=1841) | 0:30:07–0:31:14 | 0.42 | ✔ | ✔ |  | ✔ |
| 5 | [0:06:08](https://youtu.be/WwZx1LvNwas?t=368) | 0:05:34–0:06:41 | 0.34 |  | ✔ |  |  |
| 6 | [0:53:00](https://youtu.be/WwZx1LvNwas?t=3180) | 0:52:27–0:53:34 | 0.30 |  |  |  |  |
| 7 | [1:42:06](https://youtu.be/WwZx1LvNwas?t=6126) | 1:41:33–1:42:40 | 0.28 |  | ✔ |  |  |
| 8 | [1:22:01](https://youtu.be/WwZx1LvNwas?t=4921) | 1:21:28–1:22:35 | 0.28 | ✔ | ✔ |  |  |
| 9 | [0:55:14](https://youtu.be/WwZx1LvNwas?t=3314) | 0:54:41–0:55:48 | 0.28 | ✔ | ✔ | ✔ | ✔ |
| 10 | [0:35:09](https://youtu.be/WwZx1LvNwas?t=2109) | 0:34:35–0:35:42 | 0.28 |  |  |  |  |

![features](WwZx1LvNwas_features.png)

### EmzR_UZI5tQ: The YouTube FIFA Creator Cup | Watch LIVE July 12 at 5 PM ET

| rank | t | bin | value | cand point | cand bin | acc point | acc bin |
|---|---|---|---|---|---|---|---|
| 1 | [2:59:27](https://youtu.be/EmzR_UZI5tQ?t=10767) | 2:58:33–3:00:22 | 1.00 |  |  |  |  |
| 2 | [2:39:37](https://youtu.be/EmzR_UZI5tQ?t=9577) | 2:38:43–2:40:31 | 0.83 | ✔ | ✔ |  |  |
| 3 | [1:13:02](https://youtu.be/EmzR_UZI5tQ?t=4382) | 1:12:08–1:13:57 | 0.72 | ✔ | ✔ | ✔ | ✔ |
| 4 | [1:41:54](https://youtu.be/EmzR_UZI5tQ?t=6114) | 1:41:00–1:42:48 | 0.60 | ✔ | ✔ | ✔ | ✔ |
| 5 | [1:00:25](https://youtu.be/EmzR_UZI5tQ?t=3625) | 0:59:31–1:01:19 | 0.59 |  | ✔ |  | ✔ |
| 6 | [1:27:28](https://youtu.be/EmzR_UZI5tQ?t=5248) | 1:26:34–1:28:22 | 0.58 | ✔ | ✔ | ✔ | ✔ |
| 7 | [1:31:05](https://youtu.be/EmzR_UZI5tQ?t=5465) | 1:30:11–1:31:59 | 0.57 | ✔ | ✔ | ✔ | ✔ |
| 8 | [2:48:38](https://youtu.be/EmzR_UZI5tQ?t=10118) | 2:47:44–2:49:32 | 0.54 |  |  |  |  |
| 9 | [2:10:45](https://youtu.be/EmzR_UZI5tQ?t=7845) | 2:09:51–2:11:40 | 0.45 |  |  |  |  |
| 10 | [2:34:12](https://youtu.be/EmzR_UZI5tQ?t=9252) | 2:33:18–2:35:06 | 0.44 |  | ✔ |  |  |

![features](EmzR_UZI5tQ_features.png)

### 4FfnxFDr1rE: irl stream Argentina 🇦🇷 Vs Switzerland 🇨🇭! World Cup Full Match⚽️🌍

| rank | t | bin | value | cand point | cand bin | acc point | acc bin |
|---|---|---|---|---|---|---|---|
| 1 | [1:47:15](https://youtu.be/4FfnxFDr1rE?t=6435) | 1:46:20–1:48:10 | 1.00 |  |  |  |  |
| 2 | [2:44:05](https://youtu.be/4FfnxFDr1rE?t=9845) | 2:43:10–2:45:00 | 0.98 | ✔ | ✔ |  | ✔ |
| 3 | [0:22:55](https://youtu.be/4FfnxFDr1rE?t=1375) | 0:22:00–0:23:50 | 0.81 | ✔ | ✔ | ✔ | ✔ |
| 4 | [2:53:15](https://youtu.be/4FfnxFDr1rE?t=10395) | 2:52:20–2:54:10 | 0.75 |  | ✔ |  |  |
| 5 | [1:41:45](https://youtu.be/4FfnxFDr1rE?t=6105) | 1:40:50–1:42:40 | 0.56 | ✔ | ✔ |  |  |
| 6 | [3:00:35](https://youtu.be/4FfnxFDr1rE?t=10835) | 2:59:40–3:01:30 | 0.36 |  |  |  |  |
| 7 | [1:16:05](https://youtu.be/4FfnxFDr1rE?t=4565) | 1:15:10–1:17:00 | 0.22 | ✔ | ✔ |  |  |
| 8 | [1:03:15](https://youtu.be/4FfnxFDr1rE?t=3795) | 1:02:20–1:04:10 | 0.20 |  | ✔ |  |  |
| 9 | [0:30:15](https://youtu.be/4FfnxFDr1rE?t=1815) | 0:29:20–0:31:10 | 0.20 | ✔ | ✔ |  |  |
| 10 | [0:06:25](https://youtu.be/4FfnxFDr1rE?t=385) | 0:05:30–0:07:20 | 0.20 | ✔ | ✔ |  |  |

![features](4FfnxFDr1rE_features.png)
