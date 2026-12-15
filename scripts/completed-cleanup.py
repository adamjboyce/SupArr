#!/usr/bin/env python3
"""Remove completed downloads that have provably been imported.

    completed-cleanup.py --client usenet    [--apply [--junk]]
    completed-cleanup.py --client torrents  [--apply [--junk]]

usenet:   SABnzbd completes into /mnt/downloads/usenet/<job>. The arrs import in
          copy mode, so every imported job stays behind as a duplicate.
torrents: qBittorrent completes into /mnt/downloads/torrents/complete/<name>.
          The arrs remove a torrent themselves once it is imported AND has
          finished seeding (removeCompletedDownloads); this catches what they
          leave behind: finished torrents they lost track of, and files on disk
          that no torrent owns any more.

An entry is deleted only with proof it was imported, and only when it's older
than MIN_AGE_DAYS and not still active in the client. Proof is any one of:
  1. an arr import event whose downloadId is this entry's SABnzbd nzo_id or
     qBittorrent info-hash
  2. every media file in it has its own proof: an arr import event whose
     droppedPath is that file, or a library file of the identical byte size
     (a copy-mode import leaves exactly that)
  3. its name is the recorded release (sceneName / originalFilePath) of at least
     as many library files as it holds media files (survives Tdarr re-encodes)
Media = video >= 20 MB (smaller video is samples/extras), or audio/book files
>= 100 KB. Everything else is kept and listed: unproven entries for a human,
junk (no media file at all: par2/nfo/sample leftovers), SABnzbd _UNPACK_
leftovers, and torrents still downloading or seeding.

A torrent that is still in qBittorrent is removed through its API (with its
files), so qBittorrent never points at missing data. Default is a dry run that
writes the full plan to the PLAN file.
"""
from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

APPLY = "--apply" in sys.argv
JUNK = "--junk" in sys.argv
CLIENT = sys.argv[sys.argv.index("--client") + 1] if "--client" in sys.argv[:-1] else ""
DOWNLOADS = os.environ.get("DOWNLOADS_DIR", "/mnt/downloads")
CLIENT_DIR = {"usenet": "usenet", "torrents": "torrents/complete"}
ROOT = os.path.join(DOWNLOADS, CLIENT_DIR.get(CLIENT, "usenet"))
MIN_AGE_DAYS = float(os.environ.get("CLEANUP_MIN_AGE_DAYS", "7"))
PLAN_FILE = os.environ.get("CLEANUP_PLAN", f"/var/lib/suparr/{CLIENT or 'usenet'}-cleanup-plan.tsv")
MAX_DELETE_TB = float(os.environ.get("CLEANUP_MAX_TB", "8"))  # refuse absurd runs
QBIT_API = os.environ.get("QBIT_API", "http://localhost:8080/api/v2")
VIDEO_EXT = {"mkv", "mp4", "m4v", "avi", "mov", "wmv", "ts", "m2ts", "webm", "mpg", "mpeg", "flv"}
OTHER_MEDIA_EXT = {"flac", "mp3", "m4a", "m4b", "aac", "ogg", "opus", "wav", "alac", "ape", "wv", "dsf",
                   "epub", "pdf", "mobi", "azw3", "cbz", "cbr"}
MIN_VIDEO_BYTES = 20 * 1024 * 1024     # smaller video = sample/extra
MIN_OTHER_BYTES = 100 * 1024           # a 2:30 128 kbps track is ~2.4 MB; never count it as junk
# 2026-12-10: a single 20 MB floor for every type made whole music albums look empty
# ("junk"); three albums were deleted, one of which was not in the library.


def is_media(name: str, size: int) -> bool:
    ext = name.lower().rsplit(".", 1)[-1]
    if "sample" in name.lower():
        return False
    if ext in VIDEO_EXT:
        return size >= MIN_VIDEO_BYTES
    return ext in OTHER_MEDIA_EXT and size >= MIN_OTHER_BYTES
ARRS = {  # name: (base, import event types)
    "sonarr": ("http://localhost:8989/api/v3", {"downloadFolderImported"}),
    "radarr": ("http://localhost:7878/api/v3", {"downloadFolderImported"}),
    "whisparr": ("http://localhost:6969/api/v3", {"downloadFolderImported"}),
    "lidarr": ("http://localhost:8686/api/v1", {"downloadImported", "trackFileImported"}),
}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def docker(*args: str, stdin: str | None = None) -> str:
    r = subprocess.run(["docker", *args], input=stdin, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"docker {args[:2]} failed: {r.stderr.strip()[:200]}")
    return r.stdout


