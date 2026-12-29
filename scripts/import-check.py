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

Sonarr imports are also checked for the wrong episode (added 2026-12-10, after an
audit found 115 library files filed on the wrong episode: streaming services number
seasons differently from TVDB, and Sonarr imports by the SxxEyy in the name). When the
release's episode title clearly names a different episode of the series, the import is
failed the same way as a truncated one (file removed, release blocklisted, re-search).
Default (IMPORT_CHECK_WRONG_EPISODE=refile, since 2026-12-29): when the episode the release
names has no file, the file is moved onto it (Sonarr ManualImport of the library path, then a
rename so Plex matches the new episode) and the episode it was filed on is searched again. The
release is not blocklisted: its content is good, only its numbering differs. If Sonarr re-grabs
it for the old slot, the named episode now has a file, so that import takes the fail path. When
the named episode already has a file, the import is a duplicate and is failed as before. Before
refile, every wrong-episode import was failed, which threw away good copies and looped: No
Reservations S03 cycled 17 times, and Windy City Rehab S01E11 could never be filled (2026-12-29).
=fail keeps the old behaviour: without the blocklist Sonarr re-grabs the same misnumbered
release every time the slot is searched (seen 2026-12-10 minutes after the re-link). The known
cost: a release that is itself mislabelled (Outlander BoMB S02E07 carries E06's title) is moved
to or failed for the wrong episode. =alert only posts to Discord; =off disables. Manual imports are never
judged (whoever imported by hand chose the episode; their source names are often the old
library filename). "Clearly": the
release text matches that episode's title at >= 0.75 (both ways: most of the title is in
the release, and most of the release text is that title), and beats every other title,
the target's included, by >= 0.25. Releases with no episode title, multi-episode
releases, and targets titled TBA are not judged.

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
import re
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
TITLE_MATCH = 0.75     # release text vs the episode it names
TITLE_MARGIN = 0.25    # lead over every other title, the target's included
WRONG_EPISODE = os.environ.get("IMPORT_CHECK_WRONG_EPISODE", "refile")   # refile | fail | alert | off
COMMAND_WAIT_S = float(os.environ.get("IMPORT_CHECK_COMMAND_WAIT", "90"))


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

    def wrong_episode(self, rec: dict, cache: dict) -> dict | None:
        """Sonarr only: the episode this import's release names, when it is not the one it was filed on."""
        ep = self.call("GET", f"/episode/{rec['episodeId']}")
        sid = (ep or {}).get("seriesId")
        if not sid:
            return None
        if sid not in cache:
            cache[sid] = self.call("GET", f"/episode?seriesId={sid}") or []
        return names_other_episode(rec.get("sourceTitle") or "", ep, cache[sid])

    def current_file(self, rec: dict, item: str) -> dict | None:
        if item == "episode":
            ep = self.call("GET", f"/episode/{rec['episodeId']}?includeEpisodeFile=true")
            f = ep.get("episodeFile") if ep else None
            return {"id": f["id"], "path": f["path"], "kind": "episodefile"} if f else None
        mv = self.call("GET", f"/movie/{rec['movieId']}")
        f = mv.get("movieFile") if mv else None
        return {"id": f["id"], "path": f["path"], "kind": "moviefile"} if f else None

    def episode_with_file(self, eid: int) -> dict | None:
        return self.call("GET", f"/episode/{eid}?includeEpisodeFile=true")

    def run_command(self, body: dict) -> dict | None:
        """POST a Sonarr command and wait for it to finish. The final command record, or None on timeout."""
        cmd = self.call("POST", "/command", body) or {}
        deadline = time.time() + COMMAND_WAIT_S
        while cmd.get("id") is not None and time.time() < deadline:
            if cmd.get("status") in ("completed", "failed", "aborted"):
                return cmd
            time.sleep(min(2.0, COMMAND_WAIT_S / 10))
            cmd = self.call("GET", f"/command/{cmd['id']}") or {}
        return cmd if cmd.get("status") in ("completed", "failed", "aborted") else None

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


# ---------------------------------------------------------------- wrong-episode check
_STOP = set("the a an and of to in on at for vs is with part pt".split())
_QUALITY = re.compile(r"^(\d{3,4}[pi]|4k|uhd|web|webrip|web-dl|webdl|hdtv|bluray|blu-ray|bdrip|dvdrip|amzn|nf|hmax|max|dsnp"
                      r"|hulu|pcok|atvp|pmtp|cr|multi|dual|proper|repack|rerip|internal|aac\d?|ddp\d?|dd\d?|eac3|ac3"
                      r"|h|x26[45]|h26[45]|hevc|avc|ntsc|pal|dvd|10bit|hdr|dv|sdr|mkv|mp4)$", re.I)
_MARKER = re.compile(r"(?i)(?:^|[^a-z0-9])s\d{1,2}e\d{1,4}((?:-?e\d{1,4})*)(?=[^a-z0-9]|$)")


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("'", "").replace("\u2019", ""))


def release_episode_words(release: str) -> list[str] | None:
    """The episode-title words of a single-episode release ("Show.S03E04.The.Man.from.Jupiter.1080p..."
    -> [the, man, from, jupiter]). None when there is no SxxEyy marker or the release spans episodes."""
    m = _MARKER.search(release)
    if not m or m.group(1):
        return None
    out = []
    for w in re.split(r"[ ._\-\[\]()]+", release[m.end():]):
        if not w:
            continue
        if _QUALITY.match(w):
            break
        out.append(w)
    return _words(" ".join(out))


