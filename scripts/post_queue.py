"""Post queue for campaign clips: upload copies under 10 MB, and what is left to post where.

The scheduled posting runs (docs/posting-runbook.md) read and update the queue only through
this script, so the JSON stays valid and every change is timestamped.

Run from the repo root:
  python scripts/post_queue.py list
  python scripts/post_queue.py add <clip.mp4>... [--campaign <name>] [--platforms youtube,tiktok,instagram,x] [--approve]
  python scripts/post_queue.py approve <id>...            (or --all)
  python scripts/post_queue.py next                       claim the next clip to post now, as JSON ("null" when done)
  python scripts/post_queue.py record <id> <platform> <url>
  python scripts/post_queue.py submitted <id> <platform>
  python scripts/post_queue.py hold <id> <reason>         stop posting an item until someone looks at it
  python scripts/post_queue.py note <id> <text>
  python scripts/post_queue.py lock | heartbeat | unlock  one posting run at a time

Batches: each night has two posting rounds. Each platform gets at most `daily_cap` posts per
calendar day (settings.daily_cap, default 10, counted per platform). `next` claims a clip together
with `post_now`: the platforms from its todo that still have room today; platforms without room
stay in todo for a later day. Before settings.round2_from (default 02:30) `next` stops once half
of today's posts (rounded up) are claimed, so the work splits across the two rounds; from
round2_from on it hands out the rest. A clip claimed today but not finished comes back first.

Files (gitignored): buffer/post-queue.json, buffer/upload/<campaign>/<clip name>.mp4.
Campaigns are defined by hand in the queue file's "campaigns" object.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUEUE = ROOT / "buffer" / "post-queue.json"
UPLOADS = ROOT / "buffer" / "upload"
LOCK = ROOT / "buffer" / "post-run.lock"
PLATFORMS = ["youtube", "tiktok", "instagram", "x"]  # posting order inside a slot
MAX_BYTES = 9_500_000  # Claude in Chrome's file_upload takes at most 10 MB
TARGET_BYTES = 9_200_000
AUDIO_KBPS = 128
LOCK_MINUTES = 30  # a lock without a heartbeat for this long is stale
DEFAULT_SETTINGS = {"daily_cap": 10, "round2_from": "02:30"}


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load() -> dict:
    q = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else {"campaigns": {}, "items": []}
    q["settings"] = {**DEFAULT_SETTINGS, **q.get("settings", {})}
    return q


def save(q: dict) -> None:
    QUEUE.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE.with_suffix(".tmp")
    tmp.write_text(json.dumps(q, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, QUEUE)


def item(q: dict, id_: int) -> dict:
    for it in q["items"]:
        if it["id"] == id_:
            return it
    sys.exit(f"no item {id_}")


def duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return float(out.strip())


def upload_copy(src: Path, dst: Path) -> None:
    """Copy src to dst, re-encoding with 2-pass x264 when it is too big to upload."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.stat().st_size <= MAX_BYTES:
        shutil.copy2(src, dst)
        return
    v_kbps = int((TARGET_BYTES * 8 / duration(src) / 1000 - AUDIO_KBPS) * 0.97)
    with tempfile.TemporaryDirectory() as td:
        log = str(Path(td) / "x264")
        tmp = Path(td) / "out.mp4"
        common = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-c:v", "libx264", "-preset", "slow",
                  "-b:v", f"{v_kbps}k", "-pix_fmt", "yuv420p", "-passlogfile", log]
        subprocess.run(common + ["-pass", "1", "-an", "-f", "mp4", os.devnull], check=True)
        subprocess.run(common + ["-pass", "2", "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k",
                                 "-movflags", "+faststart", str(tmp)], check=True)
        if tmp.stat().st_size > MAX_BYTES:
            sys.exit(f"{src.name}: copy is still {tmp.stat().st_size} bytes")
        shutil.move(str(tmp), dst)


def cmd_add(q: dict, a) -> None:
    camp = None
    if a.campaign:
        camp = q["campaigns"].get(a.campaign)
        if camp is None:
            sys.exit(f"unknown campaign {a.campaign!r}; add it to {QUEUE} under \"campaigns\" first")
    platforms = a.platforms.split(",")
    for p in platforms:
        if p not in PLATFORMS:
            sys.exit(f"unknown platform {p!r}")
    known = {it["source"] for it in q["items"]}
    for clip in a.clips:
        src = Path(clip).resolve()
        rel = src.relative_to(ROOT).as_posix()
        if rel in known:
            print(f"already queued: {rel}")
            continue
        dst = UPLOADS / (a.campaign or "no-campaign") / src.name
        if not dst.exists():
            upload_copy(src, dst)
        title = src.stem
        q["items"].append({
            "id": max((it["id"] for it in q["items"]), default=0) + 1,
            "campaign": a.campaign,
            "title": title,
            "caption": f"{title} {camp['hashtags']}" if camp else title,
            "source": rel,
            "file": dst.relative_to(ROOT).as_posix(),
            "approved": a.approve,
            "todo": [p for p in PLATFORMS if p in platforms],
            "posts": {},
            "hold": None,
            "notes": [],
            "added": now(),
        })
        print(f"queued #{q['items'][-1]['id']}: {title}  ({dst.stat().st_size / 1e6:.1f} MB)")


