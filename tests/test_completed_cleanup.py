#!/usr/bin/env python3
"""Tests for scripts/completed-cleanup.py.

    python3 tests/test_completed_cleanup.py

Docker, the arr APIs and qBittorrent are replaced with fakes; the downloads share
and the library are temp dirs.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "completed-cleanup.py")
MB = 1024 * 1024


def load(tmp, client, *flags):
    os.environ.update(DOWNLOADS_DIR=os.path.join(tmp, "dl"), CLEANUP_PLAN=os.path.join(tmp, "plan.tsv"),
                      CLEANUP_MIN_AGE_DAYS="0")
    sys.argv = ["completed-cleanup.py", "--client", client, *flags]
    spec = importlib.util.spec_from_file_location("completed_cleanup", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["completed_cleanup"] = mod
    spec.loader.exec_module(mod)
    return mod


def write(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)


class CompletedCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dl = os.path.join(self.tmp.name, "dl")
        self.lib = os.path.join(self.tmp.name, "lib")
        os.makedirs(os.path.join(self.dl, "usenet"))
        os.makedirs(os.path.join(self.dl, "torrents", "complete"))
        os.makedirs(self.lib)

    def tearDown(self):
        self.tmp.cleanup()

    def wire(self, m, history=(), torrents=()):
        """Fake one arr (sonarr) whose library is self.lib, plus qBittorrent."""
        m.ARRS = {"sonarr": ("http://fake", {"downloadFolderImported"})}
        m.api_key = lambda name: "k"
        m.mounts = lambda name: {"/downloads": self.dl, "/tv": self.lib, "/config": "/x"}
        m.docker = lambda *a, **k: '{"history": [], "queue": []}'
        self.deleted_hashes = []

        def get(base, key, path):
            if path.startswith("/history"):
                return {"records": list(history) if "page=1&" in path else []}
            return []
        m.get = get

        def qbit(path, data=None):
            if path.startswith("/torrents/info"):
                return list(torrents)
            if path == "/torrents/delete":
                self.deleted_hashes.append(data["hashes"])
                for t in torrents:
                    if t["hash"] == data["hashes"]:
                        p = os.path.join(self.dl, "torrents", "complete", t["name"])
                        os.remove(p) if os.path.isfile(p) else __import__("shutil").rmtree(p)
                return b"Ok."
        m.qbit = qbit

    def plan(self):
        with open(os.environ["CLEANUP_PLAN"]) as f:
            rows = [l.rstrip("\n").split("\t") for l in f][1:]
        return {r[3]: r[0] for r in rows}

    def test_is_media(self):
        m = load(self.tmp.name, "usenet")
        self.assertTrue(m.is_media("01 - Until It Sleeps.mp3", 4 * MB))     # the 2026-12-10 bug
        self.assertTrue(m.is_media("track.flac", 18 * MB))
        self.assertFalse(m.is_media("show.sample.mkv", 900 * MB))
        self.assertFalse(m.is_media("extra.mkv", 5 * MB))
        self.assertTrue(m.is_media("ep.mkv", 900 * MB))
        self.assertFalse(m.is_media("release.nfo", 4 * MB))

    def test_container_root(self):
        m = load(self.tmp.name, "torrents")
        self.assertEqual(m.container_root({"/downloads": self.dl}), "/downloads/torrents/complete")
        self.assertEqual(m.container_root({"/data": os.path.join(self.dl, "torrents")}), "/data/complete")
        self.assertIsNone(m.container_root({"/tv": self.lib}))

    def test_music_album_is_not_junk(self):
        album = os.path.join(self.dl, "usenet", "Metallica-Load-1996-NaDa")
        for i in range(3):
            write(os.path.join(album, f"0{i}-track.mp3"), 8 * MB + i)
        write(os.path.join(album, "album.nfo"), 2000)
        m = load(self.tmp.name, "usenet", "--apply", "--junk")
        self.wire(m)
        m.main()
        self.assertEqual(self.plan()["Metallica-Load-1996-NaDa"], "keep-unproven")
        self.assertTrue(os.path.isdir(album))

    def test_usenet_size_proof_deletes_copy(self):
        write(os.path.join(self.lib, "Show", "S01E01.mkv"), 300 * MB + 7)
        write(os.path.join(self.dl, "usenet", "Show.S01E01-GRP", "show.s01e01.mkv"), 300 * MB + 7)
        write(os.path.join(self.dl, "usenet", "Other.S01E02-GRP", "other.mkv"), 300 * MB + 9)
        m = load(self.tmp.name, "usenet", "--apply")
        self.wire(m)
        m.main()
        p = self.plan()
        self.assertEqual(p["Show.S01E01-GRP"], "imported")
        self.assertEqual(p["Other.S01E02-GRP"], "keep-unproven")
        self.assertFalse(os.path.exists(os.path.join(self.dl, "usenet", "Show.S01E01-GRP")))
        self.assertTrue(os.path.exists(os.path.join(self.dl, "usenet", "Other.S01E02-GRP")))

    def test_torrents(self):
        tc = os.path.join(self.dl, "torrents", "complete")
        write(os.path.join(tc, "Done.S01E01.mkv"), 200 * MB)           # finished, imported by hash
        write(os.path.join(tc, "Seeding.S01E02.mkv"), 200 * MB + 1)    # imported but still seeding
        write(os.path.join(tc, "Stuck.S01E03.mkv"), 200 * MB + 2)      # finished, never imported
        write(os.path.join(tc, "Orphan Album", "01.flac"), 25 * MB)    # no torrent, not imported
        torrents = [
            {"hash": "aa11", "name": "Done.S01E01.mkv", "state": "stoppedUP", "progress": 1,
             "content_path": "/downloads/torrents/complete/Done.S01E01.mkv", "save_path": "/downloads/torrents/complete"},
            {"hash": "bb22", "name": "Seeding.S01E02.mkv", "state": "stalledUP", "progress": 1,
             "content_path": "/downloads/torrents/complete/Seeding.S01E02.mkv", "save_path": "/downloads/torrents/complete"},
            {"hash": "cc33", "name": "Stuck.S01E03.mkv", "state": "stoppedUP", "progress": 1,
             "content_path": "/downloads/torrents/complete/Stuck.S01E03.mkv", "save_path": "/downloads/torrents/complete"},
        ]
        history = [{"eventType": "downloadFolderImported", "downloadId": "AA11", "data": {}},
                   {"eventType": "downloadFolderImported", "downloadId": "BB22", "data": {}}]
        m = load(self.tmp.name, "torrents", "--apply", "--junk")
        self.wire(m, history, torrents)
        m.main()
        p = self.plan()
        self.assertEqual(p["Done.S01E01.mkv"], "imported")
        self.assertEqual(p["Seeding.S01E02.mkv"], "keep-active")
        self.assertEqual(p["Stuck.S01E03.mkv"], "keep-unproven")
        self.assertEqual(p["Orphan Album"], "keep-unproven")
        self.assertEqual(self.deleted_hashes, ["aa11"])                 # removed through qBittorrent only
        self.assertFalse(os.path.exists(os.path.join(tc, "Done.S01E01.mkv")))
        for keep in ("Seeding.S01E02.mkv", "Stuck.S01E03.mkv", "Orphan Album"):
            self.assertTrue(os.path.exists(os.path.join(tc, keep)), keep)

    def test_refuses_without_client_and_when_share_empty(self):
        m = load(self.tmp.name, "")
        self.assertEqual(m.main(), 64)
        os.rmdir(os.path.join(self.dl, "usenet"))
        os.rmdir(os.path.join(self.dl, "torrents", "complete"))
        os.rmdir(os.path.join(self.dl, "torrents"))
        m = load(self.tmp.name, "usenet", "--apply")
        self.assertEqual(m.main(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
