"""Post queue: what to post where, upload copies under 10 MB, and the near-miss review hand-off.

The scheduled posting runs (docs/posting-runbook.md) read and update the queue only through
`python scripts/post_queue.py ...` (a thin wrapper around `main()` here), so the JSON stays valid and
every change is timestamped. The clip pipeline adds clips through `enqueue()`.

How clips get in:
- Clips that clear the judge's bar (judge.min_score) and are rendered into the main output dir are
  queued and approved automatically (settings `queue.auto_queue`).
- Near misses (score from `queue.review_min_score` up to the bar) are rendered into the review dir
  (`review/`) instead. The user rates them in `clipbot review --near-misses`; a 👍 queues the clip,
  approved (`sync-review`, also run by the review server after each rating). A later 👎 unapproves
  it again if nothing has been posted yet.
- By hand: `add <clip.mp4>... [--approve]`.
Two queues share the file (items carry `"queue": "main"` or `"live"`; the ids are shared). The rule
(queue_for(), user 2026-12-07): the main queue is only for campaign clips cut from past VODs;
everything else goes to the live queue, above all every clip the live watcher (`clipbot watch`)
cuts, campaign or not and however many streams run at once.
- live: posted to every platform as soon as it's queued (a posting run every few minutes calls
  `next-live`), with no daily cap; a backlog (clips older than settings.live_fresh_min, and clips added
  with `--backlog`, e.g. a batch cut from past VODs) drains one per settings.live_every_min (240 since
  2026-12-11: Camila's VOD clips, one every 4 hours). The backlog keeps its own clock: a fresh live clip
  posts at once and doesn't push the next backlog post back (user, 2026-12-11).
- main: posted by the nightly slot C runs (`next`, US peak hours) under the daily cap.
A clip's campaign is matched from its channel and video (each campaign's `channels` and optional
`video_ids` in the queue file); a clip that matches none is posted without submitting.
Caption: the title, then the campaign's required hashtags, then the clip's own 2-3 hashtags (the
judge's `hashtags`, user 2026-12-07), at most MAX_TAGS tags in all.

Commands (run from the repo root):
  python scripts/post_queue.py list
  python scripts/post_queue.py add <clip.mp4>... [--campaign <name>] [--platforms youtube,tiktok,instagram,x] [--approve] [--queue main|live] [--backlog]
  python scripts/post_queue.py approve <id>...            (or --all)
  python scripts/post_queue.py sync-review                queue 👍-rated near misses from review/labels.jsonl
  python scripts/post_queue.py next                       main queue: claim the next clip to post now, as JSON ("null" when done)
  python scripts/post_queue.py next-live                  live queue: claim the clip to post now, as JSON ("null" when none is due)
  python scripts/post_queue.py record <id> <platform> <url>
  python scripts/post_queue.py submitted <id> <platform>
  python scripts/post_queue.py hold <id> <reason>         stop posting an item until someone looks at it
  python scripts/post_queue.py note <id> <text>
  python scripts/post_queue.py tags <id> <tag>...         set a clip's own hashtags (before it's posted)
  python scripts/post_queue.py move {main|live} <id>...   move items to the other queue (before they're posted)
  python scripts/post_queue.py pause|unpause <platform>    stop/restart posting to one platform (e.g. a bot check)
  python scripts/post_queue.py only-channels [<channel>...]  post only these channels' clips (none: every channel)
  python scripts/post_queue.py release <id>               lift an item's hold
  python scripts/post_queue.py lock | heartbeat | unlock  one posting run at a time

Main queue priority: campaign clips are posted before clips with no campaign, whatever order they were queued in, so
a campaign clip queued late takes today's slots and a no-campaign clip waits for a later day instead
(queue order inside each group). A clip claimed earlier today and only partly posted still comes first.

Batches: each night has two posting rounds. Each platform gets at most `daily_cap` posts per
calendar day (settings.daily_cap in the queue file, default 3, counted per platform). `next` claims
a clip together with `post_now`: the platforms from its todo that still have room today; platforms
without room stay in todo for a later day. Before settings.round2_from (default 02:30) `next` stops
once half of today's posts (rounded up) are claimed, so the work splits across the two rounds; from
round2_from on it hands out the rest. A clip claimed today but not finished comes back first.

Paused platforms (settings.paused, user 2026-12-07): `next` and `next-live` hand out no posts for a
paused platform; it stays in each clip's todo, and the clip still posts everywhere else. After
`unpause`, live clips that only miss the paused platform drain like a backlog, one per live_every_min,
so a catch-up doesn't post a burst (5 Instagram Reels in 20 min got the account a bot check).

Minimum gap per platform (settings.min_gap_min, default Instagram 120 min, user 2026-12-08; 30 until a third bot check that evening): a platform
gets at most one post per gap, counted from its last post or hand-out. Inside the gap it's left out of
post_now like a paused one; next-live then catches the missed posts up one per gap, newest first,
without holding up the hourly backlog.

Files (gitignored): buffer/post-queue.json, buffer/upload/<campaign>/<clip name>.mp4.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from . import media  # finds ffmpeg/ffprobe off PATH too (winget installs, the ffmpeg_path setting)

ROOT = Path(__file__).resolve().parents[2]
PLATFORMS = ["youtube", "tiktok", "instagram", "x"]  # posting order inside a slot
MAX_BYTES = 9_500_000  # Claude in Chrome's file_upload takes at most 10 MB
TARGET_BYTES = 9_200_000
AUDIO_KBPS = 128
LOW_KBPS_720P = 1800  # below this video bitrate the upload copy is scaled down to 720x1280
LOCK_MINUTES = 30  # a run lock without a heartbeat for this long is stale
DEFAULT_SETTINGS = {"daily_cap": 3, "round2_from": "02:30",  # main queue: 3 while the accounts are new (2026-12-06)
                    "live_fresh_min": 120,  # live queue: a clip this new posts on the next run...
                    "live_every_min": 60,  # ...an older one (a backlog) at most one an hour
                    "paused": [],  # platforms nothing gets posted to for now (pause/unpause)
                    "min_gap_min": {"instagram": 120},  # at most one post per this many minutes, per platform
                    "only_channels": []}  # non-empty: next/next-live hand out only clips from these channels
LIVE_SLACK_MIN = 0  # live runs fire every few minutes now, so the backlog needs no early-fire slack
REVIEW_DIR = "review"


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Paths:
    def __init__(self, root: Path = ROOT):
        self.root = Path(root)
        self.queue = self.root / "buffer" / "post-queue.json"
        self.uploads = self.root / "buffer" / "upload"
        self.run_lock = self.root / "buffer" / "post-run.lock"
        self.file_lock = self.root / "buffer" / "post-queue.json.lock"


def load(p: Paths) -> dict:
    q = json.loads(p.queue.read_text(encoding="utf-8")) if p.queue.exists() else {"campaigns": {}, "items": []}
    q["settings"] = {**DEFAULT_SETTINGS, **q.get("settings", {})}
    return q


def save(p: Paths, q: dict) -> None:
    p.queue.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.queue.with_suffix(".tmp")
    tmp.write_text(json.dumps(q, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p.queue)


@contextmanager
def locked(p: Paths, timeout_s: float = 120.0):
    """Exclusive access to the queue file: the pipeline and a posting run may write at the same time."""
    p.file_lock.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    while True:
        try:
            fd = os.open(p.file_lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - p.file_lock.stat().st_mtime > 300:  # left behind by a crash
                    p.file_lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.time() - t0 > timeout_s:
                raise TimeoutError(f"queue file locked: {p.file_lock}")
            time.sleep(0.2)
    try:
        yield
    finally:
        p.file_lock.unlink(missing_ok=True)


def item(q: dict, id_: int) -> dict:
    for it in q["items"]:
        if it["id"] == id_:
            return it
    sys.exit(f"no item {id_}")


# ----------------------------------------------------------------------------- upload copies

def duration(path: Path) -> float:
    out = subprocess.run(
        [media.ffprobe(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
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
        # x264 can overshoot the asked bitrate on busy footage (2026-12-10: a 19.7 s Pilat clip came out
        # 9.54 MB against a 9.2 MB target): encode again at a bitrate scaled down by the overshoot.
        for _ in range(3):
            # long clips (rounds, 1-2 min) get too few bits for 1080x1920: 720x1280 looks better at that rate
            scale = ["-vf", "scale=720:-2:flags=lanczos"] if v_kbps < LOW_KBPS_720P else []
            common = [media.ffmpeg(), "-y", "-v", "error", "-i", str(src), *scale, "-c:v", "libx264", "-preset", "slow",
                      "-b:v", f"{v_kbps}k", "-pix_fmt", "yuv420p", "-passlogfile", log]
            subprocess.run(common + ["-pass", "1", "-an", "-f", "mp4", os.devnull], check=True)
            subprocess.run(common + ["-pass", "2", "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k",
                                     "-movflags", "+faststart", str(tmp)], check=True)
            size = tmp.stat().st_size
            if size <= MAX_BYTES:
                shutil.move(str(tmp), dst)
                return
            v_kbps = int(v_kbps * TARGET_BYTES / size * 0.97)
        raise RuntimeError(f"{src.name}: upload copy is still {size} bytes")


# ----------------------------------------------------------------------------- adding clips

def _norm_channel(ch: str) -> str:
    ch = ch.strip().lower().lstrip("@")
    return ch.split(":", 1)[1] if ch.startswith(("twitch:", "kick:")) else ch


def clip_origin(clip: Path) -> tuple[str, str]:
    """(channel, video_id) of a clip stored as <root>/<date>/<channel>/<video_id>/<title>.mp4."""
    return clip.parent.parent.name, clip.parent.name


def campaign_for(q: dict, channel: str, video_id: str) -> str | None:
    ch = _norm_channel(channel)
    for key, camp in q["campaigns"].items():
        if ch in {_norm_channel(c) for c in camp.get("channels", [])} and (
                not camp.get("video_ids") or video_id in camp["video_ids"]):
            return key
    return None


MAX_TAGS = 5  # campaign tags + the judge's, in one caption
SPAM_TAGS = {"#fyp", "#foryou", "#foryoupage", "#viral", "#trending", "#funny", "#shorts", "#reels", "#xyzbca"}


def clean_tags(tags) -> list[str]:
    """Lowercase #tags, letters/digits only, deduped, generic reach-bait dropped."""
    out = []
    for t in tags if not isinstance(tags, str) else tags.split():
        t = "#" + "".join(c for c in str(t).lower() if c.isalnum())
        if len(t) > 1 and t not in SPAM_TAGS and t not in out:
            out.append(t)
    return out


