#!/usr/bin/env python3
"""Import-time completeness check for Sonarr, Radarr and Whisparr.

Some releases are broken at the source: the uploader posted a truncated video,
the par2 set matches the truncated file, so SABnzbd verifies it as complete and
the arr imports it. Torrents of the same upload pass piece-hash checks the same
way. Nothing downstream notices until playback dies or Stash's Generate retries
it forever (found 2026-12-09: 18 library files, 3 re-downloads broken again).

This script reads each arr's import history, checks every newly imported video
for structural truncation, and fails the broken ones so the arr blocklists the
release and grabs another:

  completeness < FAIL_BELOW_PCT  -> delete the file record (file only, never the
                                    series/movie) + mark the grab failed
                                    (blocklist + automatic re-search)
  FAIL_BELOW_PCT..<100%          -> Discord alert only (Walsh decides; a 96%
                                    file was kept on purpose on 2026-12-09)
  no grab found (manual import)  -> Discord alert only

What counts as truncated (definitive, header-only reads):
  MKV/WEBM: the EBML Segment's declared size runs past end of file
  MP4/M4V/MOV: the mdat box runs past end of file
Anything else (wrong extension for the content, unknown-size segments, AVI,
MPEG-TS, FLV) is not judged. Those are false positives, not failures.

Guards (auto-import.py deleted library files on 2026-11-30; this one deletes too):
  - Only files named by an import event in the last LOOKBACK_HOURS. Never a
    library sweep.
  - The file must still be the item's current file, at the imported path, and
    under one of the arr's library mounts (never /downloads).
  - The size must be stable across two reads (no file still being written).
  - At most MAX_ACTIONS fails per run; past that it stops and alerts.
  - --dry-run logs every decision and changes nothing.

Run via cron every 15 minutes:
    python3 import-check.py
    python3 import-check.py --dry-run [--since-hours N]
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("import-check")

DRY_RUN = "--dry-run" in sys.argv
FAIL_BELOW_PCT = float(os.environ.get("IMPORT_CHECK_FAIL_BELOW_PCT", "90"))
MAX_ACTIONS = int(os.environ.get("IMPORT_CHECK_MAX_ACTIONS", "5"))
LOOKBACK_HOURS = float(os.environ.get("IMPORT_CHECK_LOOKBACK_HOURS", "48"))
if "--since-hours" in sys.argv:
    LOOKBACK_HOURS = float(sys.argv[sys.argv.index("--since-hours") + 1])
STATE_FILE = os.environ.get("IMPORT_CHECK_STATE", "/var/lib/suparr/import-check.json")
LOCK_FILE = os.environ.get("IMPORT_CHECK_LOCK", "/run/lock/suparr-import-check.lock")
COMPOSE_DIR = os.environ.get("COMPOSE_DIR", "/opt/suparr/machine2-arr")
STABLE_WAIT_S = float(os.environ.get("IMPORT_CHECK_STABLE_WAIT", "5"))

ARRS = {
    "sonarr": {"base": os.environ.get("SONARR_URL", "http://localhost:8989/api/v3"),
               "item": "episode"},
    "radarr": {"base": os.environ.get("RADARR_URL", "http://localhost:7878/api/v3"),
               "item": "movie"},
    "whisparr": {"base": os.environ.get("WHISPARR_URL", "http://localhost:6969/api/v3"),
                 "item": "movie"},
}
VIDEO_EXT = {"mkv", "webm", "mp4", "m4v", "mov"}


# ---------------------------------------------------------------- truncation scan
def _vint(fh, keep_marker=False):
    b = fh.read(1)
    if not b:
        return None, 0
    first = b[0]
    length, mask = 1, 0x80
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8:
        return None, 0
    val = first if keep_marker else first & (mask - 1)
    rest = fh.read(length - 1)
    if len(rest) < length - 1:
        return None, 0
    for x in rest:
        val = (val << 8) | x
    if not keep_marker and val == (1 << (7 * length)) - 1:
        return -1, length  # unknown size
    return val, length


def _check_mkv(fh, size):
    eid, _ = _vint(fh, True)
    if eid != 0x1A45DFA3:
        return "not-ebml", None
    esz, _ = _vint(fh)
    if esz is None or esz < 0:
        return "bad-header", None
    fh.seek(esz, 1)
    sid, _ = _vint(fh, True)
    if sid != 0x18538067:
        return "no-segment", None
    ssz, _ = _vint(fh)
    if ssz is None:
        return "bad-header", None
    if ssz == -1:
        return "unknown-size", None
    need = fh.tell() + ssz
    if need > size:
        return "TRUNCATED", need
    return "ok", None


def _check_mp4(fh, size):
    off = 0
    while off < size:
        fh.seek(off)
        h = fh.read(16)
        if len(h) < 8:
            return "trailing-bytes", None
        sz, typ = struct.unpack(">I4s", h[:8])
        if off == 0 and typ not in (b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide",
                                    b"pnot", b"uuid"):
            return "not-mp4", None
        if sz == 1:
            if len(h) < 16:
                return "bad-box", None
            sz = struct.unpack(">Q", h[8:16])[0]
        elif sz == 0:
            return "ok", None  # box runs to EOF by definition
        if sz < 8:
            return "bad-box", None
        if off + sz > size:
            return ("TRUNCATED", off + sz) if typ == b"mdat" else ("trunc-" + typ.decode("latin1", "replace"), None)
        off += sz
    return "ok", None


def scan(path: str) -> tuple[str, float | None]:
    """Return (status, percent_complete). Only status == 'TRUNCATED' is actionable."""
    ext = path.lower().rsplit(".", 1)[-1]
    if ext not in VIDEO_EXT:
        return "not-video", None
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if ext in ("mkv", "webm"):
            st, need = _check_mkv(fh, size)
        else:
            st, need = _check_mp4(fh, size)
    if st == "TRUNCATED":
        return st, 100.0 * size / need
    return st, None


# ---------------------------------------------------------------- arr plumbing
def container_mounts(name: str) -> list[tuple[str, str]]:
    """[(container_path, host_path)] for the container, longest first."""
    override = os.environ.get(f"{name.upper()}_MOUNTS")  # tests: "dst=src;dst=src"
    if override is not None:
        pairs = [tuple(x.split("=", 1)) for x in override.split(";") if x]
    else:
        out = subprocess.run(["docker", "inspect", name, "--format",
                              "{{range .Mounts}}{{.Destination}}={{.Source}};{{end}}"],
                             capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            return []
        pairs = [tuple(x.split("=", 1)) for x in out.stdout.strip().split(";") if "=" in x]
    return sorted(pairs, key=lambda p: -len(p[0]))


def to_host(cpath: str, mounts) -> str | None:
    """Map a library path to the host. Refuses /config and /downloads."""
    for dst, src in mounts:
        if dst in ("/config",) or dst.startswith("/downloads"):
            continue
        if cpath == dst or cpath.startswith(dst.rstrip("/") + "/"):
            return src.rstrip("/") + cpath[len(dst.rstrip("/")):]
    return None


def api_key(name: str) -> str | None:
    env = os.environ.get(f"{name.upper()}_API_KEY")
    if env:
        return env
    out = subprocess.run(["docker", "exec", name, "cat", "/config/config.xml"],
                         capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        return None
    s = out.stdout
    a, b = s.find("<ApiKey>"), s.find("</ApiKey>")
    return s[a + 8:b].strip() if a >= 0 and b > a else None


class Arr:
    def __init__(self, name: str, base: str, key: str):
        self.name, self.base, self.key = name, base, key

    def call(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, method=method, data=data,
                                     headers={"X-Api-Key": self.key,
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
        return json.loads(raw) if raw.strip() else None

    def imports_since(self, cutoff: datetime) -> list[dict]:
        out, page = [], 1
        while True:
            res = self.call("GET", f"/history?page={page}&pageSize=200&sortKey=date"
                                   f"&sortDirection=descending&eventType=3")
            recs = res.get("records", []) if isinstance(res, dict) else []
            if not recs:
                break
            for r in recs:
                if parse_date(r["date"]) < cutoff:
                    return out
                if r.get("eventType") == "downloadFolderImported":
                    out.append(r)
            page += 1
            if page > 50:
                break
        return out

    def current_file(self, rec: dict, item: str) -> dict | None:
        if item == "episode":
            ep = self.call("GET", f"/episode/{rec['episodeId']}?includeEpisodeFile=true")
            f = ep.get("episodeFile") if ep else None
            return {"id": f["id"], "path": f["path"], "kind": "episodefile"} if f else None
        mv = self.call("GET", f"/movie/{rec['movieId']}")
        f = mv.get("movieFile") if mv else None
        return {"id": f["id"], "path": f["path"], "kind": "moviefile"} if f else None

    def grab_for(self, rec: dict, item: str) -> dict | None:
        did = rec.get("downloadId")
        if not did:
            return None
        key = "episodeId" if item == "episode" else "movieId"
        res = self.call("GET", f"/history?page=1&pageSize=100&sortKey=date&sortDirection=descending"
                               f"&downloadId={urllib.parse.quote(did)}")
        recs = res.get("records", []) if isinstance(res, dict) else []
        for r in recs:
            if r.get("eventType") == "grabbed" and r.get("downloadId") == did and r.get(key) == rec.get(key):
                return r
        return None


def parse_date(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------------------------------------------------------- state + alerts
def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    for k in state:
        state[k] = state[k][-5000:]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def webhook_url() -> str | None:
    env = os.environ.get("SUPARR_DISCORD_WEBHOOK")
    if env is not None:
        return env or None
    for k in ("DISCORD_ALERTS_WEBHOOK_URL", "DISCORD_WEBHOOK_URL"):
        try:
            with open(os.path.join(COMPOSE_DIR, ".env")) as f:
                for line in f:
                    if line.startswith(k + "="):
                        v = line.split("=", 1)[1].strip().strip("'\"")
                        if v:
                            return v
        except FileNotFoundError:
            return None
    return None


def alert(lines: list[str]) -> None:
    if not lines:
        return
    msg = "\n".join(lines)
    log.info("ALERT: %s", msg.replace("\n", " | "))
    url = webhook_url()
    if DRY_RUN or not url:
        return
    body = json.dumps({"username": "Import Check", "content": msg[:1900]}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json",
                                     "User-Agent": "suparr-import-check"}), timeout=20)
    except urllib.error.URLError as e:
        log.warning("Discord post failed: %s", e)


# ---------------------------------------------------------------- main
def run() -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    state = load_state()
    actions = 0
    notes: list[str] = []
    capped = False
    log.info("start: lookback=%sh fail_below=%s%% max_actions=%d dry_run=%s",
             LOOKBACK_HOURS, FAIL_BELOW_PCT, MAX_ACTIONS, DRY_RUN)

    for name, cfg in ARRS.items():
        key = api_key(name)
        if not key:
            log.info("%s: not available, skipped", name)
            continue
        arr, mounts = Arr(name, cfg["base"], key), container_mounts(name)
        done = set(state.get(name, []))
        try:
            recs = arr.imports_since(cutoff)
        except (urllib.error.URLError, OSError) as e:
            log.warning("%s: history unavailable (%s)", name, e)
            continue
        checked_paths: set[str] = set()
        n_ok = n_skip = 0
        for rec in reversed(recs):  # oldest first
            if rec["id"] in done:
                continue
            mark = True
            try:
                imported = (rec.get("data") or {}).get("importedPath")
                cur = arr.current_file(rec, cfg["item"])
                if not cur or not imported or cur["path"] != imported:
                    n_skip += 1  # replaced or deleted since; not ours to judge
                    continue
                if cur["path"] in checked_paths:
                    continue  # multi-episode file, already judged this run
                checked_paths.add(cur["path"])
                host = to_host(cur["path"], mounts)
                if not host or not os.path.isfile(host):
                    log.info("%s: %s not reachable on host, skipped", name, cur["path"])
                    n_skip += 1
                    continue
                s1 = os.path.getsize(host)
                time.sleep(STABLE_WAIT_S)
                if os.path.getsize(host) != s1:
                    mark = False  # still changing; look again next run
                    continue
                status, pct = scan(host)
                if status != "TRUNCATED":
                    n_ok += 1
                    continue
                title = rec.get("sourceTitle", "?")
                if pct >= FAIL_BELOW_PCT:
                    notes.append(f"⚠️ {name}: {title} is truncated ({pct:.1f}% complete), "
                                 f"kept: above the {FAIL_BELOW_PCT:.0f}% auto-fail line. `{cur['path']}`")
                    continue
                grab = arr.grab_for(rec, cfg["item"])
                if not grab:
                    notes.append(f"⚠️ {name}: {title} is truncated ({pct:.1f}% complete) but has no grab "
                                 f"record (manual import?), left in place. `{cur['path']}`")
                    continue
                if actions >= MAX_ACTIONS:
                    capped = True
                    mark = False
                    continue
                actions += 1
                verb = "WOULD fail" if DRY_RUN else "Failed"
                if not DRY_RUN:
                    arr.call("DELETE", f"/{cur['kind']}/{cur['id']}")
                    arr.call("POST", f"/history/failed/{grab['id']}")
                notes.append(f"🔁 {name}: {verb} {title}: truncated ({pct:.1f}% complete). "
                             f"File removed, release blocklisted, searching again. `{cur['path']}`")
            except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
                log.warning("%s: history %s: %s", name, rec.get("id"), e)
                mark = False
            finally:
                if mark:
                    done.add(rec["id"])
        state[name] = sorted(done)
        log.info("%s: %d import events in window, %d ok, %d skipped", name, len(recs), n_ok, n_skip)

    if capped:
        notes.append(f"🛑 Import check stopped after {MAX_ACTIONS} fails this run. That's unusual: "
                     f"check the log before it continues next run.")
    alert(notes)
    if not DRY_RUN:
        save_state(state)
    log.info("done: %d action(s)%s", actions, " (dry run)" if DRY_RUN else "")
    return 0


def main() -> int:
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    with open(LOCK_FILE, "w") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("another run is active, exiting")
            return 0
        return run()


if __name__ == "__main__":
    sys.exit(main())
