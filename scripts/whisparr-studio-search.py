#!/usr/bin/env python3
"""Search Whisparr's missing scenes one studio at a time, gently.

A single "search all missing" (14,779 scenes on 2026-12-29) floods Whisparr's
command queue, the indexers and the download clients at once. This walks the
studios that are monitored in Whisparr (the ones Walsh wants every scene from;
WSS_ALL_STUDIOS=1 includes the rest) alphabetically and starts one MoviesSearch
per studio, for that studio's monitored scenes without a file, only after the
previous search has finished. (The first run on 2026-12-29 searched every
studio; 31 of its first 34 were not monitored. Stopped after 262 scenes.) Before each studio it also waits while:

  - the scenes searched in the last 24 h would pass DAILY_BUDGET
    (NZBgeek also serves Sonarr and Radarr; a throttled key hurts them too)
  - Prowlarr has the indexer named GUARD_INDEXER backed off (disabledTill)
  - Whisparr's download queue holds more than MAX_QUEUE items

Phase 2, after the last studio: the same, one monitored performer at a time,
for their monitored missing scenes outside the monitored studios. A scene with
several monitored performers is searched once, under the first alphabetically.

Studios over CHUNK scenes are searched in chunks of CHUNK, still one at a
time. Progress lives in STATE_FILE, so a restart resumes where it stopped.
One Discord message at start, one per pause reason change, one at the end.

    python3 whisparr-studio-search.py            # run (systemd-run, see CLAUDE.md)
    python3 whisparr-studio-search.py --plan     # print the studio order and counts
    python3 whisparr-studio-search.py --status   # progress so far
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("whisparr-studio-search")

WHISPARR = os.environ.get("WHISPARR_URL", "http://localhost:6969/api/v3")
PROWLARR = os.environ.get("PROWLARR_URL", "http://localhost:9696/api/v1")
STATE_FILE = os.environ.get("WSS_STATE", "/var/lib/suparr/whisparr-studio-search.json")
DAILY_BUDGET = int(os.environ.get("WSS_DAILY_BUDGET", "2000"))
MAX_QUEUE = int(os.environ.get("WSS_MAX_QUEUE", "50"))
CHUNK = int(os.environ.get("WSS_CHUNK", "250"))
GUARD_INDEXER = os.environ.get("WSS_GUARD_INDEXER", "NZBgeek")
POLL_S = float(os.environ.get("WSS_POLL", "30"))
COMPOSE_DIR = os.environ.get("COMPOSE_DIR", "/opt/suparr/machine2-arr")
ALL_STUDIOS = os.environ.get("WSS_ALL_STUDIOS", "") == "1"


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


def call(base, key, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, method=method, data=data,
                                 headers={"X-Api-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else None


def webhook_url():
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


def notify(msg):
    log.info("NOTIFY: %s", msg)
    url = webhook_url()
    if not url:
        return
    try:
        urllib.request.urlopen(urllib.request.Request(
            url, data=json.dumps({"username": "Whisparr Search", "content": msg[:1900]}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "suparr-whisparr-search"}), timeout=20)
    except urllib.error.URLError as e:
        log.warning("Discord post failed: %s", e)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"done": [], "searches": [], "started": None}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


def missing_by_studio(wk):
    wanted = None if ALL_STUDIOS else {s["title"] for s in call(WHISPARR, wk, "GET", "/studio") or [] if s.get("monitored")}
    by = defaultdict(list)
    for m in call(WHISPARR, wk, "GET", "/movie") or []:
        studio = m.get("studioTitle") or "(no studio)"
        if wanted is not None and studio not in wanted:
            continue
        if m.get("monitored") and not m.get("hasFile") and m.get("isAvailable", True):
            by[studio].append(m["id"])
    return dict(sorted(by.items(), key=lambda kv: kv[0].casefold()))


def searched_last_24h(st):
    cut = datetime.now(timezone.utc) - timedelta(hours=24)
    return sum(n for when, n in st["searches"] if datetime.fromisoformat(when) > cut)


def pause_reason(st, wk, pk, n_next):
    used = searched_last_24h(st)
    if used and used + n_next > DAILY_BUDGET:
        return f"daily budget ({used}/{DAILY_BUDGET} scenes in the last 24 h)"
    try:
        q = (call(WHISPARR, wk, "GET", "/queue?pageSize=1") or {}).get("totalRecords", 0)
    except (urllib.error.URLError, OSError):
        return "Whisparr unreachable"
    if q > MAX_QUEUE:
        return f"Whisparr download queue at {q} (> {MAX_QUEUE})"
    if pk:
        try:
            ids = {i["id"]: i["name"] for i in call(PROWLARR, pk, "GET", "/indexer") or []}
            for s in call(PROWLARR, pk, "GET", "/indexerstatus") or []:
                if ids.get(s.get("indexerId")) == GUARD_INDEXER and s.get("disabledTill"):
                    if datetime.fromisoformat(s["disabledTill"].replace("Z", "+00:00")) > datetime.now(timezone.utc):
                        return f"{GUARD_INDEXER} backed off in Prowlarr until {s['disabledTill']}"
        except (urllib.error.URLError, OSError):
            return "Prowlarr unreachable"
    return None


def wait_command(wk, cid):
    while True:
        c = call(WHISPARR, wk, "GET", f"/command/{cid}") or {}
        if c.get("status") in ("completed", "failed", "aborted", "cancelled"):
            return c
        time.sleep(POLL_S)


def missing_by_performer(wk):
    """Phase 2: monitored, missing scenes featuring a monitored performer, outside the monitored
    studios (phase 1 covers those). Each scene goes to its first monitored performer alphabetically,
    so it is searched once and the assignment is the same after a restart."""
    perfs = {p["foreignId"]: (p.get("name") or p.get("fullName") or p["foreignId"])
             for p in call(WHISPARR, wk, "GET", "/performer") or [] if p.get("monitored")}
    mon_studios = {s["title"] for s in call(WHISPARR, wk, "GET", "/studio") or [] if s.get("monitored")}
    order = sorted(perfs, key=lambda f: perfs[f].casefold())
    by = {perfs[f]: [] for f in order}
    for m in call(WHISPARR, wk, "GET", "/movie") or []:
        if not m.get("monitored") or m.get("hasFile") or not m.get("isAvailable", True):
            continue
        if (m.get("studioTitle") or "") in mon_studios:
            continue
        mine = [f for f in order if f in set(m.get("performerForeignIds") or [])]
        if mine:
            by[perfs[mine[0]]].append(m["id"])
    return {k: v for k, v in by.items() if v}


def run_phase(label, groups, done, st, wk, pk):
    last_pause = None
    for group, ids in groups.items():
        if group in done:
            continue
        for i in range(0, len(ids), CHUNK):
            chunk = ids[i:i + CHUNK]
            while True:
                why = pause_reason(st, wk, pk, len(chunk))
                if not why:
                    break
                if why != last_pause:
                    log.info("paused: %s", why)
                    if not why.startswith("daily budget") and not why.startswith("Whisparr download queue"):
                        notify(f"⏸️ Whisparr search paused: {why}.")
                    last_pause = why
                time.sleep(max(POLL_S, 300))
            last_pause = None
            cmd = call(WHISPARR, wk, "POST", "/command", {"name": "MoviesSearch", "movieIds": chunk})
            st["searches"].append([datetime.now(timezone.utc).isoformat(), len(chunk)])
            st["searches"] = st["searches"][-2000:]
            save_state(st)
            t0 = time.time()
            res = wait_command(wk, cmd["id"])
            log.info("%s %s: %d scenes (%d-%d of %d) %s in %.0fs", label, group, len(chunk), i + 1,
                     i + len(chunk), len(ids), res.get("status"), time.time() - t0)
        done.append(group)
        save_state(st)


def main():
    wk, pk = api_key("whisparr"), api_key("prowlarr")
    if not wk:
        log.error("no Whisparr API key")
        return 1
    st = load_state()
    st.setdefault("perf_done", [])
    studios = missing_by_studio(wk)
    if "--plan" in sys.argv or "--status" in sys.argv:
        todo = {s: ids for s, ids in studios.items() if s not in st["done"]}
        perf = {p: ids for p, ids in missing_by_performer(wk).items() if p not in st["perf_done"]}
        print(f"phase 1 studios: {len(studios)} total, {len(todo)} to go, {sum(len(v) for v in todo.values())} scenes; "
              f"phase 2 performers: {len(perf)} to go, {sum(len(v) for v in perf.values())} scenes; "
              f"searched last 24h: {searched_last_24h(st)}")
        if "--plan" in sys.argv:
            for s, ids in list(todo.items())[:40]:
                print(f"  studio    {len(ids):5d}  {s}")
            for p, ids in perf.items():
                print(f"  performer {len(ids):5d}  {p}")
        return 0
    total = sum(len(v) for s, v in studios.items() if s not in st["done"])
    if not st.get("started"):
        st["started"] = datetime.now(timezone.utc).isoformat()
        notify(f"🔎 Whisparr missing-scene search started ({'all' if ALL_STUDIOS else 'monitored'} studios): {total} scenes across "
               f"{sum(s not in st['done'] for s in studios)} studios, one studio at a time, "
               f"at most {DAILY_BUDGET} scenes a day. Monitored performers follow.")
        save_state(st)
    if not st.get("studios_finished"):
        run_phase("studio", studios, st["done"], st, wk, pk)
        st["studios_finished"] = datetime.now(timezone.utc).isoformat()
        save_state(st)
        notify(f"✅ Whisparr studio phase finished: {len(st['done'])} studios. Starting monitored performers.")
    perf = missing_by_performer(wk)      # computed after phase 1, so it reflects what phase 1 filled
    run_phase("performer", perf, st["perf_done"], st, wk, pk)
    notify(f"✅ Whisparr missing-scene search finished: studios, then {len(st['perf_done'])} performers, "
           f"since {st['started'][:10]}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
