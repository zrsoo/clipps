"""`clipbot eval`: replay every VOD in eval/vods.txt, compute recall/volume/cost/latency, write
report.md + contact_sheet.html + metrics.json (SPEC §10.3)."""
from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
from pathlib import Path

import numpy as np

from ..config import Settings
from ..ingest.vod import fetch_meta, parse_video_id
from ..logs import event
from .heatmap import GTPeak, gt_peaks, hit_bin, hit_point

log = logging.getLogger(__name__)


def read_vods(path: Path) -> list[str]:
    out = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():  # tolerate BOM (PowerShell)
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(parse_video_id(line) or line)
    return out


def recall(gts: list[GTPeak], windows: list[tuple[float, float]], rule) -> tuple[float, list[int]]:
    hits = [g.rank for g in gts if any(rule(g, lo, hi) for lo, hi in windows)]
    return (len(hits) / len(gts) if gts else float("nan")), hits


def vod_metrics(records: list[dict], cands: list[dict], gts: list[GTPeak], start_utc: float, hours: float) -> dict:
    # candidate windows: [onset-10, peak+10] on VOD time, clipped to the window the judge actually sees
    cw = [(max(c["onset_utc"] - 10, c["window_start_utc"]) - start_utc, c["peak_utc"] - start_utc + 10)
          for c in cands]
    acc = [r for r in records if r["status"] == "accepted"]
    aw = []
    for r in acc:
        f0, f1 = r.get("final_start_utc"), r.get("final_end_utc")
        if f0 is not None:
            aw.append((f0 - start_utc - 10, f1 - start_utc + 10))
    m = {"hours": round(hours, 3), "gt": [g.to_dict() for g in gts], "candidates": len(cands),
         "candidates_per_hour": round(len(cands) / hours, 2)}
    for name, rule in (("point", hit_point), ("bin", hit_bin)):
        r, hits = recall(gts, cw, rule)
        m[f"candidate_recall_{name}"] = round(r, 3)
        m[f"candidate_hits_{name}"] = hits
        if records and any(x["status"] != "candidate" for x in records):
            r2, hits2 = recall(gts, aw, rule)
            m[f"accepted_recall_{name}"] = round(r2, 3)
            m[f"accepted_hits_{name}"] = hits2
    if records and any(x["status"] != "candidate" for x in records):
        m["accepted"] = len(acc)
        m["accepted_per_hour"] = round(len(acc) / hours, 2)
        cost = sum(float(r.get("cost_usd") or 0) for r in records)
        m["judge_usd"] = round(cost, 4)
        m["judge_usd_per_hour"] = round(cost / hours, 4)
        m["judge_calls"] = sum(1 for r in records if r.get("judge"))
        wt = [r["timings"].get("worker_s") for r in records if r.get("timings", {}).get("worker_s")]
        if wt:
            m["worker_s_p50"] = round(float(np.percentile(wt, 50)), 1)
            m["worker_s_p95"] = round(float(np.percentile(wt, 95)), 1)
        st: dict[str, int] = {}
        for r in records:
            st[r["status"]] = st.get(r["status"], 0) + 1
        m["status_counts"] = st
    return m