def api_key(name: str) -> str | None:
    try:
        s = docker("exec", name, "cat", "/config/config.xml")
    except RuntimeError:
        return None
    m = re.search(r"<ApiKey>([^<]+)</ApiKey>", s)
    return m.group(1).strip() if m else None


def mounts(name: str) -> dict[str, str]:
    out = docker("inspect", name, "--format", "{{range .Mounts}}{{.Destination}}={{.Source}};{{end}}")
    return dict(x.split("=", 1) for x in out.strip().split(";") if "=" in x)


def get(base: str, key: str, path: str):
    req = urllib.request.Request(base + path, headers={"X-Api-Key": key})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read())


# SAB's API is only reachable inside its network namespace; the key never leaves the container.
SAB_DUMP = r'''
import json, re, urllib.request
ini = open("/config/sabnzbd.ini").read()
key = re.search(r"^api_key *= *(\S+)", ini, re.M).group(1)
port = re.search(r"^port *= *(\d+)", ini, re.M).group(1)
def call(mode):
    u = f"http://localhost:{port}/api?mode={mode}&limit=0&output=json&apikey={key}"
    return json.load(urllib.request.urlopen(u, timeout=120))
h = call("history")["history"]["slots"]
q = call("queue")["queue"]["slots"]
print(json.dumps({"history": [{"nzo_id": s["nzo_id"], "storage": s.get("storage") or "", "name": s.get("name", "")} for s in h],
                  "queue": [{"nzo_id": s["nzo_id"], "filename": s.get("filename", "")} for s in q]}))
'''

# Forget SAB history records whose job folder this run deleted. Records only (del_files=0):
# the folder is already gone. Without this, SAB keeps a "Completed" record pointing at a
# missing folder; the arrs re-read SAB history, and any record they never imported (a
# duplicate .N grab) shows up in Activity as importBlocked forever: it can't import (no file)
# and removing it from the queue only ignores that one id, so the next duplicate takes its
# place. 439 such records had piled up by 2026-12-15 (MAFS AU S05E11/E12 zombie).
SAB_FORGET = r'''
import json, re, sys, urllib.request
ini = open("/config/sabnzbd.ini").read()
key = re.search(r"^api_key *= *(\S+)", ini, re.M).group(1)
port = re.search(r"^port *= *(\d+)", ini, re.M).group(1)
ids = json.load(sys.stdin)
done = 0
for i in range(0, len(ids), 50):
    u = (f"http://localhost:{port}/api?mode=history&name=delete&del_files=0&output=json"
         f"&value={','.join(ids[i:i + 50])}&apikey={key}")
    if json.load(urllib.request.urlopen(u, timeout=120)).get("status"):
        done += len(ids[i:i + 50])
print(done)
'''
sab_nzos: dict[str, list[str]] = collections.defaultdict(list)  # job folder -> SAB nzo_ids (original case)


def job_of(container_path: str, root_container: str) -> str | None:
    """'/downloads/usenet/<job>/x/y.mkv' -> '<job>'"""
    pre = root_container.rstrip("/") + "/"
    if not container_path.startswith(pre):
        return None
    return container_path[len(pre):].split("/", 1)[0]


def walk_sizes(roots: list[str]) -> set[int]:
    sizes: set[int] = set()
    stack = list(roots)
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            sz = e.stat(follow_symlinks=False).st_size
                            if is_media(e.name, sz):
                                sizes.add(sz)
                    except OSError:
                        pass
        except OSError:
            pass
    return sizes


def scan_job(path: str):
    """(total_bytes, newest_mtime, [(media path, size)])"""
    total, newest, media = 0, 0.0, []
    if os.path.isfile(path):
        st = os.stat(path)
        return st.st_size, st.st_mtime, ([(path, st.st_size)] if is_media(os.path.basename(path), st.st_size) else [])
    for dp, dn, fn in os.walk(path):
        for f in fn:
            try:
                st = os.stat(os.path.join(dp, f))
            except OSError:
                continue
            total += st.st_size
            newest = max(newest, st.st_mtime)
            if is_media(f, st.st_size):
                media.append((os.path.join(dp, f), st.st_size))
        newest = max(newest, os.stat(dp).st_mtime)
    return total, newest, media


def container_root(m: dict[str, str]) -> str | None:
    """Where ROOT appears inside a container, from its mounts."""
    for dst, src in sorted(m.items(), key=lambda kv: -len(kv[1])):
        src = src.rstrip("/")
        if ROOT == src or ROOT.startswith(src + "/"):
            return dst.rstrip("/") + ROOT[len(src):]
    return None


