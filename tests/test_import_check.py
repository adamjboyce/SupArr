#!/usr/bin/env python3
"""Tests for scripts/import-check.py against a fake arr API and synthetic videos.

    python3 tests/test_import_check.py

No Docker, no network: API keys, mounts and URLs come from env overrides.
"""
from __future__ import annotations

import http.server
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "import-check.py")


# ------------------------------------------------------------ synthetic files
def mkv(path, declared_payload, actual_payload):
    ebml = b"\x1a\x45\xdf\xa3" + b"\x84" + b"\x42\x86\x81\x01"          # EBML header, 4-byte body
    seg = b"\x18\x53\x80\x67" + b"\x01" + declared_payload.to_bytes(7, "big")  # Segment, 8-byte size
    with open(path, "wb") as f:
        f.write(ebml + seg + b"\0" * actual_payload)


def mp4(path, declared_mdat, actual_mdat):
    ftyp = struct.pack(">I4s", 16, b"ftyp") + b"isom\0\0\0\0"
    mdat = struct.pack(">I4s", declared_mdat + 8, b"mdat")
    with open(path, "wb") as f:
        f.write(ftyp + mdat + b"\0" * actual_mdat)


# ------------------------------------------------------------ fake arr API
class FakeArr:
    def __init__(self, item):
        self.item = item            # "episode" or "movie"
        self.items = {}             # id -> file dict or None
        self.history = []           # records, newest first
        self.calls = []             # (method, path) for mutations

    def add(self, iid, cpath, *, imported=None, grab=True, hid=None):
        hid = hid or iid * 10
        did = f"dl{hid}"
        self.items[iid] = {"id": 1000 + iid, "path": cpath}
        key = "episodeId" if self.item == "episode" else "movieId"
        now = datetime.now(timezone.utc)
        self.history.insert(0, {"id": hid, "eventType": "downloadFolderImported", key: iid,
                                "downloadId": did, "sourceTitle": f"Release.{iid}",
                                "date": now.isoformat().replace("+00:00", "Z"),
                                "data": {"importedPath": imported or cpath}})
        if grab:
            self.history.append({"id": hid + 1, "eventType": "grabbed", key: iid, "downloadId": did,
                                 "sourceTitle": f"Release.{iid}",
                                 "date": (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")})


def make_handler(arrs):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _route(self):
            u = urlparse(self.path)
            parts = u.path.strip("/").split("/")   # <arr>/api/v3/...
            arr = arrs[parts[0]]
            return arr, parts[3:], parse_qs(u.query)

        def _send(self, obj):
            body = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            arr, p, q = self._route()
            if p[0] == "history":
                recs = arr.history
                if "eventType" in q:
                    recs = [r for r in recs if r["eventType"] == "downloadFolderImported"]
                if "downloadId" in q:
                    recs = [r for r in recs if r.get("downloadId") == q["downloadId"][0]]
                page = int(q.get("page", ["1"])[0])
                return self._send({"records": recs if page == 1 else []})
            iid = int(p[1])
            f = arr.items.get(iid)
            if p[0] == "episode":
                return self._send({"id": iid, "episodeFile": f})
            return self._send({"id": iid, "movieFile": f})

        def do_DELETE(self):
            arr, p, _ = self._route()
            arr.calls.append(("DELETE", "/".join(p)))
            self._send(None)

        def do_POST(self):
            arr, p, _ = self._route()
            arr.calls.append(("POST", "/".join(p)))
            self._send(None)
    return H


class ImportCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib = os.path.join(self.tmp.name, "lib")
        os.makedirs(self.lib)
        self.arrs = {"sonarr": FakeArr("episode"), "radarr": FakeArr("movie"), "whisparr": FakeArr("movie")}
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.arrs))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.env = dict(os.environ,
                        SONARR_URL=f"{base}/sonarr/api/v3", RADARR_URL=f"{base}/radarr/api/v3",
                        WHISPARR_URL=f"{base}/whisparr/api/v3",
                        SONARR_API_KEY="k", RADARR_API_KEY="k", WHISPARR_API_KEY="k",
                        SONARR_MOUNTS=f"/tv={self.lib};/downloads={self.tmp.name}/dl",
                        RADARR_MOUNTS=f"/movies={self.lib}", WHISPARR_MOUNTS=f"/adult={self.lib}",
                        IMPORT_CHECK_STATE=os.path.join(self.tmp.name, "state.json"),
                        IMPORT_CHECK_LOCK=os.path.join(self.tmp.name, "lock"),
                        IMPORT_CHECK_STABLE_WAIT="0", SUPARR_DISCORD_WEBHOOK="")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def run_check(self, *args, **env):
        e = dict(self.env, **env)
        r = subprocess.run([sys.executable, SCRIPT, *args], env=e, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stderr + r.stdout

    def f(self, name):
        return os.path.join(self.lib, name)

    def test_decisions(self):
        s = self.arrs["sonarr"]
        mkv(self.f("ok.mkv"), 1000, 1000)
        mkv(self.f("half.mkv"), 1000, 500)          # 50% -> fail
        mkv(self.f("ninety6.mkv"), 1000, 960)       # 96% -> alert only
        mkv(self.f("nograb.mkv"), 1000, 300)        # truncated, manual import -> alert only
        mp4(self.f("mp4inside.mkv"), 1000, 100)     # wrong extension -> not judged
        mkv(self.f("replaced.mkv"), 1000, 100)      # current file differs from import -> skip
        mkv(self.f("unknown.mkv"), (1 << 56) - 1, 50)  # unknown-size segment -> not judged
        s.add(1, "/tv/ok.mkv")
        s.add(2, "/tv/half.mkv")
        s.add(3, "/tv/ninety6.mkv")
        s.add(4, "/tv/nograb.mkv", grab=False)
        s.add(5, "/tv/mp4inside.mkv")
        s.add(6, "/tv/replaced.mkv", imported="/tv/old-name.mkv")
        s.add(7, "/tv/unknown.mkv")
        r = self.arrs["radarr"]
        mp4(self.f("movie.mp4"), 1000, 200)         # 20% mp4 -> fail
        r.add(1, "/movies/movie.mp4")

        out = self.run_check()
        self.assertEqual(s.calls, [("DELETE", "episodefile/1002"), ("POST", "history/failed/21")], out)
        self.assertEqual(r.calls, [("DELETE", "moviefile/1001"), ("POST", "history/failed/11")], out)
        self.assertRegex(out, r"Release\.3 is truncated \(96\.\d% complete\), kept")
        self.assertIn("Release.4 is truncated", out)
        self.assertIn("no grab record", out)
        self.assertEqual(self.arrs["whisparr"].calls, [])

        # second run: everything already handled, nothing new happens
        before = (len(s.calls), len(r.calls))
        out2 = self.run_check()
        self.assertEqual((len(s.calls), len(r.calls)), before, out2)

    def test_dry_run_changes_nothing(self):
        s = self.arrs["sonarr"]
        mkv(self.f("half.mkv"), 1000, 500)
        s.add(1, "/tv/half.mkv")
        out = self.run_check("--dry-run")
        self.assertEqual(s.calls, [])
        self.assertIn("WOULD fail Release.1", out)
        self.assertFalse(os.path.exists(self.env["IMPORT_CHECK_STATE"]))

    def test_cap_stops_after_max_actions(self):
        s = self.arrs["sonarr"]
        for i in range(1, 8):
            mkv(self.f(f"t{i}.mkv"), 1000, 100)
            s.add(i, f"/tv/t{i}.mkv")
        out = self.run_check(IMPORT_CHECK_MAX_ACTIONS="5")
        self.assertEqual(sum(1 for c in s.calls if c[0] == "DELETE"), 5, out)
        self.assertIn("stopped after 5 fails", out)
        # the 2 held back are retried next run (and fit under the cap)
        out2 = self.run_check(IMPORT_CHECK_MAX_ACTIONS="5")
        self.assertEqual(sum(1 for c in s.calls if c[0] == "DELETE"), 7, out2)

    def test_never_touches_downloads_paths(self):
        s = self.arrs["sonarr"]
        os.makedirs(os.path.join(self.tmp.name, "dl"))
        mkv(os.path.join(self.tmp.name, "dl", "x.mkv"), 1000, 100)
        s.add(1, "/downloads/x.mkv")
        out = self.run_check()
        self.assertEqual(s.calls, [], out)
        self.assertIn("not reachable on host", out)

    def test_old_events_outside_lookback_ignored(self):
        s = self.arrs["sonarr"]
        mkv(self.f("old.mkv"), 1000, 100)
        s.add(1, "/tv/old.mkv")
        s.history[0]["date"] = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat()
        out = self.run_check()
        self.assertEqual(s.calls, [], out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