def run_eval(s: Settings, vods: Path, out: Path | None = None, judge: bool = True, limit: int | None = None,
             reuse: Path | None = None) -> int:
    from ..pipeline import replay_session

    ids = read_vods(vods)[:limit] if limit else read_vods(vods)
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = s.resolve(out or Path("eval/runs") / ts)
    run_dir.mkdir(parents=True, exist_ok=True)
    cache = s.resolve(s.cache_dir)
    per: dict[str, dict] = {}
    all_records: list[dict] = []
    for vid in ids:
        meta = fetch_meta(vid, cache, s.ingest.cookies_file, s.ingest.proxy)
        gts = gt_peaks(meta.heatmap)
        event(log, f"eval {vid}: {meta.title[:60]} ({meta.duration / 3600:.2f} h)", console=True)
        sess, stats = replay_session(s, vid, judge=judge, out_dir=run_dir / "clips", mark_clipped=False,
                                     features_png=run_dir / f"{vid}_features.png")
        cands = [c.to_dict() for c in sess.detector.candidates]
        records = sess.runner.records
        hours = (stats["range_s"][1] - stats["range_s"][0]) / 3600
        m = vod_metrics(records, cands, gts, meta.start_utc, hours)
        m.update(title=meta.title, video_id=vid, lag_final_s=stats.get("lag_s"), replay_wall_s=stats.get("wall_s"),
                 clips_dir=str(sess.store.dir))
        per[vid] = m
        for r in records:
            r["_vod"] = vid
        all_records += records
        (run_dir / f"{vid}_candidates.json").write_text(json.dumps(cands, indent=1), encoding="utf-8")
        save_series(run_dir / f"{vid}_series.npz", sess, stats, meta.start_utc)
        event(log, f"  {vid}: cands={m['candidates']} ({m['candidates_per_hour']}/h) "
                   f"recall@10 point={m['candidate_recall_point']} bin={m['candidate_recall_bin']}"
                   + (f" | accepted={m.get('accepted')} ({m.get('accepted_per_hour')}/h) "
                      f"acc_recall point={m.get('accepted_recall_point')} bin={m.get('accepted_recall_bin')}"
                      if "accepted" in m else ""), console=True)
    overall = aggregate(per)
    metrics = {"run": ts, "config_hash": s.config_hash(), "judge": judge, "per_vod": per, "overall": overall,
               "config": {"detect": s.detect.model_dump(mode="json"), "judge": s.judge.model_dump(mode="json")}}
    (run_dir / "metrics.json").write_text(json.dumps(metrics, indent=1), encoding="utf-8")
    from .report import write_contact_sheet, write_report

    write_report(run_dir, metrics)
    write_contact_sheet(run_dir, all_records)
    event(log, f"eval done: {run_dir}  overall={json.dumps(overall)}", console=True)
    return 0


def save_series(path: Path, sess, stats: dict, start_utc: float) -> None:
    """Per-second z (and smoothed x) for each feature over the replayed range, for offline tuning."""
    import math

    from ..detect.scorer import FEATURES

    sc = sess.detector.scorer
    a, b = stats["range_s"]
    i0, i1 = math.floor(start_utc + a), math.floor(start_utc + b)
    arrs = {f"z_{f}": sc.z[f].range(i0, i1) for f in FEATURES}
    arrs.update({f"x_{f}": sc.smooth[f].range(i0, i1) for f in FEATURES})
    arrs["S"] = sc.S.range(i0, i1)
    np.savez_compressed(path, t0=i0, start_utc=start_utc, session_start=start_utc + a, **arrs)


def aggregate(per: dict[str, dict]) -> dict:
    if not per:
        return {}
    hours = sum(m["hours"] for m in per.values())
    o = {"vods": len(per), "hours": round(hours, 2),
         "candidates_per_hour": round(sum(m["candidates"] for m in per.values()) / hours, 2)}
    for k in ("candidate_recall_point", "candidate_recall_bin", "accepted_recall_point", "accepted_recall_bin"):
        vals = [m[k] for m in per.values() if k in m]
        if vals:
            o[k] = round(float(np.mean(vals)), 3)  # macro average over VODs (each VOD has 10 GT peaks)
    if any("accepted" in m for m in per.values()):
        o["accepted_per_hour"] = round(sum(m.get("accepted", 0) for m in per.values()) / hours, 2)
        usd = sum(m.get("judge_usd", 0) for m in per.values())
        o["judge_usd"] = round(usd, 3)
        o["judge_usd_per_hour"] = round(usd / hours, 3)
        o["judge_calls"] = sum(m.get("judge_calls", 0) for m in per.values())
        p50 = [m["worker_s_p50"] for m in per.values() if "worker_s_p50" in m]
        p95 = [m["worker_s_p95"] for m in per.values() if "worker_s_p95" in m]
        if p50:
            o["worker_s_p50_median"] = round(float(np.median(p50)), 1)
            o["worker_s_p95_max"] = round(float(max(p95)), 1)
    return o
