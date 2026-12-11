"""`clipbot render <candidate.json> [--judge] [--layout ...]` (SPEC §8).

Accepted inputs:
- `<out>/_raw/<vid>/<cid>.pending.json`: a `rejected:budget` / `deferred:rate_limited` candidate. Always
  judged (the saved judge input + raw window), then rendered if accepted.
- a clip sidecar `<clip>.json`: re-rendered in place (same file names) with the stored judge decision;
  `--layout` overrides the layout; `--judge` re-runs the judge first (needs `<cid>.job.json`, written for
  every accepted clip).
- `<out>/_raw/<vid>/<cid>.job.json`: same as the sidecar case.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field, fields
from pathlib import Path

from .clip.frames import sample_frames
from .clip.judge import Finalized, JudgeInput
from .config import Settings
from .detect.scorer import Candidate
from .logs import event
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class _Job:
    cand: Candidate
    raw_path: Path
    raw_start_utc: float
    raw_video_offset: float
    timings: dict = field(default_factory=dict)
    emitted_wall: float = 0.0
    ready_wall: float | None = None


class _Sess:
    """The slice of StreamSession that the worker/render path touches."""

    def __init__(self, s: Settings, store: Store, video_id: str, channel: str, title: str,
                 replay_start_utc: float | None):
        self.s = s
        self.store = store
        self.video_id = video_id
        self.channel = channel
        self.title = title
        self.mode = "rerender"
        self.render_enabled = True
        self.replay_info = {"start_utc": replay_start_utc} if replay_start_utc is not None else None


def _candidate(d: dict) -> Candidate:
    names = {f.name for f in fields(Candidate)}
    return Candidate(**{k: v for k, v in d.items() if k in names})


def _judge_input(d: dict, cls: type[JudgeInput] = JudgeInput) -> JudgeInput:
    names = {f.name for f in fields(cls)} - {"frames"}
    return cls(**{k: v for k, v in d.items() if k in names})


def _store_for(out_root: Path, store_dir: Path, channel: str, vid: str, ref_utc: float) -> Store:
    st = Store(out_root, channel, vid, ref_utc)
    st.dir = store_dir
    st.cand_path = store_dir / "candidates.jsonl"
    st.raw_dir = out_root / "_raw" / vid
    return st


def _resolve(path: Path) -> tuple[dict, Path | None]:
    """→ (job dict in pending/job format, existing clip base to overwrite or None)."""
    d = json.loads(path.read_text(encoding="utf-8"))
    if "judge_input" in d:  # pending.json / job.json
        base = None
        if d.get("status") == "accepted":
            side = _find_sidecar(Path(d["store_dir"]), d["candidate"]["id"])
            base = side.with_suffix("") if side else None
        return d, base
    if "candidate_id" in d and "render" in d:  # clip sidecar
        out_root = path.parent.parents[2]  # <out>/<date>/<channel>/<vid>/<clip>.json
        job = out_root / "_raw" / d["video_id"] / f"{d['candidate_id']}.job.json"
        if job.exists():
            jd = json.loads(job.read_text(encoding="utf-8"))
            jd["judge"] = d["judge"]  # sidecar is the source of truth for the decision
            return jd, path.with_suffix("")
        return _from_candidates_log(path.parent, d), path.with_suffix("")
    raise SystemExit(f"{path}: not a clip sidecar, .pending.json or .job.json")


def _find_sidecar(store_dir: Path, cid: str) -> Path | None:
    for p in store_dir.glob("*.json"):
        try:
            if json.loads(p.read_text(encoding="utf-8")).get("candidate_id") == cid:
                return p
        except (ValueError, OSError):
            continue
    return None


def _from_candidates_log(store_dir: Path, side: dict) -> dict:
    """Older clips without a job.json: rebuild from candidates.jsonl (no judge input → no --judge)."""
    rec = None
    for line in (store_dir / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if r.get("candidate_id") == side["candidate_id"] and r.get("raw_path"):
            rec = r
    if rec is None:
        raise SystemExit(f"no candidates.jsonl record with a raw window for {side['candidate_id']}")
    cand = {"id": rec["candidate_id"], "video_id": rec["video_id"], "onset_utc": rec["onset_utc"],
            "peak_utc": rec["peak_utc"], "score_max": rec["score_max"], "window_start_utc": rec["window"][0],
            "window_end_utc": rec["window"][1], "ready_utc": rec["window"][1], "features_snapshot": rec["features"]}
    run = json.loads((store_dir / "run.json").read_text(encoding="utf-8")) if (store_dir / "run.json").exists() else {}
    return {"status": "accepted", "candidate": cand, "raw_path": rec["raw_path"], "raw_start_utc": rec["raw_start_utc"],
            "raw_video_offset": rec["raw_video_offset"], "judge_input": None, "asr": None, "judge": side["judge"],
            "channel": run.get("channel") or "@" + store_dir.parent.name, "title": run.get("title", ""),
            "video_id": side["video_id"], "store_dir": str(store_dir),
            "replay_start_utc": run.get("replay_start_utc")}


async def _run(s: Settings, d: dict, base: Path | None, judge: bool, layout: str | None,
               fresh_asr: bool = False) -> dict:
    from .clip.asr import transcribe_file
    from .clip.render import render_clip
    from .clip.worker import ClipWorker

    from .clip.methods import METHODS
    from .config import settings_for

    # the clip method the candidate was found with (its prompt, decision model, render segments)
    m = d.get("method") or (d.get("judge") or {}).get("method") or "moment"
    s = settings_for(s, d["channel"], d.get("title", ""), m)
    if layout is None and s.render.layout != "auto":  # the channel's forced layout (e.g. stack)
        layout = s.render.layout
    meth = METHODS[m]
    cand = _candidate(d["candidate"])
    raw = Path(d["raw_path"])
    if not raw.exists():
        raise SystemExit(f"raw window missing: {raw}")
    job = _Job(cand, raw, float(d["raw_start_utc"]), float(d["raw_video_offset"] or 0.0))
    store_dir = Path(d["store_dir"])
    out_root = store_dir.parents[2]
    store = _store_for(out_root, store_dir, d["channel"], d["video_id"], cand.peak_utc)
    sess = _Sess(s, store, d["video_id"], d["channel"], d.get("title", ""), d.get("replay_start_utc"))
    L = cand.window_end_utc - cand.window_start_utc
    ft0 = cand.window_start_utc - job.raw_start_utc + job.raw_video_offset
    asr = None if fresh_asr else d.get("asr")
    if asr is None:
        t = time.time()
        asr = await asyncio.get_running_loop().run_in_executor(None, transcribe_file, str(raw), ft0, L)
        job.timings["asr_s"] = round(time.time() - t, 2)
    need_judge = judge or d.get("status", "").startswith(("deferred", "rejected"))
    if need_judge:
        if not d.get("judge_input"):
            raise SystemExit("--judge needs the saved judge input (<cid>.job.json / .pending.json); none found")
        inp = _judge_input(d["judge_input"], meth.input_cls)
        if fresh_asr:  # the judge reads the new transcript (same line format as ClipWorker.build_input)
            inp.transcript_lines = [f"[t={g['start']:.1f}s] {g['text']}" for g in asr.get("segments", [])]
        inp.frames = await sample_frames(raw, ft0, L, s.judge.n_frames, s.judge.frame_width, s.judge.frame_quality)
        w = ClipWorker(sess)
        if layout:  # force the layout after the judge decides
            orig = w.judge.decide

            async def decide(i):
                r = await orig(i)
                r.decision = r.decision.model_copy(update={"layout": layout})
                return r

            w.judge.decide = decide  # type: ignore[method-assign]
        moved: list[tuple[Path, Path]] = []
        if fresh_asr and base is not None:
            # a new decision may bring a new title: move the old files aside (so an unchanged title keeps its
            # name, not " (2)"), write the clip under its title, then drop them (back on an error)
            for ext in (".mp4", ".json", ".jpg"):  # str + ext: a title may contain dots
                src = Path(str(base) + ext)
                if src.exists():
                    dst = src.with_name(src.name + ".prev")
                    src.replace(dst)
                    moved.append((dst, src))
            base = None
        try:
            rec = await w.judge_and_render(job, inp, asr, base_path=base if base else None)
        except BaseException:
            for dst, src in moved:
                dst.replace(src)
            raise
        for dst, _ in moved:
            dst.unlink(missing_ok=True)
    else:
        j = dict(d["judge"])
        if j.get("layout") not in ("center_crop", "fill_blur"):  # a forced layout the judge can't pick (stack)
            j["layout"] = j.get("layout_suggested") or "fill_blur"
        fin = Finalized(**j["final"])
        model = meth.decision_model
        dec = model(**{k: j[k] for k in model.model_fields if k in j})
        if layout:
            dec = dec.model_copy(update={"layout": layout})
        t = time.time()
        out = await render_clip(sess, job, dec, fin, asr, base)
        job.timings["render_s"] = round(time.time() - t, 2)
        rec = {"status": "accepted", "judge": {**j, "layout": dec.layout}, **out,
               "final_start_utc": cand.window_start_utc + fin.start_s, "final_end_utc": cand.window_start_utc + fin.end_s}
        rec["vod_t"] = (rec["final_start_utc"] - sess.replay_info["start_utc"]) if sess.replay_info else None
        rec["latency"] = {"render_s": job.timings["render_s"]}
        _write_sidecar(sess, rec, job, dec, fin)
    log_rec = {"candidate_id": cand.id, "video_id": cand.video_id, "status": rec["status"], "note": "clipbot render",
               "onset_utc": cand.onset_utc, "peak_utc": cand.peak_utc, "score_max": cand.score_max,
               "window": [cand.window_start_utc, cand.window_end_utc], "features": cand.features_snapshot,
               "timings": job.timings, "raw_path": str(raw), "raw_start_utc": job.raw_start_utc,
               "raw_video_offset": job.raw_video_offset,
               **{k: v for k, v in rec.items() if k not in ("status", "final_words", "console_logged")}}
    store.log_candidate(log_rec)
    if rec["status"] != "accepted" and d.get("status", "").startswith(("deferred", "rejected")):
        pass  # still pending (budget/rate limit) or rejected by the judge: pending file stays for inspection
    return rec


def _write_sidecar(sess, rec, job, dec, fin) -> None:
    from .clip.worker import ClipWorker

    w = ClipWorker.__new__(ClipWorker)
    w.sess = sess
    ClipWorker._finish_sidecar(w, rec, job, dec, fin, None)


def rerender(s: Settings, path: Path, judge: bool = False, layout: str | None = None, fresh_asr: bool = False) -> int:
    d, base = _resolve(path)
    if layout is None and s.render.layout != "auto":
        layout = s.render.layout
    rec = asyncio.run(_run(s, d, base, judge, layout, fresh_asr))
    st = rec["status"]
    if st == "accepted":
        r = rec.get("render", {})
        event(log, f"rendered {rec.get('clip_path')} ({r.get('layout')}, {r.get('width')}x{r.get('height')}, "
                   f"{r.get('duration', 0):.1f}s, {r.get('lufs')} LUFS)", console=True)
        return 0
    event(log, f"not rendered: {st}" + (f" ({rec.get('note')})" if rec.get("note") else ""), console=True)
    return 1
