#!/usr/bin/env python3
"""Tests for scripts/grab-loop-cap.py against a fake arr API.

    python3 tests/test_grab_loop_cap.py

No Docker, no network: API keys and URLs come from env overrides.
"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "grab-loop-cap.py")


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


class FakeArr:
    def __init__(self, item):
        self.item = item
        self.records = {}    # id -> {"id", "title", "hasFile", "monitored", ...}
        self.history = []    # newest first
        self.calls = []

    def add(self, iid, *, fails=0, days_ago=1.0, has_file=False, monitored=True):
        self.records[iid] = {"id": iid, "title": f"Item {iid}", "hasFile": has_file, "monitored": monitored,
                             "seasonNumber": 1, "episodeNumber": iid, "series": {"title": "Show"}, "year": 2020}
        key = "episodeId" if self.item == "episode" else "movieId"
        now = datetime.now(timezone.utc)
        for n in range(fails):
            self.history.append({"id": len(self.history) + 1, "eventType": "downloadFailed", key: iid,
                                 "date": iso(now - timedelta(days=days_ago, minutes=n))})
        self.history.sort(key=lambda r: r["date"], reverse=True)


def make_handler(arrs):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _route(self):
            u = urlparse(self.path)
            parts = u.path.strip("/").split("/")
            return arrs[parts[0]], parts[3:], parse_qs(u.query)

        def _send(self, obj):
            body = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            arr, p, q = self._route()
            if p[0] == "history":
                page = int(q.get("page", ["1"])[0])
                return self._send({"records": arr.history if page == 1 else []})
            return self._send(arr.records.get(int(p[1])))

        def do_PUT(self):
            arr, p, _ = self._route()
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            arr.calls.append(("PUT", "/".join(p), body))
            ids = body.get("episodeIds") or body.get("movieIds")
            for i in ids:
                arr.records[i]["monitored"] = body["monitored"]
            self._send(None)
    return H


class GrabLoopCapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.arrs = {"sonarr": FakeArr("episode"), "radarr": FakeArr("movie"), "whisparr": FakeArr("movie")}
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.arrs))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.state = os.path.join(self.tmp.name, "state.json")
        self.env = dict(os.environ, SONARR_URL=f"{base}/sonarr/api/v3", RADARR_URL=f"{base}/radarr/api/v3",
                        WHISPARR_URL=f"{base}/whisparr/api/v3",
                        SONARR_API_KEY="k", RADARR_API_KEY="k", WHISPARR_API_KEY="k",
                        GRAB_LOOP_STATE=self.state, GRAB_LOOP_LOCK=os.path.join(self.tmp.name, "lock"),
                        SUPARR_DISCORD_WEBHOOK="")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def read_state(self):
        with open(self.state) as f:
            return json.load(f)

    def write_state(self, st):
        with open(self.state, "w") as f:
            json.dump(st, f)

    def run_cap(self, *args, **env):
        r = subprocess.run([sys.executable, SCRIPT, *args], env=dict(self.env, **env),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stderr + r.stdout

    def test_caps_only_missing_monitored_items_over_the_line(self):
        s = self.arrs["sonarr"]
        s.add(1, fails=6)                        # loop: capped
        s.add(2, fails=4)                        # under the cap
        s.add(3, fails=9, has_file=True)         # has a file: upgrades left alone
        s.add(4, fails=9, monitored=False)       # someone else unmonitored it
        s.add(5, fails=7, days_ago=40)           # outside the window
        out = self.run_cap()
        self.assertEqual(s.calls, [("PUT", "episode/monitor", {"episodeIds": [1], "monitored": False})], out)
        self.assertIn('Unmonitored Show S01E01 "Item 1": 6 failed grabs in 30 days', out)
        self.assertIn("1", self.read_state()["sonarr"]["capped"])
        out = self.run_cap()                     # second run: nothing new
        self.assertEqual(len(s.calls), 1, out)

    def test_movies_use_the_movie_editor(self):
        r = self.arrs["radarr"]
        r.add(7, fails=5)
        out = self.run_cap()
        self.assertEqual(r.calls, [("PUT", "movie/editor", {"movieIds": [7], "monitored": False})], out)

    def test_dry_run_changes_nothing(self):
        s = self.arrs["sonarr"]
        s.add(1, fails=6)
        out = self.run_cap("--dry-run")
        self.assertEqual(s.calls, [], out)
        self.assertIn("WOULD unmonitor", out)
        self.assertFalse(os.path.exists(self.state))

    def test_retry_after_window_and_fresh_count(self):
        s = self.arrs["sonarr"]
        s.add(1, fails=6, days_ago=3)
        self.run_cap()
        st = self.read_state()
        st["sonarr"]["capped"]["1"] = iso(datetime.now(timezone.utc) - timedelta(days=31))
        self.write_state(st)
        out = self.run_cap()
        self.assertEqual(s.calls[-1], ("PUT", "episode/monitor", {"episodeIds": [1], "monitored": True}), out)
        self.assertIn("re-monitored", out)
        # its old failures (3 days ago) predate the release: not counted again
        self.assertTrue(s.records[1]["monitored"], out)
        self.assertNotIn("1", self.read_state()["sonarr"]["capped"])

    def test_max_actions_stops_and_alerts(self):
        s = self.arrs["sonarr"]
        for i in range(1, 5):
            s.add(i, fails=6)
        out = self.run_cap(GRAB_LOOP_MAX_ACTIONS="2")
        self.assertEqual(len(s.calls), 2, out)
        self.assertIn("stopped after 2 unmonitors", out)


if __name__ == "__main__":
    unittest.main()
