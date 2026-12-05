"""Offline detection tuner: replays the exact TriggerFSM over saved per-feature z-series for
different weights/thresholds and scores recall@10 vs heatmap GT. Includes a random baseline
(same candidate count, uniformly placed) so improvements are measured against chance.

  python -m clipbot.eval.tune eval/runs/<run> [--max-per-hour 40]"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from ..config import DetectCfg, load_settings
from ..detect.scorer import FEATURES, TriggerFSM, window_for
from .heatmap import gt_peaks, hit_bin, hit_point

_DATA: list[dict] = []


def load_run(run: Path, cache: Path) -> list[dict]:
    out = []
    for npz in sorted(run.glob("*_series.npz")):
        vid = npz.name[: -len("_series.npz")]
        z = np.load(npz)
        meta = json.loads((cache / f"{vid}.meta.json").read_text(encoding="utf-8"))
        out.append({"vid": vid, "t0": int(z["t0"]), "start_utc": float(z["start_utc"]),
                    "session_start": float(z["session_start"]),
                    "z": np.stack([z[f"z_{f}"] for f in FEATURES]), "gt": gt_peaks(meta["heatmap"]),
                    "hours": len(z["S"]) / 3600})
    return out


def simulate(d: dict, cfg: DetectCfg) -> list[tuple[float, float]]:
    """Candidate [onset-10, peak+10] windows on VOD time, never wider than the clip window the judge sees."""
    w = np.array([cfg.weights.get(f, 0.0) for f in FEATURES])
    S = (w[:, None] * d["z"]).sum(axis=0)  # NaN if any feature NaN (matches Scorer.compose)
    fsm = TriggerFSM(cfg, d["session_start"])
    wins = []
    t0 = d["t0"]
    for i, s in enumerate(S.tolist()):
        trig = fsm.step(t0 + i, s)
        if trig:
            w0, _ = window_for(cfg, trig.onset, trig.peak)
            wins.append((max(trig.onset - 10, w0) - d["start_utc"], trig.peak - d["start_utc"] + 10))
    return wins


def chance(d: dict, n: int, w: float) -> tuple[float, float]:
    """Expected recall of n uniformly placed windows of length w (analytic): point and bin rules."""
    L = d["hours"] * 3600
    if n == 0 or L <= w:
        return 0.0, 0.0
    pp = [min(1.0, w / (L - w)) for _ in d["gt"]]
    pb = [min(1.0, (g.bin_end - g.bin_start + w) / (L - w)) for g in d["gt"]]
    rp = float(np.mean([1 - (1 - p) ** n for p in pp]))
    rb = float(np.mean([1 - (1 - p) ** n for p in pb]))
    return rp, rb


def score(data: list[dict], cfg: DetectCfg) -> dict:
    per = {}
    for d in data:
        wins = simulate(d, cfg)
        rp = sum(any(hit_point(g, a, b) for a, b in wins) for g in d["gt"]) / len(d["gt"])
        rb = sum(any(hit_bin(g, a, b) for a, b in wins) for g in d["gt"]) / len(d["gt"])
        mw = float(np.mean([b - a for a, b in wins])) if wins else 0.0
        cp, cb = chance(d, len(wins), mw)
        per[d["vid"]] = {"n": len(wins), "per_hour": len(wins) / d["hours"], "point": rp, "bin": rb,
                         "mean_win": mw, "chance_point": cp, "chance_bin": cb,
                         "lift_point": rp - cp, "lift_bin": rb - cb}
    keys = ("point", "bin", "per_hour", "mean_win", "chance_point", "chance_bin", "lift_point", "lift_bin")
    agg = {k: float(np.mean([p[k] for p in per.values()])) for k in keys}
    agg["max_per_hour"] = max(p["per_hour"] for p in per.values())
    agg["min_bin"] = min(p["bin"] for p in per.values())
    return {"agg": agg, "per": per}


def random_baseline(data: list[dict], per_vod: dict, draws: int = 200, seed: int = 0) -> dict:
    rng = np.random.default_rng(seed)
    pts, bins = [], []
    for d in data:
        n = per_vod[d["vid"]]["n"]
        L = d["hours"] * 3600
        wl = per_vod[d["vid"]]["mean_win"] or 40.0
        rp = rb = 0.0
        for _ in range(draws):
            st = rng.uniform(0, L - wl, n)
            wins = [(a, a + wl) for a in st]
            rp += sum(any(hit_point(g, a, b) for a, b in wins) for g in d["gt"]) / len(d["gt"])
            rb += sum(any(hit_bin(g, a, b) for a, b in wins) for g in d["gt"]) / len(d["gt"])
        pts.append(rp / draws)
        bins.append(rb / draws)
    return {"point": float(np.mean(pts)), "bin": float(np.mean(bins))}


def _eval_one(params: dict) -> tuple[dict, dict]:
    cfg = DetectCfg(**params)
    return params, score(_DATA, cfg)["agg"]


def _init(data):
    global _DATA
    _DATA = data


def grid(base: DetectCfg) -> list[dict]:
    out = []
    steps = [i / 10 for i in range(11)]
    for wa, wr in itertools.product(steps, steps):
        for wsc in (0.0, 0.05):
            wl = round(1.0 - wa - wr - wsc, 3)
            if wl < -1e-9:
                continue
            for hi, cd, ol in itertools.product((1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0), (30.0, 45.0, 60.0),
                                                (0.5, 1.0, 1.5)):
                if ol > hi:
                    continue
                p = base.model_dump()
                p.update(weights={"n_authors": wa, "react": wr, "loud": max(0.0, wl), "sc_usd": wsc},
                         trigger_hi=hi, cooldown_s=cd, trigger_lo=min(base.trigger_lo, hi - 0.5), onset_level=ol)
                out.append(p)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run", type=Path)
    ap.add_argument("--max-per-hour", type=float, default=40.0)
    ap.add_argument("--objective", choices=["point", "bin", "lift"], default="lift",
                    help="lift: among configs with bin recall >= --min-bin on every VOD, maximize mean "
                         "bin-recall lift over chance (ties: fewer candidates/h)")
    ap.add_argument("--min-bin", type=float, default=0.7)
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args(argv)
    s = load_settings()
    data = load_run(a.run, s.resolve(s.cache_dir))
    base = s.detect
    cur = score(data, base)
    print(f"VODs: {[d['vid'] for d in data]}  hours={sum(d['hours'] for d in data):.1f}")
    print("current config:", json.dumps({k: round(v, 3) for k, v in cur["agg"].items()}))
    params = grid(base)
    with ProcessPoolExecutor(initializer=_init, initargs=(data,)) as ex:
        results = list(ex.map(_eval_one, params, chunksize=16))
    ok = [(p, r) for p, r in results if r["max_per_hour"] <= a.max_per_hour]
    if a.objective == "lift":
        ok = [(p, r) for p, r in ok if r["min_bin"] >= a.min_bin]
        ok.sort(key=lambda x: (round(x[1]["lift_bin"], 3), -x[1]["per_hour"]), reverse=True)
    else:
        ok.sort(key=lambda x: (x[1][a.objective], x[1]["point" if a.objective == "bin" else "bin"]), reverse=True)
    print(f"{len(results)} configs, {len(ok)} within {a.max_per_hour}/h on every VOD; top {a.top} by {a.objective}:")
    rows = []
    for p, r in ok[: a.top]:
        row = {"w": p["weights"], "hi": p["trigger_hi"], "lo": p["trigger_lo"], "cd": p["cooldown_s"],
               "onset": p["onset_level"],
               **{k: round(v, 3) for k, v in r.items()}}
        rows.append(row)
        print(json.dumps(row))
    if ok:
        bp = DetectCfg(**ok[0][0])
        best = score(data, bp)
        rnd = random_baseline(data, best["per"])
        print("best per VOD:", json.dumps({k: {kk: round(vv, 3) for kk, vv in v.items()} for k, v in best["per"].items()}))
        print("random baseline at the same per-VOD counts/window length:", json.dumps({k: round(v, 3) for k, v in rnd.items()}))
        (a.run / "tune.json").write_text(json.dumps({"top": rows, "best_per_vod": best["per"], "random": rnd,
                                                     "current": cur}, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
