"""Eval report: report.md (metrics) + contact_sheet.html (thumbnail, title, score, reason, player)."""
from __future__ import annotations

import html
import os
from pathlib import Path


def _rel(p: str | None, base: Path) -> str | None:
    if not p:
        return None
    try:
        return Path(os.path.relpath(p, base)).as_posix()
    except ValueError:
        return Path(p).as_uri()


def write_report(run_dir: Path, metrics: dict) -> None:
    o = metrics["overall"]
    lines = [f"# clipbot eval {metrics['run']}", "",
             f"config hash `{metrics['config_hash']}`, judge={'on' if metrics['judge'] else 'off'}", "",
             "Recall@10 rules: **point** = SPEC §10.3 (GT bin center inside [onset−10, peak+10]); "
             "**bin** = candidate window overlaps the GT heatmap bin (YouTube heatmaps have 100 bins, so "
             "bin width = VOD length / 100).", "", "## Overall (macro average over VODs)", "",
             "| metric | value |", "|---|---|"]
    for k, v in o.items():
        lines.append(f"| {k} | {v} |")
    lines += ["", "## Per VOD", ""]
    cols = ["hours", "candidates", "candidates_per_hour", "candidate_recall_point", "candidate_recall_bin",
            "accepted", "accepted_per_hour", "accepted_recall_point", "accepted_recall_bin", "judge_calls",
            "judge_usd_per_hour", "worker_s_p50", "worker_s_p95", "lag_final_s"]
    lines.append("| vod | " + " | ".join(cols) + " |")
    lines.append("|---|" + "---|" * len(cols))
    for vid, m in metrics["per_vod"].items():
        lines.append(f"| [{vid}](https://youtu.be/{vid}) | " + " | ".join(str(m.get(c, "")) for c in cols) + " |")
    lines += ["", "## Ground truth peaks and hits", ""]
    for vid, m in metrics["per_vod"].items():
        hp, hb = set(m.get("candidate_hits_point", [])), set(m.get("candidate_hits_bin", []))
        ap, ab = set(m.get("accepted_hits_point", [])), set(m.get("accepted_hits_bin", []))
        lines.append(f"### {vid}: {m.get('title', '')}")
        lines.append("")
        lines.append("| rank | t | bin | value | cand point | cand bin | acc point | acc bin |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for g in m["gt"]:
            r = g["rank"]
            lines.append(f"| {r} | [{_hms(g['t'])}](https://youtu.be/{vid}?t={int(g['t'])}) | "
                         f"{_hms(g['bin_start'])}–{_hms(g['bin_end'])} | {g['value']:.2f} | "
                         f"{'✔' if r in hp else ''} | {'✔' if r in hb else ''} | {'✔' if r in ap else ''} | "
                         f"{'✔' if r in ab else ''} |")
        lines.append("")
        lines.append(f"![features]({vid}_features.png)")
        lines.append("")
    (run_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


def _hms(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def write_contact_sheet(run_dir: Path, records: list[dict]) -> None:
    cards = []
    order = {"accepted": 0}
    for r in sorted(records, key=lambda r: (order.get(r["status"], 1), r.get("_vod", ""), r["peak_utc"])):
        j = r.get("judge") or {}
        st = r["status"]
        vid = r.get("_vod") or r.get("video_id")
        clip = _rel(r.get("clip_path"), run_dir)
        thumb = _rel(r.get("thumb_path"), run_dir)
        start = r.get("vod_t")
        link = f"https://youtu.be/{vid}?t={int(start)}" if start is not None else f"https://youtu.be/{vid}"
        media_html = ""
        if clip:
            media_html = (f'<video controls preload="none" poster="{html.escape(thumb or "")}" '
                          f'src="{html.escape(clip)}"></video>')
        elif thumb:
            media_html = f'<img src="{html.escape(thumb)}">'
        cards.append(f"""<div class="card {html.escape(st.split(':')[0])}">
{media_html}
<div class="meta"><b>{html.escape(j.get('title') or r['candidate_id'])}</b><br>
<span class="st">{html.escape(st)}</span> · judge {j.get('score', '–')}/10 · S={r.get('score_max')}
· {html.escape(j.get('category') or '')} · {html.escape(j.get('layout') or '')}<br>
<i>{html.escape(j.get('hook_text') or '')}</i><br>
<small>{html.escape(j.get('reason') or r.get('note') or '')}</small><br>
<a href="{link}" target="_blank">source @ {_hms(start) if start is not None else '?'}</a></div></div>""")
    doc = f"""<!doctype html><meta charset="utf-8"><title>clipbot contact sheet</title>
<style>body{{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:16px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:14px}}
.card{{background:#1c1c1c;border-radius:8px;overflow:hidden;border:2px solid #333}}
.card.accepted{{border-color:#2e7d32}} .card video,.card img{{width:100%;aspect-ratio:9/16;background:#000;object-fit:contain}}
.meta{{padding:8px;font-size:13px;line-height:1.35}} .st{{color:#9ccc65}} a{{color:#64b5f6}}</style>
<h2>clipbot contact sheet — {len(records)} candidates</h2><div class="grid">{''.join(cards)}</div>"""
    (run_dir / "contact_sheet.html").write_text(doc, encoding="utf-8")