def qbit(path: str, data: dict | None = None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    with urllib.request.urlopen(urllib.request.Request(QBIT_API + path, data=body), timeout=120) as r:
        t = r.read()
        return json.loads(t) if t[:1] in (b"[", b"{") else t


def client_state():
    """-> (ids_by_entry {entry: set(download ids)}, active {entry: reason}, owned {entry: torrent hash})"""
    ids_by_entry: dict[str, set[str]] = collections.defaultdict(set)
    active: dict[str, str] = {}
    owned: dict[str, str] = {}
    if CLIENT == "usenet":
        sab = json.loads(docker("exec", "-i", "sabnzbd", "python3", "-", stdin=SAB_DUMP))
        root_c = container_root(mounts("sabnzbd")) or "/downloads/usenet"
        for s in sab["history"]:
            j = job_of(s["storage"], root_c)
            if j:
                ids_by_entry[j].add(s["nzo_id"].upper())
                sab_nzos[j].append(s["nzo_id"])
        for s in sab["queue"]:
            active[s["filename"]] = "in SABnzbd queue"
        log(f"SABnzbd: {len(sab['history'])} history entries, {len(sab['queue'])} queued")
    else:
        torrents = qbit("/torrents/info?filter=all")
        root_c = container_root(mounts("qbittorrent")) or "/downloads/torrents/complete"
        done = {"stoppedUP", "pausedUP"}
        for t in torrents:
            j = job_of(t.get("content_path") or "", root_c) or (t["name"] if t.get("save_path", "").rstrip("/") == root_c else None)
            if not j:
                continue
            ids_by_entry[j].add(t["hash"].upper())
            owned[j] = t["hash"]
            if t["state"] not in done:
                active[j] = f"torrent {t['state']} ({t['progress'] * 100:.0f}%)"
        log(f"qBittorrent: {len(torrents)} torrents, {len(active)} still downloading/seeding")
    return ids_by_entry, active, owned


def main() -> int:
    if CLIENT not in CLIENT_DIR:
        print(__doc__)
        return 64
    if not os.path.isdir(ROOT) or not os.path.isdir(DOWNLOADS) or not any(os.scandir(DOWNLOADS)):
        log(f"{ROOT} missing or downloads share empty (NFS down?); nothing to do")
        return 1
    ids_by_entry, active, owned = client_state()

    # --- arr import history: downloadIds, imported source files; library roots + release names
    imported_ids: set[str] = set()
    dropped_files: set[str] = set()          # host paths of imported source files
    scene_count: collections.Counter = collections.Counter()  # release name -> library files
    lib_roots: set[str] = set()
    for name, (base, types) in ARRS.items():
        key = api_key(name)
        if not key:
            log(f"{name}: not available, skipped")
            continue
        m = mounts(name)
        arr_root = container_root(m)
        for dst, src in m.items():
            if dst != "/config" and not dst.startswith("/downloads") and not src.startswith(DOWNLOADS):
                lib_roots.add(src)
        n = 0
        for page in range(1, 500):
            res = get(base, key, f"/history?page={page}&pageSize=1000&sortKey=date&sortDirection=descending")
            recs = res.get("records", [])
            if not recs:
                break
            for r in recs:
                if r.get("eventType") not in types:
                    continue
                n += 1
                if r.get("downloadId"):
                    imported_ids.add(r["downloadId"].upper())
                dp = (r.get("data") or {}).get("droppedPath") or ""
                if arr_root and job_of(dp, arr_root):
                    dropped_files.add(os.path.join(ROOT, dp[len(arr_root.rstrip("/")) + 1:]))
        log(f"{name}: {n} import events")
        files = []
        try:
            if name == "sonarr":
                for sr in get(base, key, "/series"):
                    files += get(base, key, f"/episodefile?seriesId={sr['id']}")
            elif name in ("radarr", "whisparr"):
                files = [mv["movieFile"] for mv in get(base, key, "/movie") if mv.get("movieFile")]
        except (urllib.error.URLError, OSError) as ex:
            log(f"{name}: file list unavailable ({ex})")
        for f in files:
            for v in (f.get("sceneName"), os.path.basename(os.path.dirname(f.get("originalFilePath") or "")),
                      os.path.splitext(os.path.basename(f.get("originalFilePath") or ""))[0]):
                if v:
                    scene_count[v] += 1
        if files:
            log(f"{name}: {len(files)} library file records")
    # /mnt/media/downloads is the same share as /mnt/downloads: never count it as library
    lib_roots = {r for r in lib_roots if os.path.realpath(r) != os.path.realpath(DOWNLOADS)
                 and not os.path.realpath(r).startswith(os.path.realpath(DOWNLOADS) + "/")
                 and os.path.basename(r.rstrip("/")) != "downloads"}
    log(f"library roots: {sorted(lib_roots)}")
    t0 = time.time()
    lib_sizes = walk_sizes(sorted(lib_roots))
    log(f"library: {len(lib_sizes)} distinct media sizes indexed in {time.time() - t0:.0f}s")

    # --- classify every entry under ROOT
    now = time.time()
    plan = []
    for e in sorted(os.scandir(ROOT), key=lambda x: x.name):
        total, newest, media = scan_job(e.path)
        age_d = (now - newest) / 86400 if newest else 9999
        act = active.get(e.name) or next((v for k, v in active.items() if k and e.name.startswith(k)), None)
        if act:
            cat, why = "keep-active", act
        elif age_d < MIN_AGE_DAYS:
            cat, why = "keep-new", f"{age_d:.1f} days old"
        elif ids_by_entry.get(e.name, set()) & imported_ids:
            cat, why = "imported", f"arr imported this {'torrent' if CLIENT == 'torrents' else 'SAB job'}"
        elif media and all(p in dropped_files or sz in lib_sizes for p, sz in media):
            n_drop = sum(1 for p, _ in media if p in dropped_files)
            cat, why = "imported", (f"{len(media)} media file(s): {n_drop} in arr import history, "
                                    f"{len(media) - n_drop} identical-size library copy")
        elif media and scene_count.get(os.path.splitext(e.name)[0] if os.path.isfile(e.path) else e.name, 0) >= len(media):
            cat, why = "imported", "library files record this release as their source (re-encoded since)"
        elif e.name.startswith("_UNPACK_"):
            cat, why = "abandoned-unpack", f"SABnzbd unpack never finished; {len(media)} media file(s)"
        elif not media:
            cat, why = "junk", "no media files (par2/nfo/sample leftovers)"
        else:
            hit = sum(1 for p, sz in media if p in dropped_files or sz in lib_sizes)
            cat, why = "keep-unproven", f"{hit}/{len(media)} media files proven"
        if e.name in owned and cat in ("imported", "junk"):
            why += f"; torrent {owned[e.name][:8]} removed via qBittorrent"
        plan.append((cat, total, age_d, e.name, why))

    os.makedirs(os.path.dirname(PLAN_FILE), exist_ok=True)
    with open(PLAN_FILE, "w") as f:
        f.write("category\tGB\tage_days\tentry\treason\n")
        for cat, total, age, name, why in plan:
            f.write(f"{cat}\t{total / 1e9:.2f}\t{age:.0f}\t{name}\t{why}\n")

    agg = collections.OrderedDict((c, [0, 0]) for c in ("imported", "junk", "abandoned-unpack", "keep-unproven", "keep-new", "keep-active"))
    for cat, total, *_ in plan:
        agg[cat][0] += 1
        agg[cat][1] += total
    for cat, (n, b) in agg.items():
        log(f"{cat:16} {n:5} entries {b / 1e12:7.2f} TB")
    log(f"full plan: {PLAN_FILE}")

    targets = [p for p in plan if p[0] == "imported" or (JUNK and p[0] == "junk")]
    tb = sum(p[1] for p in targets) / 1e12
    if not APPLY:
        log(f"DRY RUN: would delete {len(targets)} entries, {tb:.2f} TB (add --apply{' --junk' if not JUNK else ''})")
        return 0
    if tb > MAX_DELETE_TB:
        log(f"REFUSING: {tb:.2f} TB exceeds CLEANUP_MAX_TB={MAX_DELETE_TB}")
        return 2
    freed, n = 0, 0
    forget: list[str] = []
    for cat, total, age, name, why in targets:
        p = os.path.join(ROOT, name)
        if os.path.realpath(os.path.dirname(p)) != os.path.realpath(ROOT):
            continue  # never outside ROOT
        try:
            if name in owned:
                qbit("/torrents/delete", {"hashes": owned[name], "deleteFiles": "true"})
                for _ in range(30):            # qBittorrent deletes asynchronously
                    if not os.path.exists(p):
                        break
                    time.sleep(1)
                if os.path.exists(p):
                    log(f"qBittorrent did not remove {name}; left in place")
                    continue
            else:
                shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
            freed += total
            n += 1
            forget += sab_nzos.get(name, [])
            log(f"deleted [{cat}] {name}")
        except (OSError, urllib.error.URLError) as ex:
            log(f"could not delete {name}: {ex}")
    log(f"deleted {n} entries, freed {freed / 1e12:.2f} TB")
    if forget:
        try:
            k = docker("exec", "-i", "sabnzbd", "python3", "-", stdin=SAB_FORGET.replace(
                "json.load(sys.stdin)", json.dumps(forget))).strip()
            log(f"SABnzbd: forgot {k}/{len(forget)} history records of deleted jobs")
        except RuntimeError as ex:
            log(f"WARN: could not clear SABnzbd history for deleted jobs: {ex}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