def cmd_next(q: dict, _a) -> bool:
    today = date.today().isoformat()
    cap = q["settings"]["daily_cap"]
    live = [it for it in q["items"] if it["approved"] and it["todo"] and not it["hold"]]
    claimed = [it for it in q["items"] if it.get("claimed_on") == today]
    used = {p: sum(p in it.get("post_now", []) for it in claimed) for p in PLATFORMS}
    # a clip claimed earlier today that still has claimed platforms left comes back first
    pick = next((it for it in live if it.get("claimed_on") == today
                 and set(it.get("post_now", [])) & set(it["todo"])), None)
    if pick is None:
        pending = [it for it in live if it.get("claimed_on") != today]
        room = dict(used)
        plan = []  # (clip, platforms it would get today), in queue order
        for it in pending:
            ps = [p for p in it["todo"] if room[p] < cap]
            if ps:
                plan.append((it, ps))
                for p in ps:
                    room[p] += 1
        done = sum(used.values())  # posts claimed today
        target = done + sum(len(ps) for _, ps in plan)
        round2 = datetime.now().strftime("%H:%M") >= q["settings"]["round2_from"]
        limit = target if round2 else -(-target // 2)
        if not plan or done >= limit:
            capped = [p for p in PLATFORMS if used[p] >= cap]
            why = ("round 1 done ({}/{} posts); the rest is for round 2".format(done, limit) if plan else
                   "daily cap of {} reached on {}; nothing else to post today".format(cap, ", ".join(capped)) if capped and pending else
                   "no approved clips left to post")
            print("null")
            print(why, file=sys.stderr)
            return False
        pick, ps = plan[0]
        pick["claimed_on"] = today
        pick["claimed_at"] = now()
        pick["post_now"] = ps
    out = dict(pick)
    out["post_now"] = [p for p in pick["post_now"] if p in pick["todo"]]
    out["campaign_info"] = q["campaigns"].get(pick["campaign"]) if pick["campaign"] else None
    out["file_abs"] = str(ROOT / pick["file"])
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return True


def cmd_list(q: dict, _a) -> None:
    for it in q["items"]:
        state = "HOLD" if it["hold"] else ("todo " + ",".join(it["todo"]) if it["todo"] else "done")
        unsub = [p for p, v in it["posts"].items() if not v.get("submitted_at")]
        flag = "approved" if it["approved"] else "NOT approved"
        day = it.get("claimed_on") or ""
        print(f"#{it['id']:<3} {flag:<12} {day:<10} {state:<34} {it['title']}"
              + (f"  [not submitted: {','.join(unsub)}]" if unsub else ""))


def cmd_record(q: dict, a) -> None:
    it = item(q, a.id)
    if a.platform not in PLATFORMS:
        sys.exit(f"unknown platform {a.platform!r}")
    it["posts"][a.platform] = {"url": a.url, "posted_at": now(), "submitted_at": None}
    if a.platform in it["todo"]:
        it["todo"].remove(a.platform)


def cmd_submitted(q: dict, a) -> None:
    it = item(q, a.id)
    if a.platform not in it["posts"]:
        sys.exit(f"#{a.id} has no {a.platform} post recorded")
    it["posts"][a.platform]["submitted_at"] = now()


def cmd_approve(q: dict, a) -> None:
    ids = [it["id"] for it in q["items"]] if a.all else a.ids
    for i in ids:
        item(q, i)["approved"] = True


def cmd_hold(q: dict, a) -> None:
    it = item(q, a.id)
    it["hold"] = a.reason
    it["notes"].append(f"{now()} HOLD: {a.reason}")


def cmd_note(q: dict, a) -> None:
    item(q, a.id)["notes"].append(f"{now()} {a.text}")


def cmd_lock(_q, _a) -> None:
    if LOCK.exists():
        age = datetime.now().timestamp() - LOCK.stat().st_mtime
        if age < LOCK_MINUTES * 60:
            sys.exit(f"LOCKED: another posting run started {int(age // 60)} min ago ({LOCK.read_text().strip()})")
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(now() + "\n")
    print("locked")


def cmd_heartbeat(_q, _a) -> None:
    if not LOCK.exists():
        sys.exit("not locked")
    os.utime(LOCK)
    print("ok")


def cmd_unlock(_q, _a) -> None:
    LOCK.unlink(missing_ok=True)
    print("unlocked")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("next")
    s = sub.add_parser("add")
    s.add_argument("clips", nargs="+")
    s.add_argument("--campaign", default=None, help="campaign key from the queue file; omit for clips with no campaign")
    s.add_argument("--platforms", default=",".join(PLATFORMS))
    s.add_argument("--approve", action="store_true")
    s = sub.add_parser("approve")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("record")
    s.add_argument("id", type=int)
    s.add_argument("platform")
    s.add_argument("url")
    s = sub.add_parser("submitted")
    s.add_argument("id", type=int)
    s.add_argument("platform")
    s = sub.add_parser("hold")
    s.add_argument("id", type=int)
    s.add_argument("reason")
    s = sub.add_parser("note")
    s.add_argument("id", type=int)
    s.add_argument("text")
    sub.add_parser("lock")
    sub.add_parser("heartbeat")
    sub.add_parser("unlock")
    a = p.parse_args()

    q = load()
    changed = globals()[f"cmd_{a.cmd}"](q, a)
    if a.cmd not in ("list", "next", "lock", "heartbeat", "unlock") or (a.cmd == "next" and changed):
        save(q)


if __name__ == "__main__":
    main()
