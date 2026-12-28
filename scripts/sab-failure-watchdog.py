#!/usr/bin/env python3
"""
sab-failure-watchdog.py — Catches SABnzbd mass-article-failure events live.

Tails the sabnzbd container log continuously. When "unavailable on all
servers" lines spike within a short window (the exact signature of the
2026-08-12 14:37 incident), immediately captures:
  - live connection state to the configured news server (netstat via gluetun)
  - a fresh raw NNTP test connection, to get the REAL protocol-level
    response code at the moment of failure (not just SAB's summarized log
    message, which collapses several distinct failure modes into one line)
  - SABnzbd's current queue/history/warnings snapshot

Writes a timestamped diagnostic bundle to disk and alerts Discord.
Cooldown prevents alert spam during a sustained incident; snapshots keep
being written on an interval throughout so we get a timeline, not just
one frame.

Runs as a systemd service (persistent, lightweight — log tailing + API
calls only, no raw hardware access). When the sabnzbd container stops or is
recreated, `docker logs -f` ends and this exits; systemd (Restart=always,
RestartSec=10) restarts it and it attaches to the new container. A high
NRestarts count therefore measures SAB downtime, not a bug.

Snapshots older than SAB_WATCHDOG_RETENTION_DAYS (default 30) are pruned at
start and after each new snapshot. Unit: scripts/sab-failure-watchdog.service,
installed by init-machine2-arr.sh.
"""

import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from collections import deque
from datetime import datetime

SAB_CONTAINER = "sabnzbd"
GLUETUN_CONTAINER = "gluetun"
SAB_API_URL = "http://localhost:8085/api"
FAILURE_PATTERN = re.compile(r"unavailable on all servers")
WINDOW_SECONDS = 90
TRIGGER_THRESHOLD = 8
ALERT_COOLDOWN_SECONDS = 600
SNAPSHOT_DIR = "/opt/suparr/logs/sab-watchdog"
DISCORD_ENV_FILE = "/opt/suparr/machine2-arr/.env"
SNAPSHOT_RETENTION_DAYS = int(os.environ.get("SAB_WATCHDOG_RETENTION_DAYS", "30"))

os.makedirs(SNAPSHOT_DIR, exist_ok=True)


def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def get_discord_webhook():
    try:
        with open(DISCORD_ENV_FILE) as f:
            for line in f:
                m = re.match(r"^DISCORD_(ALERTS_)?WEBHOOK_URL=(.+)$", line.strip())
                if m:
                    return m.group(2).strip("'\"")
    except Exception:
        pass
    return None


def prune_snapshots():
    """Delete snapshot_*.json older than SNAPSHOT_RETENTION_DAYS (they piled up
    unbounded: 1,296 files by 2026-12-28)."""
    cutoff = time.time() - SNAPSHOT_RETENTION_DAYS * 86400
    removed = 0
    try:
        for name in os.listdir(SNAPSHOT_DIR):
            if name.startswith("snapshot_") and name.endswith(".json"):
                path = os.path.join(SNAPSHOT_DIR, name)
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    removed += 1
    except OSError as e:
        log(f"WARN: snapshot prune failed: {e}")
    if removed:
        log(f"Pruned {removed} snapshot(s) older than {SNAPSHOT_RETENTION_DAYS} days")


def notify_discord(content):
    # Discord's edge (Cloudflare) blocks Python's default urllib User-Agent
    # with a 403/error-1010 bot challenge. curl's UA is accepted (matches
    # the pattern already used by the other alerting scripts in this repo).
    url = get_discord_webhook()
    if not url:
        log("WARN: no Discord webhook found, skipping alert")
        return
    payload = json.dumps({"username": "SAB Failure Watchdog", "content": content})
    try:
        result = subprocess.run(
            ["curl", "-s", "-X", "POST", url, "-H", "Content-Type: application/json",
             "-d", payload, "-w", "%{http_code}"],
            capture_output=True, text=True, timeout=15,
        )
        code = result.stdout.strip()[-3:]
        if code != "204":
            log(f"WARN: discord send returned HTTP {code}: {result.stdout}")
    except Exception as e:
        log(f"WARN: discord send failed: {e}")


def sab_api_key():
    out = subprocess.run(
        ["docker", "exec", SAB_CONTAINER, "sh", "-c",
         "grep -m1 api_key /config/sabnzbd.ini | cut -d= -f2 | tr -d ' '"],
        capture_output=True, text=True, timeout=15,
    )
    return out.stdout.strip()


def sab_api(mode, key):
    url = f"{SAB_API_URL}?mode={mode}&apikey={key}&output=json"
    with urllib.request.urlopen(url, timeout=15) as resp:
        return json.loads(resp.read())