def build_caption(title: str, campaign_tags: str | None, tags: list[str]) -> str:
    """Title, then the campaign's required tags, then the clip's own (up to MAX_TAGS in all)."""
    req = (campaign_tags or "").split()
    extra = [t for t in clean_tags(tags) if t.lower() not in {r.lower() for r in req}]
    return " ".join([title, *req, *extra[:max(0, MAX_TAGS - len(req))]])


def clip_tags(src: Path) -> list[str]:
    """The judge's hashtags from the clip's sidecar JSON (none for older clips)."""
    try:
        meta = json.loads(src.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return clean_tags((meta.get("judge") or {}).get("hashtags") or [])[:3]


def queue_of(it: dict) -> str:
    return it.get("queue") or "main"


def clip_is_live(src: Path) -> bool:
    """Whether the clip was cut from a live stream (sidecar `mode`, written since 2026-12-07; older
    clips count as not live)."""
    try:
        return json.loads(src.with_suffix(".json").read_text(encoding="utf-8")).get("mode") == "live"
    except (OSError, ValueError):
        return False


def queue_for(campaign: str | None, live: bool) -> str:
    """The main queue is only for campaign clips cut from past VODs; everything else, live clips first
    of all, posts from the live queue as soon as it's ready (user, 2026-12-07)."""
    return "main" if campaign and not live else "live"


def enqueue(clip: Path, *, approved: bool, origin: str, root: Path = ROOT, campaign: str | None = None,
            platforms: list[str] | None = None, queue: str | None = "main", live: bool | None = None,
            backlog: bool = False) -> dict | None:
    """Queue one rendered clip (makes the upload copy first). Returns the new item, or None when the
    clip is already queued. campaign=None matches one from the clip's channel and video id.
    queue: "main" (nightly runs, daily cap), "live" (posted as soon as it's ready, see the module
    docstring) or None to pick by queue_for() (live=None reads it from the clip's sidecar)."""
    if queue not in ("main", "live", None):
        raise ValueError(f"unknown queue {queue!r}")
    p = Paths(root)
    src = Path(clip).resolve()
    rel = src.relative_to(p.root.resolve()).as_posix()
    q = load(p)
    if any(it["source"] == rel for it in q["items"]):
        return None
    camp_key = campaign or campaign_for(q, *clip_origin(src))
    if camp_key and camp_key not in q["campaigns"]:
        raise ValueError(f"unknown campaign {camp_key!r}; add it to {p.queue} under \"campaigns\" first")
    if queue is None:
        queue = queue_for(camp_key, clip_is_live(src) if live is None else live)
    dst = p.uploads / (camp_key or "no-campaign") / src.name
    if not dst.exists():
        upload_copy(src, dst)  # slow (2-pass encode): outside the file lock
    with locked(p):
        q = load(p)
        if any(it["source"] == rel for it in q["items"]):
            return None
        camp = q["campaigns"].get(camp_key) if camp_key else None
        title = src.stem
        tags = clip_tags(src)
        it = {
            "id": max((it["id"] for it in q["items"]), default=0) + 1,
            "queue": queue,
            "campaign": camp_key,
            "title": title,
            "hashtags": tags,
            "caption": build_caption(title, camp["hashtags"] if camp else None, tags),
            "source": rel,
            "file": dst.relative_to(p.root).as_posix(),
            "origin": origin,
            "approved": approved,
            "todo": [x for x in PLATFORMS if x in (platforms or PLATFORMS)],
            "posts": {},
            "hold": None,
            "notes": [],
            "added": now(),
        }
        if backlog:  # never fresh: drains one per live_every_min
            it["backlog"] = True
        q["items"].append(it)
        save(p, q)
    return it


def sync_review(root: Path = ROOT, review_dir: Path | None = None) -> list[str]:
    """Apply the latest 👍/👎 per near miss in <review>/labels.jsonl to the queue. Returns what changed."""
    from .eval.review_server import find_clips, read_labels

    p = Paths(root)
    rdir = Path(review_dir) if review_dir else p.root / REVIEW_DIR
    labels = read_labels(rdir / "labels.jsonl")
    if not labels:
        return []
    clips = {c["id"]: rdir / c["clip"] for c in find_clips(rdir)}
    changed = []
    for cid, lab in labels.items():
        mp4 = clips.get(cid)
        if mp4 is None:
            continue
        rel = mp4.resolve().relative_to(p.root.resolve()).as_posix()
        q = load(p)
        cur = next((it for it in q["items"] if it["source"] == rel), None)
        if lab["label"] == "up":
            if cur is None:
                it = enqueue(mp4, approved=True, origin="near miss, rated 👍", root=p.root, queue=None)
                if it:
                    changed.append(f"queued #{it['id']}: {it['title']}")
            elif not cur["approved"]:
                with locked(p):
                    q = load(p)
                    it = next(it for it in q["items"] if it["source"] == rel)
                    it["approved"] = True
                    it["notes"].append(f"{now()} approved: rated 👍 in review")
                    save(p, q)
                changed.append(f"approved #{it['id']}: {it['title']}")
        elif cur is not None and cur["approved"] and not cur["posts"]:
            with locked(p):
                q = load(p)
                it = next(it for it in q["items"] if it["source"] == rel)
                it["approved"] = False
                it["notes"].append(f"{now()} unapproved: rated 👎 in review")
                save(p, q)
            changed.append(f"unapproved #{it['id']}: {it['title']}")
    return changed


# ----------------------------------------------------------------------------- commands

def cmd_add(p: Paths, a) -> None:
    platforms = a.platforms.split(",")
    for x in platforms:
        if x not in PLATFORMS:
            sys.exit(f"unknown platform {x!r}")
    for clip in a.clips:
        try:
            it = enqueue(Path(clip), approved=a.approve, origin="added by hand", root=p.root,
                         campaign=a.campaign, platforms=platforms, queue=a.queue, backlog=a.backlog)
        except ValueError as e:
            sys.exit(str(e))
        if it is None:
            print(f"already queued: {clip}")
        else:
            size = (p.root / it["file"]).stat().st_size / 1e6
            print(f"queued #{it['id']} ({it['queue']}): {it['title']}  [{it['campaign'] or 'no campaign'}]  ({size:.1f} MB)")


def cmd_sync_review(p: Paths, a) -> None:
    for line in sync_review(p.root, a.dir) or ["nothing to sync"]:
        print(line)


def cmd_next(p: Paths, _a) -> None:
    with locked(p):
        q = load(p)
        today = date.today().isoformat()
        cap = q["settings"]["daily_cap"]
        cool = cooling(q)
        live = [it for it in q["items"] if it["approved"] and open_todo(q, it, cool) and not it["hold"]
                and queue_of(it) == "main" and channel_allowed(q, it)]
        claimed = [it for it in q["items"] if it.get("claimed_on") == today and queue_of(it) == "main"]
        used = {x: sum(x in it.get("post_now", []) for it in claimed) for x in PLATFORMS}
        # a clip claimed earlier today that still has claimed platforms left comes back first
        pick = next((it for it in live if it.get("claimed_on") == today
                     and set(it.get("post_now", [])) & set(open_todo(q, it, cool))), None)
        if pick is not None:
            ps = [x for x in pick["post_now"] if x in open_todo(q, pick, cool)]
        else:
            # campaign clips first (they pay), then the rest; queue order inside each group
            pending = sorted((it for it in live if it.get("claimed_on") != today), key=lambda it: not it["campaign"])
            room = dict(used)
            plan = []  # (clip, platforms it would get today), in posting order
            for it in pending:
                ps = [x for x in open_todo(q, it, cool) if room[x] < cap]
                if ps:
                    plan.append((it, ps))
                    for x in ps:
                        room[x] += 1
            done = sum(used.values())  # posts claimed today
            target = done + sum(len(ps) for _, ps in plan)
            round2 = datetime.now().strftime("%H:%M") >= q["settings"]["round2_from"]
            limit = target if round2 else -(-target // 2)
            if not plan or done >= limit:
                capped = [x for x in PLATFORMS if used[x] >= cap]
                why = ("round 1 done ({}/{} posts); the rest is for round 2".format(done, limit) if plan else
                       "daily cap of {} reached on {}; nothing else to post today".format(cap, ", ".join(capped))
                       if capped and pending else "no approved clips left to post")
                if cool:
                    why += f"; still inside the minimum gap: {', '.join(sorted(cool))}"
                print("null")
                print(why, file=sys.stderr)
                return
            pick, ps = plan[0]
            pick["claimed_on"] = today
            pick["claimed_at"] = now()
            pick["post_now"] = ps
        _stamp(q, ps)
        save(p, q)
    pick["_hand_out"] = ps
    _print_claim(p, q, pick)


def _last_post(q: dict, platform: str) -> datetime | None:
    """When a post to the platform last went out or was handed to a run (whichever is later)."""
    times = [it["posts"][platform]["posted_at"] for it in q["items"] if platform in it["posts"]]
    times += [q.get("platform_claims", {}).get(platform)]
    times = [datetime.fromisoformat(t) for t in times if t]
    return max(times, default=None)


def cooling(q: dict) -> set[str]:
    """Platforms still inside their settings.min_gap_min since their last post (user, 2026-12-08:
    Instagram at most one Reel per 2 hours, after three bot checks in a day)."""
    out = set()
    for x, gap in q["settings"]["min_gap_min"].items():
        last = _last_post(q, x)
        if last and (datetime.now(timezone.utc) - last).total_seconds() / 60 < float(gap):
            out.add(x)
    return out


def channel_allowed(q: dict, it: dict) -> bool:
    """settings.only_channels (user 2026-12-11: post only 7camilacampa7's clips while the rest waits on the
    reach gaps in docs/open-gaps.md): empty allows every clip."""
    only = q["settings"].get("only_channels") or []
    if not only:
        return True
    return _norm_channel(clip_origin(Path(it["source"]))[0]) in {_norm_channel(c) for c in only}


def open_todo(q: dict, it: dict, cool: set[str] | None = None) -> list[str]:
    """The item's todo minus the paused platforms and the ones still inside their minimum gap."""
    cool = cooling(q) if cool is None else cool
    return [x for x in it["todo"] if x not in q["settings"]["paused"] and x not in cool]


def _stamp(q: dict, platforms: list[str]) -> None:
    """Record that these platforms were just handed to a run (the minimum gap counts from here)."""
    claims = q.setdefault("platform_claims", {})
    for x in platforms:
        claims[x] = now()


def _print_claim(p: Paths, q: dict, pick: dict) -> None:
    out = dict(pick)
    out["post_now"] = pick.get("_hand_out") or [x for x in pick["post_now"] if x in pick["todo"]]
    out.pop("_hand_out", None)
    out["campaign_info"] = q["campaigns"].get(pick["campaign"]) if pick["campaign"] else None
    out["file_abs"] = str(p.root / pick["file"])
    print(json.dumps(out, ensure_ascii=False, indent=2))


def _age_min(iso: str) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60


def cmd_next_live(p: Paths, _a) -> None:
    """The next live clip to post now: one clip per call, to every platform left in its todo, no daily cap.
    A clip claimed earlier and not finished comes back first. Then fresh clips (queued within
    settings.live_fresh_min), which post right away: live clips are worth most while the moment is new
    (user, 2026-12-07). Older clips and `--backlog` clips (a backlog) go out at most one per
    settings.live_every_min, counted from the last backlog claim only: fresh clips skip the line without
    moving the backlog's clock (user, 2026-12-11). Campaign clips first, then queue order.
    "null" when nothing is due (the reason goes to stderr)."""
    with locked(p):
        q = load(p)
        cool = cooling(q)
        todo = {id(it): open_todo(q, it, cool) for it in q["items"]}
        live = [it for it in q["items"] if it["approved"] and todo[id(it)] and not it["hold"]
                and queue_of(it) == "live" and channel_allowed(q, it)]
        # a run that stopped partway (its claimed platforms aren't all posted) comes back first
        resumable = [it for it in live if it.get("claimed_at")
                     and set(it.get("post_now", [])) & set(todo[id(it)])]
        pick = resumable[0] if resumable else None
        if pick is not None:
            hand_out = [x for x in pick["post_now"] if x in todo[id(pick)]]
        else:
            last = max((datetime.fromisoformat(it["claimed_at"]) for it in q["items"]
                        if queue_of(it) == "live" and it.get("claimed_at") and it.get("claimed_as") == "backlog"),
                       default=None)
            every = float(q["settings"]["live_every_min"])
            age_min = (datetime.now(timezone.utc) - last).total_seconds() / 60 if last else None
            # unclaimed clips, and claimed ones that only miss a platform that was paused (a backlog)
            pending = sorted((it for it in live if it not in resumable), key=lambda it: not it["campaign"])
            fresh_min = float(q["settings"]["live_fresh_min"])
            fresh = [it for it in pending if not it.get("claimed_at") and not it.get("backlog")
                     and _age_min(it["added"]) < fresh_min]
            # clips already out elsewhere that only miss a gap-limited platform: newest first, one per gap,
            # outside the hourly backlog
            gapped = set(q["settings"]["min_gap_min"])
            catch_up = sorted((it for it in pending if it.get("claimed_at") and set(todo[id(it)]) & gapped),
                              key=lambda it: it["added"], reverse=True)
            catching_up = not fresh and bool(catch_up)
            if fresh:
                pick = fresh[0]
            elif catching_up:
                pick = catch_up[0]
            elif not pending or (age_min is not None and age_min < every - LIVE_SLACK_MIN):
                print("null")
                why = ("live queue empty" if not pending else
                       f"backlog: one clip per {every:.0f} min, the last was claimed {age_min:.0f} min ago "
                       f"({len(pending)} waiting)")
                if cool:
                    why += f"; still inside the minimum gap: {', '.join(sorted(cool))}"
                print(why, file=sys.stderr)
                return
            else:
                pick = pending[0]
            hand_out = todo[id(pick)]
            if catching_up:  # keep claimed_at: a catch-up post doesn't hold up the hourly backlog
                pick["post_now"] = sorted(set(pick.get("post_now", [])) | set(hand_out), key=PLATFORMS.index)
            else:
                pick["claimed_on"] = date.today().isoformat()
                pick["claimed_at"] = now()
                pick["claimed_as"] = "fresh" if fresh else "backlog"
                pick["post_now"] = hand_out
        _stamp(q, hand_out)
        save(p, q)
    pick["_hand_out"] = hand_out
    _print_claim(p, q, pick)


def cmd_move(p: Paths, a) -> None:
    """Move items to the other queue (only ones nothing was posted for yet)."""
    def fn(q):
        for i in a.ids:
            it = item(q, i)
            if it["posts"]:
                sys.exit(f"#{i} already has posts; not moved")
            it["queue"] = a.to
            for k in ("claimed_on", "claimed_at", "post_now"):
                it.pop(k, None)
            it["notes"].append(f"{now()} moved to the {a.to} queue")
    _edit(p, fn)


def cmd_tags(p: Paths, a) -> None:
    """Set a clip's own hashtags (2-3) and rebuild its caption; only before anything of it is posted."""
    def fn(q):
        it = item(q, a.id)
        if it["posts"]:
            sys.exit(f"#{a.id} already has posts; its caption stays as posted")
        camp = q["campaigns"].get(it["campaign"]) if it["campaign"] else None
        it["hashtags"] = clean_tags(a.tags)
        it["caption"] = build_caption(it["title"], camp["hashtags"] if camp else None, it["hashtags"])
        print(f"#{a.id}: {it['caption']}")
    _edit(p, fn)


def cmd_list(p: Paths, _a) -> None:
    q = load(p)
    if q["settings"]["paused"]:
        print("PAUSED: " + ", ".join(q["settings"]["paused"]) + " (nothing is posted there until unpause)")
    if q["settings"].get("only_channels"):
        print("ONLY: " + ", ".join(q["settings"]["only_channels"]) + " (other channels' clips wait)")
    for it in q["items"]:
        state = "HOLD" if it["hold"] else ("todo " + ",".join(it["todo"]) if it["todo"] else "done")
        unsub = [x for x, v in it["posts"].items() if not v.get("submitted_at")]
        flag = "approved" if it["approved"] else "NOT approved"
        day = it.get("claimed_on") or ""
        print(f"#{it['id']:<3} {queue_of(it):<4} {flag:<12} {day:<10} {state:<34} {it['title']}"
              + (f"  [not submitted: {','.join(unsub)}]" if unsub else ""))


def _edit(p: Paths, fn) -> None:
    with locked(p):
        q = load(p)
        fn(q)
        save(p, q)


def cmd_record(p: Paths, a) -> None:
    if a.platform not in PLATFORMS:
        sys.exit(f"unknown platform {a.platform!r}")

    def fn(q):
        it = item(q, a.id)
        it["posts"][a.platform] = {"url": a.url, "posted_at": now(), "submitted_at": None}
        if a.platform in it["todo"]:
            it["todo"].remove(a.platform)
    _edit(p, fn)


def cmd_submitted(p: Paths, a) -> None:
    def fn(q):
        it = item(q, a.id)
        if a.platform not in it["posts"]:
            sys.exit(f"#{a.id} has no {a.platform} post recorded")
        it["posts"][a.platform]["submitted_at"] = now()
    _edit(p, fn)


def cmd_approve(p: Paths, a) -> None:
    def fn(q):
        for i in ([it["id"] for it in q["items"]] if a.all else a.ids):
            item(q, i)["approved"] = True
    _edit(p, fn)


def cmd_hold(p: Paths, a) -> None:
    def fn(q):
        it = item(q, a.id)
        it["hold"] = a.reason
        it["notes"].append(f"{now()} HOLD: {a.reason}")
    _edit(p, fn)


def cmd_release(p: Paths, a) -> None:
    def fn(q):
        it = item(q, a.id)
        if not it["hold"]:
            sys.exit(f"#{a.id} isn't held")
        it["notes"].append(f"{now()} hold released (was: {it['hold']})")
        it["hold"] = None
    _edit(p, fn)


def cmd_unclaim(p: Paths, a) -> None:
    """A run handed this platform but posted nothing there (browser not connected, Share failed): put its
    minimum-gap clock back to its last real post, so the gap doesn't count a post that never happened
    (2026-12-09: a run after a reboot found no browser and blocked Instagram for 2 hours)."""
    def fn(q):
        claims = q.setdefault("platform_claims", {})
        posted = [v["posted_at"] for it in q["items"] for x, v in it.get("posts", {}).items()
                  if x == a.platform and v.get("posted_at")]
        if posted:
            claims[a.platform] = max(posted)
        else:
            claims.pop(a.platform, None)
        print(f"{a.platform}: gap counts from {claims.get(a.platform, 'no post yet')}")
    _edit(p, fn)


def _set_paused(p: Paths, platform: str, on: bool) -> None:
    if platform not in PLATFORMS:
        sys.exit(f"unknown platform {platform!r}")

    def fn(q):
        paused = [x for x in q["settings"]["paused"] if x != platform] + ([platform] if on else [])
        q.setdefault("settings", {})["paused"] = paused
        print("paused: " + (", ".join(paused) or "nothing"))
    _edit(p, fn)


def cmd_only_channels(p: Paths, a) -> None:
    def fn(q):
        q.setdefault("settings", {})["only_channels"] = list(a.channels)
        print("posting only: " + (", ".join(a.channels) or "every channel"))
    _edit(p, fn)


def cmd_pause(p: Paths, a) -> None:
    _set_paused(p, a.platform, True)


def cmd_unpause(p: Paths, a) -> None:
    _set_paused(p, a.platform, False)


def cmd_note(p: Paths, a) -> None:
    _edit(p, lambda q: item(q, a.id)["notes"].append(f"{now()} {a.text}"))


def cmd_lock(p: Paths, _a) -> None:
    lk = p.run_lock
    if lk.exists():
        age = time.time() - lk.stat().st_mtime
        if age < LOCK_MINUTES * 60:
            sys.exit(f"LOCKED: another posting run is active (last heartbeat {int(age // 60)} min ago, "
                     f"started {lk.read_text().strip()})")
    lk.parent.mkdir(parents=True, exist_ok=True)
    lk.write_text(now() + "\n")
    print("locked")


def cmd_heartbeat(p: Paths, _a) -> None:
    if not p.run_lock.exists():
        sys.exit("not locked")
    os.utime(p.run_lock)
    print("ok")


def cmd_unlock(p: Paths, _a) -> None:
    p.run_lock.unlink(missing_ok=True)
    print("unlocked")


def main(argv: list[str] | None = None, root: Path = ROOT) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="post_queue.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("next")
    sub.add_parser("next-live")
    s = sub.add_parser("move")
    s.add_argument("to", choices=["main", "live"])
    s.add_argument("ids", nargs="+", type=int)
    s = sub.add_parser("tags")
    s.add_argument("id", type=int)
    s.add_argument("tags", nargs="+", help="e.g. ishowspeed pingpong (the # is optional)")
    s = sub.add_parser("add")
    s.add_argument("clips", nargs="+")
    s.add_argument("--campaign", default=None, help="campaign key from the queue file (default: matched from the clip's channel)")
    s.add_argument("--platforms", default=",".join(PLATFORMS))
    s.add_argument("--approve", action="store_true")
    s.add_argument("--queue", choices=["main", "live"], default=None,
                   help="default: main for a campaign clip cut from a VOD, live for everything else")
    s.add_argument("--backlog", action="store_true",
                   help="live queue: never fresh, posts one per settings.live_every_min (a VOD batch)")
    s = sub.add_parser("sync-review")
    s.add_argument("--dir", type=Path, default=None, help=f"review dir (default: {REVIEW_DIR}/)")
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
    s = sub.add_parser("release")
    s.add_argument("id", type=int)
    for c in ("pause", "unpause", "unclaim"):
        s = sub.add_parser(c)
        s.add_argument("platform", choices=PLATFORMS)
    s = sub.add_parser("only-channels", help="post only clips from these channels (no arguments: every channel)")
    s.add_argument("channels", nargs="*")
    s = sub.add_parser("note")
    s.add_argument("id", type=int)
    s.add_argument("text")
    sub.add_parser("lock")
    sub.add_parser("heartbeat")
    sub.add_parser("unlock")
    a = ap.parse_args(argv)
    globals()["cmd_" + a.cmd.replace("-", "_")](Paths(root), a)


if __name__ == "__main__":
    main()
