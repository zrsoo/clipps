"""`clipbot review` (SPEC §10.3): local review UI at http://127.0.0.1:8765.

Plays every accepted clip (sidecar `<clip>.json` + `<clip>.mp4` anywhere under the run dir) with 👍/👎 and
an optional note. Labels are appended to `<dir>/labels.jsonl` (latest label per candidate wins).
Precision = 👍 / rated. Keys: ←/→ (or j/k) navigate, 1 = 👍, 2 = 👎, space = play/pause.
Works on an eval run dir (default: newest under eval/runs) or on the live output dir.
"""
from __future__ import annotations

import json
import mimetypes
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlparse

if TYPE_CHECKING:  # stdlib-only at import: scripts/post_queue.py runs without the project's venv
    from ..config import Settings


def find_clips(root: Path) -> list[dict]:
    out = []
    for side in root.rglob("*.json"):
        if side.name in ("run.json", "metrics.json", "tune.json") or side.name.endswith((".job.json", ".pending.json")):
            continue
        mp4 = side.with_suffix(".mp4")
        if not mp4.exists():
            continue
        try:
            d = json.loads(side.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if "candidate_id" not in d:
            continue
        j = d.get("judge") or {}
        thumb = side.with_suffix(".jpg")
        out.append({
            "id": d["candidate_id"], "video_id": d.get("video_id"), "clip": mp4.relative_to(root).as_posix(),
            "thumb": thumb.relative_to(root).as_posix() if thumb.exists() else None,
            "title": j.get("title"), "hook": j.get("hook_text"), "score": j.get("score"),
            "category": j.get("category"), "reason": j.get("reason"), "layout": (d.get("render") or {}).get("layout"),
            "duration": d.get("duration"), "source": d.get("stream_url_at_t"), "peak_utc": d.get("peak_utc"),
        })
    out.sort(key=lambda c: (c["video_id"] or "", c["peak_utc"] or 0))
    return out


def read_labels(path: Path) -> dict[str, dict]:
    labels: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            labels[r["candidate_id"]] = r
    return labels


def stats(clips: list[dict], labels: dict[str, dict]) -> dict:
    ids = {c["id"] for c in clips}
    rated = [l for k, l in labels.items() if k in ids and l.get("label") in ("up", "down")]
    up = sum(1 for l in rated if l["label"] == "up")
    return {"clips": len(clips), "rated": len(rated), "up": up, "down": len(rated) - up,
            "precision": round(up / len(rated), 3) if rated else None}


PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>clipbot review</title>
<style>
body{margin:0;background:#0e0e0e;color:#eee;font-family:system-ui,sans-serif;display:flex;height:100vh}
#side{width:300px;overflow-y:auto;border-right:1px solid #333;font-size:13px}
#side div{padding:6px 10px;border-bottom:1px solid #222;cursor:pointer}
#side div.cur{background:#263238} .up{color:#81c784} .down{color:#e57373}
#main{flex:1;display:flex;gap:24px;padding:20px;align-items:flex-start}
video{height:calc(100vh - 40px);aspect-ratio:9/16;background:#000;border-radius:8px}
#info{max-width:520px;line-height:1.45} #info h2{margin:0 0 6px}
button{font-size:28px;padding:10px 22px;margin:8px 8px 8px 0;border-radius:10px;border:2px solid #444;background:#1c1c1c;color:#eee;cursor:pointer}
button.sel{border-color:#fff} textarea{width:100%;height:70px;background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:6px}
.muted{color:#999;font-size:13px} a{color:#64b5f6} kbd{background:#333;border-radius:3px;padding:0 4px}
</style></head><body>
<div id="side"></div>
<div id="main"><video id="v" controls autoplay></video>
<div id="info"><div id="stats" class="muted"></div><h2 id="t"></h2><div id="hook" style="font-weight:800"></div>
<p id="meta" class="muted"></p><p id="reason"></p><p><a id="src" target="_blank">source</a></p>
<button id="bu" title="1">👍</button><button id="bd" title="2">👎</button>
<textarea id="note" placeholder="optional note (saved with the label)"></textarea>
<p class="muted"><kbd>←</kbd>/<kbd>→</kbd> or <kbd>j</kbd>/<kbd>k</kbd> navigate · <kbd>1</kbd> 👍 · <kbd>2</kbd> 👎 · <kbd>space</kbd> play/pause</p></div></div>
<script>
let clips=[], labels={}, i=0;
const $=id=>document.getElementById(id);
async function load(){const r=await (await fetch('/api/clips')).json();clips=r.clips;labels=r.labels;
 i=Math.max(0,clips.findIndex(c=>!labels[c.id]));if(i<0)i=0;render();}
function side(){$('side').innerHTML=clips.map((c,k)=>{const l=labels[c.id];
 return `<div class="${k==i?'cur':''}" onclick="go(${k})">${l?(l.label=='up'?'<span class=up>👍</span>':'<span class=down>👎</span>'):'·'} ${k+1}. ${esc(c.title||c.id)}</div>`}).join('');}
function esc(s){return (s||'').replace(/[&<>"]/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[m]))}
function render(){if(!clips.length){$('t').textContent='No clips found';return}
 const c=clips[i],l=labels[c.id];$('v').src='/media/'+encodeURI(c.clip);if(c.thumb)$('v').poster='/media/'+encodeURI(c.thumb);
 $('t').textContent=c.title||c.id;$('hook').textContent=c.hook||'';
 $('meta').textContent=`${i+1}/${clips.length} · judge ${c.score}/10 · ${c.category} · ${c.layout} · ${(c.duration||0).toFixed(1)}s · ${c.video_id}`;
 $('reason').textContent=c.reason||'';$('src').href=c.source||'#';$('src').textContent=c.source||'';
 $('note').value=l?(l.note||''):'';$('bu').className=l&&l.label=='up'?'sel':'';$('bd').className=l&&l.label=='down'?'sel':'';
 side();stats();}
function stats(){const ids=new Set(clips.map(c=>c.id));const r=Object.values(labels).filter(l=>ids.has(l.candidate_id));
 const up=r.filter(l=>l.label=='up').length;$('stats').textContent=`rated ${r.length}/${clips.length} · 👍 ${up} · 👎 ${r.length-up}`+(r.length?` · precision ${(100*up/r.length).toFixed(0)}%`:'');}
function go(k){i=Math.min(clips.length-1,Math.max(0,k));render();}
async function label(v){const c=clips[i];const body={candidate_id:c.id,clip:c.clip,label:v,note:$('note').value};
 const r=await fetch('/api/label',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 if(r.ok){labels[c.id]=await r.json();if(i<clips.length-1)go(i+1);else render();}}
$('bu').onclick=()=>label('up');$('bd').onclick=()=>label('down');
document.addEventListener('keydown',e=>{if(e.target.tagName=='TEXTAREA')return;
 if(e.key=='ArrowRight'||e.key=='k')go(i+1);else if(e.key=='ArrowLeft'||e.key=='j')go(i-1);
 else if(e.key=='1')label('up');else if(e.key=='2')label('down');
 else if(e.key==' '){e.preventDefault();const v=$('v');v.paused?v.play():v.pause();}});
load();
</script></body></html>"""


def make_handler(root: Path, labels_path: Path, lock: threading.Lock, on_label=None):
    """on_label(): called in a background thread after each saved label (the near-miss review syncs the post queue)."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _json(self, obj, code=200):
            b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):  # noqa: N802
            path = unquote(urlparse(self.path).path)
            if path == "/":
                b = PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif path == "/api/clips":
                clips = find_clips(root)
                labels = read_labels(labels_path)
                self._json({"clips": clips, "labels": labels, "stats": stats(clips, labels)})
            elif path.startswith("/media/"):
                self._file(path[len("/media/"):])
            else:
                self.send_error(404)

        def _file(self, rel: str):
            p = (root / rel).resolve()
            if root.resolve() not in p.parents or not p.is_file():
                self.send_error(404)
                return
            size = p.stat().st_size
            ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            rng = self.headers.get("Range")
            start, end = 0, size - 1
            if rng and rng.startswith("bytes="):
                a, _, b = rng[6:].partition("-")
                if a:
                    start = int(a)
                    end = int(b) if b else size - 1
                else:  # suffix range
                    start = max(0, size - int(b))
                end = min(end, size - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                try:
                    while left > 0:
                        chunk = f.read(min(1 << 20, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                    pass

        def do_POST(self):  # noqa: N802
            if urlparse(self.path).path != "/api/label":
                self.send_error(404)
                return
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(n))
                assert d.get("label") in ("up", "down") and d.get("candidate_id")
            except (ValueError, AssertionError):
                self.send_error(400)
                return
            rec = {"candidate_id": str(d["candidate_id"]), "clip": d.get("clip"), "label": d["label"],
                   "note": str(d.get("note") or "")[:2000], "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            with lock:
                with open(labels_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if on_label is not None:
                threading.Thread(target=on_label, daemon=True).start()
            self._json(rec)

    return H


def default_dir(s: Settings) -> Path:
    runs = s.resolve(Path("eval/runs"))
    cands = [d for d in runs.iterdir() if d.is_dir() and any(d.rglob("*.mp4"))] if runs.exists() else []
    if not cands:
        raise SystemExit("no eval run with clips under eval/runs; pass --dir")
    return max(cands, key=lambda d: d.stat().st_mtime)


def serve(s: Settings, d: Path | None = None, port: int = 8765, open_browser: bool = True,
          near_misses: bool = False) -> int:
    on_label = None
    if near_misses:  # the near-miss review: a 👍 queues the clip for posting, approved
        from ..post_queue import sync_review

        d = s.resolve(s.queue.review_dir)
        d.mkdir(parents=True, exist_ok=True)
        sync_lock = threading.Lock()

        def on_label() -> None:
            with sync_lock:
                try:
                    for line in sync_review(review_dir=d):
                        print(f"  post queue: {line}")
                except Exception as e:  # noqa: BLE001 — never take the review UI down
                    print(f"  post queue sync failed: {e}  (run `python scripts/post_queue.py sync-review`)")
    root = (d or default_dir(s)).resolve()
    labels_path = root / "labels.jsonl"
    clips = find_clips(root)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(root, labels_path, threading.Lock(), on_label))
    url = f"http://127.0.0.1:{port}/"
    print(f"review: {len(clips)} clips in {root}\n  {url}  (labels → {labels_path})  Ctrl+C to stop")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        st = stats(find_clips(root), read_labels(labels_path))
        print(f"rated {st['rated']}/{st['clips']} · 👍 {st['up']} · 👎 {st['down']} · precision {st['precision']}")
    return 0