def title_score(rel: list[str], title: str) -> float:
    """min(how much of the title is in the release text, how much of the release text is the title)."""
    tw = [w for w in _words(re.sub(r"\(\d{4}\)", " ", title)) if w not in _STOP]   # "Orlando (2017) - Hour 1"
    rk = [w for w in rel if w not in _STOP]
    if not tw or not rk:
        return 0.0
    rs, ts = set(rel), set(tw)
    return min(sum(w in rs for w in tw) / len(tw), sum(w in ts for w in rk) / len(rk))


def names_other_episode(release: str, target: dict, episodes: list[dict]) -> dict | None:
    """The episode the release clearly names when that is not the target, else None."""
    if not (target.get("title") or "").strip() or target["title"].strip().upper() == "TBA":
        return None
    rel = release_episode_words(release)
    if not rel:
        return None
    # Candidates: the target's season and Specials. Shows reuse names across seasons (Antiques
    # Roadshow returns to Orlando in S12 and S21), so another regular season is never the answer.
    pool = [e for e in episodes if e.get("seasonNumber") in (0, target.get("seasonNumber"))]
    scored = sorted(((title_score(rel, e["title"]), e) for e in pool
                     if (e.get("title") or "").strip() and e["title"].strip().upper() != "TBA"),
                    key=lambda t: -t[0])
    if not scored:
        return None
    best, ep = scored[0]
    runner = scored[1][0] if len(scored) > 1 else 0.0
    if ep["id"] == target["id"] or best < TITLE_MATCH or best - runner < TITLE_MARGIN:
        return None
    return ep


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
        series_eps: dict = {}
        n_ok = n_skip = 0

        def fail(rec, cur, title, reason) -> bool:
            """Fail the grab behind this import. False when held back by the cap (retry next run)."""
            nonlocal actions, capped
            grab = arr.grab_for(rec, cfg["item"])
            if not grab:
                notes.append(f"⚠️ {name}: {title} is {reason} but has no grab record (manual import?), "
                             f"left in place. `{cur['path']}`")
                return True
            if actions >= MAX_ACTIONS:
                capped = True
                return False
            actions += 1
            verb = "WOULD fail" if DRY_RUN else "Failed"
            if not DRY_RUN:
                arr.call("DELETE", f"/{cur['kind']}/{cur['id']}")
                arr.call("POST", f"/history/failed/{grab['id']}")
            notes.append(f"🔁 {name}: {verb} {title}: {reason}. "
                         f"File removed, release blocklisted, searching again. `{cur['path']}`")
            return True

        def refile(rec, cur, title, other) -> bool:
            """Move a misnumbered import onto the episode its release names (that episode has no file).
            False when held back by the cap or not completed (retry next run)."""
            nonlocal actions, capped
            if actions >= MAX_ACTIONS:
                capped = True
                return False
            actions += 1
            src = arr.call("GET", f"/episode/{rec['episodeId']}") or {}
            frm = f"S{src.get('seasonNumber', 0):02d}E{src.get('episodeNumber', 0):02d}"
            to = f"S{other['seasonNumber']:02d}E{other['episodeNumber']:02d} \"{other['title']}\""
            if DRY_RUN:
                notes.append(f"🔀 {name}: WOULD re-file {title} from {frm} to {to}. `{cur['path']}`")
                return True
            ef = arr.call("GET", f"/episodefile/{cur['id']}") or {}
            done_cmd = arr.run_command({"name": "ManualImport", "importMode": "move", "files": [{
                "path": cur["path"], "seriesId": other["seriesId"], "episodeIds": [other["id"]],
                "quality": ef.get("quality"), "languages": ef.get("languages") or [{"id": 1, "name": "English"}],
                "releaseGroup": ef.get("releaseGroup") or ""}]})
            moved = (arr.episode_with_file(other["id"]) or {}).get("episodeFile")
            if not done_cmd or done_cmd.get("status") != "completed" or not moved:
                notes.append(f"⚠️ {name}: could not re-file {title} from {frm} to {to} "
                             f"({(done_cmd or {}).get('status', 'timed out')}). Left in place. `{cur['path']}`")
                return True
            arr.run_command({"name": "RenameFiles", "seriesId": other["seriesId"], "files": [moved["id"]]})
            arr.call("POST", "/command", {"name": "EpisodeSearch", "episodeIds": [rec["episodeId"]]})
            notes.append(f"🔀 {name}: Re-filed {title} from {frm} to {to}: the release numbers it differently. "
                         f"{frm} is being searched again. `{moved.get('path', cur['path'])}`")
            return True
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
                title = rec.get("sourceTitle", "?")
                if cfg["item"] == "episode" and WRONG_EPISODE in ("alert", "fail", "refile") and rec.get("downloadId") \
                        and arr.grab_for(rec, cfg["item"]):
                    other = arr.wrong_episode(rec, series_eps)
                    if other:
                        reason = (f"filed on the wrong episode (release names S{other['seasonNumber']:02d}"
                                  f"E{other['episodeNumber']:02d} \"{other['title']}\")")
                        if WRONG_EPISODE == "refile" and not (arr.episode_with_file(other["id"]) or {}).get("episodeFile"):
                            mark = refile(rec, cur, title, other)
                            continue
                        if WRONG_EPISODE in ("fail", "refile"):
                            mark = fail(rec, cur, title, reason)
                            continue
                        notes.append(f"🔀 {name}: {title} may be {reason}. Kept; check it and move it if "
                                     f"so. `{cur['path']}`")
                status, pct = scan(host)
                if status != "TRUNCATED":
                    n_ok += 1
                    continue
                if pct >= FAIL_BELOW_PCT:
                    notes.append(f"⚠️ {name}: {title} is truncated ({pct:.1f}% complete), "
                                 f"kept: above the {FAIL_BELOW_PCT:.0f}% auto-fail line. `{cur['path']}`")
                    continue
                mark = fail(rec, cur, title, f"truncated ({pct:.1f}% complete)")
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
