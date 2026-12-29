#!/usr/bin/env python3
"""Grab-loop cap for Sonarr, Radarr and Whisparr.

Several cleanups fail a bad grab so the arr blocklists it and searches again:
download-monitor (stalled / metadata-stuck torrents), queue-cleanup (numbering
rejections), import-check (truncated or duplicate imports), SABnzbd itself
(incomplete posts). Each is right on its own. Together they loop when every copy
of an item is dead: the blocklist only stops that one release, the re-search
finds the next copy of the same dead upload, and the nightly MissingEpisodeSearch
/ MissingMoviesSearch starts it again. Found 2026-12-29: Impractical Jokers
S03E18 grabbed 46 times, Guy's Grocery Games S26 episodes 8 times each.

The only thing every re-search path respects is monitoring, so this caps loops
there:

  >= LOOP_CAP failed grabs (history downloadFailed) for one item within
  WINDOW_DAYS, and the item still has no file, and it is monitored
      -> unmonitor it, one Discord alert, remember it in the state file
  capped for RETRY_DAYS
      -> monitor it again; only failures after that moment count from then on

Items that have a file are never touched (upgrade loops are left alone), and
items unmonitored by someone else are never re-monitored (only ones this
script capped are in the state file). At most MAX_ACTIONS unmonitors per arr
per run; past that it stops and alerts.

    python3 grab-loop-cap.py             # cron, hourly
    python3 grab-loop-cap.py --dry-run   # logs decisions, changes nothing
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("grab-loop-cap")

DRY_RUN = "--dry-run" in sys.argv
LOOP_CAP = int(os.environ.get("GRAB_LOOP_CAP", "5"))
WINDOW_DAYS = float(os.environ.get("GRAB_LOOP_WINDOW_DAYS", "30"))
RETRY_DAYS = float(os.environ.get("GRAB_LOOP_RETRY_DAYS", "30"))
MAX_ACTIONS = int(os.environ.get("GRAB_LOOP_MAX_ACTIONS", "25"))
STATE_FILE = os.environ.get("GRAB_LOOP_STATE", "/var/lib/suparr/grab-loop-cap.json")
LOCK_FILE = os.environ.get("GRAB_LOOP_LOCK", "/run/lock/suparr-grab-loop-cap.lock")
COMPOSE_DIR = os.environ.get("COMPOSE_DIR", "/opt/suparr/machine2-arr")

ARRS = {
    "sonarr": {"base": os.environ.get("SONARR_URL", "http://localhost:8989/api/v3"), "item": "episode"},
    "radarr": {"base": os.environ.get("RADARR_URL", "http://localhost:7878/api/v3"), "item": "movie"},
    "whisparr": {"base": os.environ.get("WHISPARR_URL", "http://localhost:6969/api/v3"), "item": "movie"},
}
FAILED = 4   # history eventType downloadFailed (Sonarr, Radarr and Whisparr v3)


def api_key(name: str) -> str | None:
    env = os.environ.get(f"{name.upper()}_API_KEY")
    if env:
        return env
    try:
        out = subprocess.run(["docker", "exec", name, "cat", "/config/config.xml"],
                             capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    s = out.stdout if out.returncode == 0 else ""
    a, b = s.find("<ApiKey>"), s.find("</ApiKey>")
    return s[a + 8:b].strip() if a >= 0 and b > a else None


def call(base: str, key: str, method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, method=method, data=data,
                                 headers={"X-Api-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else None


def parse_date(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def failures_since(base: str, key: str, cutoff: datetime, field: str) -> dict[int, list[datetime]]:
    """item id -> failure times, newest history first, back to cutoff."""
    out: dict[int, list[datetime]] = {}
    for page in range(1, 51):
        res = call(base, key, "GET", f"/history?page={page}&pageSize=250&sortKey=date"
                                     f"&sortDirection=descending&eventType={FAILED}")
        recs = res.get("records", []) if isinstance(res, dict) else []
        if not recs:
            break
        for r in recs:
            when = parse_date(r["date"])
            if when < cutoff:
                return out
            if r.get("eventType") in ("downloadFailed", FAILED) and r.get(field):
                out.setdefault(r[field], []).append(when)
    return out


def describe(base: str, key: str, item: str, iid: int) -> tuple[dict | None, str]:
    """The item record and a human label."""
    if item == "episode":
        e = call(base, key, "GET", f"/episode/{iid}?includeSeries=true")
        if not e:
            return None, f"episode {iid}"
        series = (e.get("series") or {}).get("title", "?")
        return e, f"{series} S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d} \"{e.get('title', '')}\""
    m = call(base, key, "GET", f"/movie/{iid}")
    return (m, f"{m.get('title', '?')} ({m.get('year', '?')})") if m else (None, f"movie {iid}")


def set_monitored(base: str, key: str, item: str, iid: int, value: bool) -> None:
    if item == "episode":
        call(base, key, "PUT", "/episode/monitor", {"episodeIds": [iid], "monitored": value})
    else:
        call(base, key, "PUT", "/movie/editor", {"movieIds": [iid], "monitored": value})


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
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
    body = json.dumps({"username": "Grab Loop Cap", "content": msg[:1900]}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json",
                                     "User-Agent": "suparr-grab-loop-cap"}), timeout=20)
    except urllib.error.URLError as e:
        log.warning("Discord post failed: %s", e)


def run() -> int:
    now = datetime.now(timezone.utc)
    state = load_state()
    notes: list[str] = []
    log.info("start: cap=%d in %gd, retry after %gd, dry_run=%s", LOOP_CAP, WINDOW_DAYS, RETRY_DAYS, DRY_RUN)
    for name, cfg in ARRS.items():
        key = api_key(name)
        if not key:
            log.info("%s: not available, skipped", name)
            continue
        base, item = cfg["base"], cfg["item"]
        field = "episodeId" if item == "episode" else "movieId"
        st = state.setdefault(name, {"capped": {}, "released": {}})
        try:
            # 1) release items capped long enough ago
            for sid, capped_at in list(st["capped"].items()):
                if now - parse_date(capped_at) < timedelta(days=RETRY_DAYS):
                    continue
                rec, label = describe(base, key, item, int(sid))
                if not DRY_RUN:
                    if rec and not rec.get("hasFile"):
                        set_monitored(base, key, item, int(sid), True)
                    del st["capped"][sid]
                    st["released"][sid] = now.isoformat()
                notes.append(f"🔄 {name}: re-monitored {label} after {RETRY_DAYS:g} days; counting failures afresh.")
            # 2) cap items over the line
            fails = failures_since(base, key, now - timedelta(days=WINDOW_DAYS), field)
            acted = 0
            for iid, times in sorted(fails.items(), key=lambda kv: -len(kv[1])):
                released = st["released"].get(str(iid))
                n = sum(1 for t in times if not released or t > parse_date(released))
                if n < LOOP_CAP or str(iid) in st["capped"]:
                    continue
                rec, label = describe(base, key, item, iid)
                if not rec or rec.get("hasFile") or not rec.get("monitored"):
                    continue
                if acted >= MAX_ACTIONS:
                    notes.append(f"🛑 {name}: grab-loop cap stopped after {MAX_ACTIONS} unmonitors this run. "
                                 f"That's unusual: check the log before it continues next run.")
                    break
                acted += 1
                verb = "WOULD unmonitor" if DRY_RUN else "Unmonitored"
                if not DRY_RUN:
                    set_monitored(base, key, item, iid, False)
                    st["capped"][str(iid)] = now.isoformat()
                    st["released"].pop(str(iid), None)
                notes.append(f"🧯 {name}: {verb} {label}: {n} failed grabs in {WINDOW_DAYS:g} days, so searches stop "
                             f"here. Re-monitored automatically in {RETRY_DAYS:g} days; check its history if it matters.")
            log.info("%s: %d items with failures in window, %d capped now, %d capped total",
                     name, len(fails), acted, len(st["capped"]))
        except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
            log.warning("%s: %s", name, e)
    alert(notes)
    if not DRY_RUN:
        save_state(state)
    log.info("done%s", " (dry run)" if DRY_RUN else "")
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