def news_server_config():
    out = subprocess.run(
        ["docker", "exec", SAB_CONTAINER, "sh", "-c",
         "grep -A10 '\\[\\[news.eweka.nl\\]\\]' /config/sabnzbd.ini"],
        capture_output=True, text=True, timeout=15,
    )
    cfg = {}
    for line in out.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def live_nntp_test(host, port, user, pw):
    """Open a fresh connection right now and report the raw protocol response."""
    try:
        ctx = ssl.create_default_context()
        raw = socket.create_connection((host, port), timeout=10)
        s = ctx.wrap_socket(raw, server_hostname=host)

        def read_line():
            buf = b""
            while not buf.endswith(b"\r\n"):
                chunk = s.recv(1)
                if not chunk:
                    break
                buf += chunk
            return buf.decode(errors="replace").strip()

        result = {"connect": read_line()}
        s.sendall(f"AUTHINFO USER {user}\r\n".encode())
        result["auth_user"] = read_line()
        s.sendall(f"AUTHINFO PASS {pw}\r\n".encode())
        result["auth_pass"] = read_line()
        s.sendall(b"QUIT\r\n")
        s.close()
        return result
    except Exception as e:
        return {"error": str(e)}


def connection_snapshot():
    out = subprocess.run(
        ["docker", "exec", GLUETUN_CONTAINER, "sh", "-c", "netstat -an 2>/dev/null | grep :563"],
        capture_output=True, text=True, timeout=15,
    )
    lines = out.stdout.strip().splitlines()
    states = {}
    for line in lines:
        parts = line.split()
        if len(parts) >= 4:
            state = parts[-1]
            states[state] = states.get(state, 0) + 1
    return {"total": len(lines), "by_state": states, "raw": lines}


def take_snapshot(reason):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log(f"SNAPSHOT triggered: {reason}")

    snapshot = {"timestamp": ts, "reason": reason}

    try:
        key = sab_api_key()
        snapshot["queue"] = sab_api("queue", key)
        snapshot["warnings"] = sab_api("warnings", key)
    except Exception as e:
        snapshot["sab_api_error"] = str(e)

    snapshot["connections"] = connection_snapshot()

    cfg = news_server_config()
    pw_out = subprocess.run(
        ["docker", "exec", SAB_CONTAINER, "sh", "-c",
         "grep -A10 '\\[\\[news.eweka.nl\\]\\]' /config/sabnzbd.ini | grep -m1 password | cut -d= -f2 | tr -d ' '"],
        capture_output=True, text=True, timeout=15,
    )
    password = pw_out.stdout.strip()
    if cfg.get("host") and cfg.get("username") and password:
        snapshot["live_nntp_test"] = live_nntp_test(
            cfg["host"], int(cfg.get("port", 563)), cfg["username"], password
        )

    path = os.path.join(SNAPSHOT_DIR, f"snapshot_{ts}.json")
    with open(path, "w") as f:
        json.dump(snapshot, f, indent=2)
    log(f"Snapshot written: {path}")
    prune_snapshots()

    conn_summary = snapshot.get("connections", {}).get("by_state", {})
    nntp = snapshot.get("live_nntp_test", {})
    nntp_summary = nntp.get("auth_pass") or nntp.get("error") or "unknown"
    q = snapshot.get("queue", {}).get("queue", {})
    q_summary = f"{q.get('noofslots', '?')} items, {q.get('status', '?')}"

    return path, conn_summary, nntp_summary, q_summary


def main():
    log("SAB failure watchdog starting...")
    prune_snapshots()
    log(f"Watching for '{FAILURE_PATTERN.pattern}' — trigger at {TRIGGER_THRESHOLD}/{WINDOW_SECONDS}s")

    proc = subprocess.Popen(
        ["docker", "logs", "-f", "--since", "0s", SAB_CONTAINER],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )

    timestamps = deque()
    last_alert = 0
    in_incident = False
    last_incident_snapshot = 0

    for line in proc.stdout:
        if FAILURE_PATTERN.search(line):
            now = time.time()
            timestamps.append(now)
            while timestamps and now - timestamps[0] > WINDOW_SECONDS:
                timestamps.popleft()

            if len(timestamps) >= TRIGGER_THRESHOLD:
                if not in_incident:
                    in_incident = True
                    log(f"INCIDENT DETECTED: {len(timestamps)} failures in {WINDOW_SECONDS}s window")

                if now - last_incident_snapshot > 120:
                    last_incident_snapshot = now
                    path, conns, nntp, qsum = take_snapshot(
                        f"{len(timestamps)} 'unavailable on all servers' in last {WINDOW_SECONDS}s"
                    )
                    if now - last_alert > ALERT_COOLDOWN_SECONDS:
                        last_alert = now
                        notify_discord(
                            f"**SAB mass-failure detected** — {len(timestamps)} article failures in "
                            f"{WINDOW_SECONDS}s.\nConnections: `{conns}`\nLive NNTP test: `{nntp}`\n"
                            f"Queue: {qsum}\nSnapshot: `{path}`"
                        )
            else:
                if in_incident and len(timestamps) == 0:
                    in_incident = False
                    log("Incident appears resolved (no failures in window)")
        # naturally decay the window even without new failure lines
        now = time.time()
        while timestamps and now - timestamps[0] > WINDOW_SECONDS:
            timestamps.popleft()
        if in_incident and not timestamps:
            in_incident = False
            log("Incident resolved")


if __name__ == "__main__":
    main()
