import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from clipbot.eval.review_server import find_clips, make_handler, read_labels, stats


def _setup(tmp_path):
    d = tmp_path / "clips" / "2026-01-01" / "x" / "vid"
    d.mkdir(parents=True)
    (d / "120000_a.mp4").write_bytes(b"0123456789")
    (d / "120000_a.json").write_text(json.dumps({"candidate_id": "c1", "video_id": "vid", "peak_utc": 1.0,
                                                 "judge": {"title": "A", "score": 7}}), encoding="utf-8")
    (d / "run.json").write_text("{}", encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_path, tmp_path / "labels.jsonl", threading.Lock()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_review_roundtrip(tmp_path):
    srv, base = _setup(tmp_path)
    try:
        r = json.load(urllib.request.urlopen(base + "/api/clips"))
        assert [c["id"] for c in r["clips"]] == ["c1"] and r["stats"]["rated"] == 0
        req = urllib.request.Request(base + "/api/label", data=json.dumps(
            {"candidate_id": "c1", "label": "up", "note": "good"}).encode(), headers={"Content-Type": "application/json"})
        assert json.load(urllib.request.urlopen(req))["label"] == "up"
        req = urllib.request.Request(base + "/media/" + r["clips"][0]["clip"], headers={"Range": "bytes=2-5"})
        resp = urllib.request.urlopen(req)
        assert resp.status == 206 and resp.read() == b"2345"
        try:
            urllib.request.urlopen(base + "/media/../../etc")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()
    labels = read_labels(tmp_path / "labels.jsonl")
    assert stats(find_clips(tmp_path), labels) == {"clips": 1, "rated": 1, "up": 1, "down": 0, "precision": 1.0}
