#!/usr/bin/env python3
"""Tests for the stale-entry and repeated-failure handling in scripts/auto-import.py.

    python3 tests/test_auto_import.py

api_call and get_api_key are replaced with fakes; the downloads mount is a temp dir.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "auto-import.py")


def load(tmp):
    os.environ.update(AUTO_IMPORT_DOWNLOADS_HOST=os.path.join(tmp, "dl"),
                      AUTO_IMPORT_STATE=os.path.join(tmp, "state.json"),
                      SUPARR_DISCORD_WEBHOOK="")
    spec = importlib.util.spec_from_file_location("auto_import", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["auto_import"] = mod
    spec.loader.exec_module(mod)
    return mod


class Fake:
    """Sonarr with a queue of matched-by-ID items; preview is empty unless listed."""
    def __init__(self, items, previews=None):
        self.items, self.previews, self.calls = items, previews or {}, []

    def api_call(self, base, key, endpoint, method="GET", data=None):
        if endpoint.startswith("/queue?"):
            recs = [{"id": i, "downloadId": f"d{i}", "title": f"Show.S01E{i:02d}",
                     "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning",
                     "seriesId": 7, "outputPath": op,
                     "statusMessages": [{"messages": ["Found matching series via grab history, but release "
                                                      "was matched to series by ID. Automatic import is not possible."]}]}
                    for i, op in self.items.items()]
            return {"records": recs, "totalRecords": len(recs)}
        if endpoint.startswith("/manualimport?"):
            did = endpoint.split("downloadId=")[1].split("&")[0]
            return self.previews.get(did, [])
        if endpoint == "/queue/bulk":
            self.calls.append((method, endpoint, data))
            return {}
        if endpoint.startswith("/series/"):
            return {"title": "Show", "alternateTitles": []}
        return None


class AutoImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dl = os.path.join(self.tmp.name, "dl")
        os.makedirs(os.path.join(self.dl, "usenet", "present.job"))
        os.makedirs(os.path.join(self.dl, "torrents", "complete"))
        self.m = load(self.tmp.name)
        self.m.ARRS = {"sonarr": dict(self.m.ARRS["sonarr"])}
        self.m.get_api_key = lambda name: "k"
        self.alerts = []
        self.m.alert = lambda lines: self.alerts.extend(lines)

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, fake):
        self.m.api_call = fake.api_call
        self.m.main()

    def test_job_dir(self):
        jd = self.m.job_dir
        self.assertEqual(jd(f"{self.dl}/usenet/Job.4/file.mkv"), f"{self.dl}/usenet/Job.4")
        self.assertEqual(jd(f"{self.dl}/usenet/Job.4"), f"{self.dl}/usenet/Job.4")
        self.assertEqual(jd(f"{self.dl}/torrents/complete/T/x.mkv"), f"{self.dl}/torrents/complete/T")
        self.assertIsNone(jd(f"{self.dl}/usenet"))            # client root is never a job
        self.assertIsNone(jd(f"{self.dl}/torrents/complete"))
        self.assertIsNone(jd("/elsewhere/x"))

    def test_stale_entry_removed_queue_only(self):
        fake = Fake({1: "/downloads/usenet/gone.job.2/Show.S01E01.mkv"})
        self.run_with(fake)
        self.assertEqual(len(fake.calls), 1)
        _, _, data = fake.calls[0]
        self.assertEqual(data["ids"], [1])
        self.assertIs(data["removeFromClient"], False)
        self.assertIs(data["blocklist"], False)
        self.assertTrue(any("stale queue entry" in a for a in self.alerts))

    def test_existing_folder_is_not_stale(self):
        fake = Fake({1: "/downloads/usenet/present.job/Show.S01E01.mkv",
                     2: "/downloads/usenet"})                     # client root: never stale
        self.run_with(fake)
        self.assertEqual(fake.calls, [])
        st = json.load(open(os.environ["AUTO_IMPORT_STATE"]))
        self.assertEqual(st["d1"]["n"], 1)
        self.assertEqual(st["d1"]["why"], "preview_empty")

    def test_unhealthy_mount_removes_nothing(self):
        for root, dirs, files in os.walk(self.dl, topdown=False):
            for d in dirs:
                os.rmdir(os.path.join(root, d))
        fake = Fake({1: "/downloads/usenet/gone.job/Show.S01E01.mkv"})
        self.run_with(fake)
        self.assertEqual(fake.calls, [])
        self.assertTrue(any("missing or empty" in a for a in self.alerts))

    def test_repeated_failure_alerts_once_at_threshold(self):
        fake = Fake({1: "/downloads/usenet/present.job/Show.S01E01.mkv"})
        for n in range(1, 8):
            self.alerts.clear()
            self.run_with(fake)
            fired = [a for a in self.alerts if "failed to import" in a]
            self.assertEqual(len(fired), 1 if n == 6 else 0, f"sweep {n}: {self.alerts}")

    def test_state_forgets_items_that_left_the_queue(self):
        self.run_with(Fake({1: "/downloads/usenet/present.job/a.mkv"}))
        self.run_with(Fake({}))
        self.assertEqual(json.load(open(os.environ["AUTO_IMPORT_STATE"])), {})

    def test_wrong_episode_title_rule(self):
        w = self.m.wrong_episode_title
        nr = ["Panama", "Istanbul", "Prague", "New York - Hudson Valley", "Ecuador", "Harbin, China",
              "Vietnam Central Highlands", "Caribbean Island Hopping", "Rome", "Holiday Special: Connecticut"]
        def chk(rel, target, show="Anthony Bourdain: No Reservations"):
            return w(rel, [target], [t for t in nr if t != target], show)
        # real 2026-12-10 grabs: Pluto numbering != TVDB
        self.assertEqual(chk("Anthony.Bourdain.No.Reservations.2010.S06E04.Hudson.Valley.NY.1080p.PLUTO", "Prague"),
                         "New York - Hudson Valley")
        self.assertEqual(chk("Anthony.Bourdain.No.Reservations.2010.S06E10.Caribbean.Island.Hopping.1080p", "Vietnam Central Highlands"),
                         "Caribbean Island Hopping")
        # correct ones pass, including a partial title ("Harbin.China", "Hudson.Valley")
        self.assertIsNone(chk("Anthony.Bourdain.No.Reservations.2010.S06E08.Harbin.China.1080p", "Harbin, China"))
        self.assertIsNone(chk("Anthony.Bourdain.No.Reservations.2010.S06E05.Hudson.Valley.1080p", "New York - Hudson Valley"))
        # no episode title in the release, or no SxxEyy marker: nothing to judge
        self.assertIsNone(chk("Anthony.Bourdain.No.Reservations.S06E04.1080p.WEB.h264", "Prague"))
        self.assertIsNone(chk("Anthony Bourdain No Reservations Prague 1080p", "Istanbul"))
        # the show's own name inside another episode's title is not evidence
        self.assertIsNone(w("Survivor.S48E07.Survivor.Smack.Talk.720p.AMZN", ["Survivor of the Smack Talk"],
                            ["Survivor: Tocantins Preview", "My Time Is Up"], "Survivor"))
        self.assertIsNone(w("Married.at.First.Sight.Australia.S05E22.1080p.ALL4.WEB-DL", ["Episode 22"],
                            ["Episode 21", "Episode 23"], "Married at First Sight (AU)"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
