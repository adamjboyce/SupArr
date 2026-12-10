#!/usr/bin/env python3
"""Remove completed usenet downloads that have provably been imported.

SABnzbd completes into /mnt/downloads/usenet/<job>. Sonarr/Radarr import in copy
mode, so every imported job stays behind as a duplicate of a library file.
download-cleanup.sh was pointed at /mnt/downloads/usenet/complete, which never
existed, so nothing was ever cleaned (6.3 TB, 2,230 entries on 2026-12-10).

A job is deleted only with proof it was imported, AND only when it's older than
MIN_AGE_DAYS and not in SABnzbd's queue. Proof is any one of:
  1. an arr import event whose downloadId is this job's SABnzbd nzo_id
  2. every media file (video/audio/book, >= 20 MB) in the job has its own proof:
     an arr import event whose droppedPath is that file, or a library file of the
     identical byte size (a copy-mode import leaves exactly that)
  3. the job's name is the recorded release (sceneName / originalFilePath) of at
     least as many library files as the job holds media files. Survives Tdarr
     re-encodes, which change the size.
Everything else is kept and listed: unproven jobs for a human, junk-only jobs
(no media file at all: par2/nfo/sample leftovers) and SABnzbd's abandoned
_UNPACK_ folders under their own headings.

Default is a dry run that writes the full plan to PLAN_FILE. Delete with:
    python3 usenet-cleanup.py --apply              # imported jobs only
    python3 usenet-cleanup.py --apply --junk       # plus junk-only jobs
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
import urllib.request

APPLY = "--apply" in sys.argv
JUNK = "--junk" in sys.argv
USENET = os.environ.get("USENET_DIR", "/mnt/downloads/usenet")
MIN_AGE_DAYS = float(os.environ.get("USENET_CLEANUP_MIN_AGE_DAYS", "7"))
MIN_MEDIA_BYTES = 20 * 1024 * 1024
PLAN_FILE = os.environ.get("USENET_CLEANUP_PLAN", "/var/lib/suparr/usenet-cleanup-plan.tsv")
MAX_DELETE_TB = float(os.environ.get("USENET_CLEANUP_MAX_TB", "8"))  # refuse absurd runs
MEDIA_EXT = {"mkv", "mp4", "m4v", "avi", "mov", "wmv", "ts", "m2ts", "webm", "mpg", "mpeg", "flv",
             "flac", "mp3", "m4a", "m4b", "aac", "ogg", "opus", "wav", "alac", "ape", "wv", "epub", "pdf",
             "mobi", "azw3", "cbz", "cbr"}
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


def job_of(container_path: str, usenet_container: str) -> str | None:
    """'/downloads/usenet/<job>/x/y.mkv' -> '<job>'"""
    pre = usenet_container.rstrip("/") + "/"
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
                            if sz >= MIN_MEDIA_BYTES:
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
        ext = path.lower().rsplit(".", 1)[-1]
        return st.st_size, st.st_mtime, ([(path, st.st_size)] if ext in MEDIA_EXT and st.st_size >= MIN_MEDIA_BYTES else [])
    for dp, dn, fn in os.walk(path):
        for f in fn:
            try:
                st = os.stat(os.path.join(dp, f))
            except OSError:
                continue
            total += st.st_size
            newest = max(newest, st.st_mtime)
            if f.lower().rsplit(".", 1)[-1] in MEDIA_EXT and st.st_size >= MIN_MEDIA_BYTES \
                    and "sample" not in f.lower():
                media.append((os.path.join(dp, f), st.st_size))
        newest = max(newest, os.stat(dp).st_mtime)
    return total, newest, media


def main() -> int:
    if not os.path.isdir(USENET) or not any(os.scandir(USENET)):
        log(f"{USENET} missing or empty (NFS down?); nothing to do")
        return 1

    # --- SABnzbd: storage path -> nzo_id, and what's still queued
    sab = json.loads(docker("exec", "-i", "sabnzbd", "python3", "-", stdin=SAB_DUMP))
    sab_mounts = mounts("sabnzbd")
    usenet_c = next((dst for dst, src in sab_mounts.items() if src.rstrip("/") == USENET.rstrip("/")), "/downloads/usenet")
    nzo_by_job: dict[str, set[str]] = collections.defaultdict(set)
    for s in sab["history"]:
        j = job_of(s["storage"], usenet_c)
        if j:
            nzo_by_job[j].add(s["nzo_id"])
    queued_names = {s["filename"] for s in sab["queue"]}
    log(f"SABnzbd: {len(sab['history'])} history entries, {len(sab['queue'])} queued")

    # --- arr import history: downloadIds and dropped job folders; library roots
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
        arr_usenet = next((dst for dst, src in m.items() if src.rstrip("/") == USENET.rstrip("/")),
                          next((dst + "/usenet" for dst, src in m.items()
                                if src.rstrip("/") == os.path.dirname(USENET.rstrip("/"))), None))
        for dst, src in m.items():
            if dst != "/config" and not dst.startswith("/downloads") and not src.startswith(os.path.dirname(USENET)):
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
                    imported_ids.add(r["downloadId"])
                dp = (r.get("data") or {}).get("droppedPath") or ""
                if arr_usenet and job_of(dp, arr_usenet):
                    dropped_files.add(os.path.join(USENET, dp[len(arr_usenet.rstrip("/")) + 1:]))
        log(f"{name}: {n} import events")
        # release names the library files came from
        files = []
        try:
            if name == "sonarr":
                for sr in get(base, key, "/series"):
                    files += get(base, key, f"/episodefile?seriesId={sr['id']}")
            elif name in ("radarr", "whisparr"):
                files = [m["movieFile"] for m in get(base, key, "/movie") if m.get("movieFile")]
        except (urllib.error.URLError, OSError) as ex:
            log(f"{name}: file list unavailable ({ex})")
        for f in files:
            for v in (f.get("sceneName"), os.path.basename(os.path.dirname(f.get("originalFilePath") or "")),
                      os.path.splitext(os.path.basename(f.get("originalFilePath") or ""))[0]):
                if v:
                    scene_count[v] += 1
        if files:
            log(f"{name}: {len(files)} library file records")
    lib_roots.discard(os.path.dirname(USENET.rstrip("/")))
    # /mnt/media/downloads is the same share as /mnt/downloads: never count it as library
    lib_roots = {r for r in lib_roots if os.path.realpath(r) != os.path.realpath(os.path.dirname(USENET.rstrip("/")))}
    log(f"library roots: {sorted(lib_roots)}")
    t0 = time.time()
    lib_sizes = walk_sizes(sorted(lib_roots))
    log(f"library: {len(lib_sizes)} distinct media sizes indexed in {time.time() - t0:.0f}s")

    # --- classify every entry under usenet/
    now = time.time()
    plan = []
    for e in sorted(os.scandir(USENET), key=lambda x: x.name):
        total, newest, media = scan_job(e.path)
        age_d = (now - newest) / 86400 if newest else 9999
        if e.name in queued_names or any(e.name.startswith(q) for q in queued_names if q):
            cat, why = "keep-active", "in SABnzbd queue"
        elif age_d < MIN_AGE_DAYS:
            cat, why = "keep-new", f"{age_d:.1f} days old"
        elif nzo_by_job.get(e.name, set()) & imported_ids:
            cat, why = "imported", "arr imported this SAB job"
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
        log(f"{cat:14} {n:5} entries {b / 1e12:7.2f} TB")
    log(f"full plan: {PLAN_FILE}")

    targets = [p for p in plan if p[0] == "imported" or (JUNK and p[0] == "junk")]
    tb = sum(p[1] for p in targets) / 1e12
    if not APPLY:
        log(f"DRY RUN: would delete {len(targets)} entries, {tb:.2f} TB (add --apply{' --junk' if not JUNK else ''})")
        return 0
    if tb > MAX_DELETE_TB:
        log(f"REFUSING: {tb:.2f} TB exceeds USENET_CLEANUP_MAX_TB={MAX_DELETE_TB}")
        return 2
    freed, n = 0, 0
    for cat, total, age, name, why in targets:
        p = os.path.join(USENET, name)
        if os.path.realpath(os.path.dirname(p)) != os.path.realpath(USENET):
            continue  # never outside usenet/
        try:
            shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
            freed += total
            n += 1
        except OSError as ex:
            log(f"could not delete {name}: {ex}")
    log(f"deleted {n} entries, freed {freed / 1e12:.2f} TB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
