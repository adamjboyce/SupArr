#!/usr/bin/env python3
"""Auto-import blocked downloads across Sonarr, Radarr, and Lidarr.

Sweeps completed queue items and force-imports those stuck on:
- "matched by ID" (Radarr/Sonarr — release name doesn't match but ID does)
- "unmatched tracks" (Lidarr — metadata mismatch on new releases)

Never force-imports "folder mismatch" ("Episode X was unexpected considering the
<folder> folder name"): the release title and the file inside disagree on the
episode number (e.g. Disney+ rips numbered differently from TVDB), and the preview
maps by the file's number, so forcing it files the wrong episode. Those are left
for queue-cleanup.sh to blocklist so Sonarr tries another release (2026-11-16).

Also cleans up:
- "not an upgrade" → remove from queue (keep download)
- "no files found" → remove from queue and client

Run via cron every 30 minutes or on-demand.

Usage:
    python3 auto-import.py              # Run all checks
    python3 auto-import.py --dry-run    # Show what would happen without doing it
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("auto-import")

DRY_RUN = "--dry-run" in sys.argv

# Container-side mount for download clients in every *arr. Imports from anywhere
# else (i.e. the library) are refused, see execute_import.
DOWNLOADS_PREFIX = "/downloads/"
# Host side of that mount (same for every arr on Privateer: /mnt/downloads:/downloads).
DOWNLOADS_HOST = os.environ.get("AUTO_IMPORT_DOWNLOADS_HOST", "/mnt/downloads")
# Repeated-failure tracking (2026-12-10): 60 items failed 350 sweeps in a row with no alert.
STATE_FILE = os.environ.get("AUTO_IMPORT_STATE", "/var/lib/suparr/auto-import-failures.json")
ALERT_AFTER_FAILS = int(os.environ.get("AUTO_IMPORT_ALERT_AFTER", "6"))  # 6 sweeps = 3 h
COMPOSE_DIR = os.environ.get("COMPOSE_DIR", "/opt/suparr/machine2-arr")


# ================================================================
# Arr configurations — add API keys here
# ================================================================

ARRS = {
    "sonarr": {
        "base": "http://localhost:8989/api/v3",
        "key_cmd": "docker exec sonarr cat /config/config.xml | grep -oP '(?<=<ApiKey>)[^<]+'",
        "queue_params": "&includeUnknownSeriesItems=true",
        "id_field": "seriesId",
        "import_mode": "copy",
    },
    "radarr": {
        "base": "http://localhost:7878/api/v3",
        "key_cmd": "docker exec radarr cat /config/config.xml | grep -oP '(?<=<ApiKey>)[^<]+'",
        "queue_params": "",
        "id_field": "movieId",
        "import_mode": "move",
    },
    "lidarr": {
        "base": "http://localhost:8686/api/v1",
        "key_cmd": "docker exec lidarr cat /config/config.xml | grep -oP '(?<=<ApiKey>)[^<]+'",
        "queue_params": "&includeUnknownArtistItems=true",
        "id_field": "artistId",
        "import_mode": "move",
    },
}


@dataclass
class ImportAction:
    """A planned import or removal action."""

    arr: str
    action: str  # import | remove | remove_and_delete
    title: str
    queue_ids: list[int]
    download_id: str
    entity_id: int | None  # movieId, seriesId, artistId
    reason: str
    output_path: str = ""


def get_api_key(arr_name: str) -> str | None:
    """Get API key from the container's config.xml."""
    try:
        result = subprocess.run(
            ["bash", "-c", ARRS[arr_name]["key_cmd"]],
            capture_output=True, text=True, timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except Exception:
        return None


def api_call(base: str, key: str, endpoint: str, method: str = "GET", data: dict | None = None) -> dict | list | None:
    """Make an API call to an arr service."""
    cmd = ["curl", "-s", f"{base}{endpoint}", "-H", f"X-Api-Key: {key}"]
    stdin_data = None
    if method in ("POST", "DELETE"):
        cmd.extend(["-X", method, "-H", "Content-Type: application/json"])
        if data:
            # Pass via stdin to avoid "Argument list too long" on large payloads
            cmd.extend(["-d", "@-"])
            stdin_data = json.dumps(data)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                                input=stdin_data)
        if result.stdout.strip():
            return json.loads(result.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        pass
    return None


def classify_issue(record: dict) -> str:
    """Classify the import issue from status messages."""
    for m in record.get("statusMessages", []):
        for msg in m.get("messages", []):
            if "matched to movie by ID" in msg or "matched to series by ID" in msg:
                return "matched_by_id"
            if "was unexpected considering" in msg:
                return "folder_mismatch"
            if "unmatched tracks" in msg.lower() or "Has unmatched tracks" in msg:
                return "unmatched_tracks"
            if "Not a Custom Format upgrade" in msg or "Not an upgrade" in msg:
                return "not_upgrade"
            if "No files found" in msg or "no eligible" in msg.lower():
                return "no_files"
            if "Unable to parse" in msg:
                return "unparseable"
            if "already imported" in msg.lower():
                return "already_imported"
            if "Failed to import" in msg:
                return "import_failed"
    return "unknown"


def scan_queue(arr_name: str, config: dict, api_key: str) -> list[ImportAction]:
    """Scan an arr's completed queue for actionable items (all pages)."""
    actions: list[ImportAction] = []

    # Fetch all pages — a single page missed the 300+ item backlog
    records = []
    for page in range(1, 20):
        data = api_call(
            config["base"], api_key,
            f"/queue?pageSize=500&page={page}{config['queue_params']}",
        )
        if not data or not isinstance(data, dict):
            break
        page_recs = data.get("records", [])
        # Only keep items that need action (warning/blocked/pending)
        for r in page_recs:
            state = r.get("trackedDownloadState", "")
            status = r.get("trackedDownloadStatus", "")
            if state in ("importBlocked", "importPending") or status == "warning":
                records.append(r)
        total = data.get("totalRecords", 0)
        if page * 500 >= total:
            break

    if not records:
        return actions

    # Group by downloadId
    from collections import defaultdict
    by_download: dict[str, list] = defaultdict(list)
    for r in records:
        did = r.get("downloadId", "")
        if did:
            by_download[did].append(r)

    for download_id, group in by_download.items():
        first = group[0]
        title = first.get("title", "?")[:70]
        state = first.get("trackedDownloadState", "")
        entity_id = first.get(config["id_field"])
        queue_ids = [r["id"] for r in group]
        issue = classify_issue(first)

        # Skip items that are actively importing
        if state == "importing" and issue == "unknown":
            continue

        if issue == "folder_mismatch":
            log.info("%s: SKIP %s (folder_mismatch — episode numbering ambiguous, left for queue-cleanup)",
                     arr_name, title)
            continue
        if issue in ("matched_by_id", "unmatched_tracks", "import_failed"):
            actions.append(ImportAction(
                arr=arr_name,
                action="import",
                title=title,
                queue_ids=queue_ids,
                download_id=download_id,
                entity_id=entity_id,
                reason=issue,
                output_path=first.get("outputPath") or "",
            ))
        elif issue == "not_upgrade":
            actions.append(ImportAction(
                arr=arr_name,
                action="remove",
                title=title,
                queue_ids=queue_ids,
                download_id=download_id,
                entity_id=entity_id,
                reason=issue,
            ))
        elif issue == "no_files":
            actions.append(ImportAction(
                arr=arr_name,
                action="remove_and_delete",
                title=title,
                queue_ids=queue_ids,
                download_id=download_id,
                entity_id=entity_id,
                reason=issue,
            ))
        elif issue == "already_imported":
            actions.append(ImportAction(
                arr=arr_name,
                action="remove",
                title=title,
                queue_ids=queue_ids,
                download_id=download_id,
                entity_id=entity_id,
                reason=issue,
            ))

    return actions



# ================================================================
# Name check for "matched by ID" imports
# ================================================================
# Sonarr/Radarr hold a download when its release name doesn't parse to the
# series/movie it was grabbed for. We only force those through when the
# release name still contains the show's own title (or a known alias) as a
# run of whole words, e.g. "Married.at.First.Sight.Australia" vs
# "Married at First Sight (AU)". Anything else waits for a human.

def _tokens(text: str) -> list[str]:
    text = text.lower().replace("&", " and ").replace("'", "")
    return re.findall(r"[a-z0-9]+", text)


def _core_title(title: str) -> list[str]:
    # Drop "(AU)", "(US)", "(2005)" and similar qualifiers.
    return _tokens(re.sub(r"\([^)]*\)", " ", title))


def _contains_run(haystack: list[str], needle: list[str]) -> bool:
    n = len(needle)
    return n > 0 and any(haystack[i:i + n] == needle for i in range(len(haystack) - n + 1))


def release_matches_entity(release_title: str, names: list[str]) -> bool:
    rel = _tokens(release_title)
    return any(_contains_run(rel, _core_title(n)) for n in names if n)


def _title_segments(title: str) -> list[list[str]]:
    """'New York - Hudson Valley' -> [[new, york], [hudson, valley]]; 'Harbin, China' -> [[harbin], [china]].
    Each segment of 4+ letters counts on its own: release names often carry only part of it."""
    segs = [_core_title(x) for x in re.split(r"\s+-\s+|[:,;/]", title or "")]
    return [t for t in segs if t and len("".join(t)) >= 4]


def names_episode(release_tokens: list[str], title: str) -> bool:
    return any(_contains_run(release_tokens, seg) for seg in _title_segments(title))


def wrong_episode_title(release_title: str, target_titles: list[str], other_titles: list[str],
                        series_title: str = "") -> str | None:
    """Return the other episode's title when the release names it and not the target.
    Releases with no episode title at all pass (MAFS-style S05E22.1080p...)."""
    # Only the part after the episode marker carries an episode title
    # ("Show.S06E04.Hudson.Valley.1080p"). Without a marker there's nothing to judge.
    m = re.search(r"(?i)(?:^|[^a-z0-9])s\d{1,2}e\d{1,3}(?:e\d{1,3})*(?=[^a-z0-9]|$)", release_title)
    if not m:
        return None
    rel = _tokens(release_title[m.end():])
    if any(names_episode(rel, t) for t in target_titles):
        return None
    # A segment that's just the show's name ("Survivor: Tocantins Preview" -> "Survivor")
    # says nothing about which episode this is.
    series = set(_core_title(series_title))
    for t in other_titles:
        segs = [g for g in _title_segments(t) if not set(g) <= series]
        if any(_contains_run(rel, g) for g in segs):
            return t
    return None


def entity_names(config: dict, api_key: str, arr: str, entity_id: int | None) -> list[str]:
    if not entity_id or arr not in ("sonarr", "radarr"):
        return []
    ep = "series" if arr == "sonarr" else "movie"
    ent = api_call(config["base"], api_key, f"/{ep}/{entity_id}")
    if not isinstance(ent, dict):
        return []
    names = [ent.get("title", "")]
    names += [a.get("title", "") for a in ent.get("alternateTitles", []) or []]
    return names


def execute_import(config: dict, api_key: str, action: ImportAction) -> tuple[bool, str]:
    """Execute a manual import for a blocked download."""
    entity_id = action.entity_id

    # Preview by downloadId ONLY. Never add seriesId/movieId/artistId (2026-11-30):
    # when Sonarr doesn't recognise the downloadId, a request that also carries the
    # series id returns EVERY file already in that series' library folder
    # (filterExistingFiles has no effect). Importing a library file onto itself makes
    # Sonarr delete it as an "Upgrade" (recycle bin off) and then fail the copy.
    # That destroyed ~460 episodes across 4 series between Nov 3 and Nov 30.
    preview = api_call(
        config["base"], api_key,
        f"/manualimport?downloadId={action.download_id}&filterExistingFiles=true",
    )
    if not preview or not isinstance(preview, list):
        return False, "preview_empty"

    # Hard guard: only ever import files that live under the downloads mount.
    unsafe = [i.get("path", "") for i in preview
              if not str(i.get("path", "")).startswith(DOWNLOADS_PREFIX)]
    if unsafe:
        log.error("%s: REFUSING import of %s, preview returned %d path(s) outside %s, e.g. %s",
                  action.arr, action.title[:70], len(unsafe), DOWNLOADS_PREFIX, unsafe[0][:120])
        return False, "refused: preview path outside /downloads"

    # Name check (2026-11-30): only force a matched-by-ID import when the release
    # name contains the show's/movie's own title. Otherwise leave it for a human.
    if action.reason == "matched_by_id" and action.arr in ("sonarr", "radarr"):
        names = entity_names(config, api_key, action.arr, entity_id)
        if not names or not release_matches_entity(action.title, names):
            log.warning("%s: HOLD %s, release name doesn't contain %r (or an alias); left for manual import",
                        action.arr, action.title[:70], names[0] if names else entity_id)
            return False, "held: release name doesn't contain the title"

    # Episode-title check (2026-12-10): Pluto releases of No Reservations number S06 differently
    # from TVDB ("S06E04.Hudson.Valley" is TVDB S06E05). If the release names another episode
    # of the series and not the one it would be filed under, hold it for a human.
    if action.arr == "sonarr" and entity_id:
        targets = [e.get("title", "") for item in preview for e in item.get("episodes", [])]
        target_ids = {e.get("id") for item in preview for e in item.get("episodes", [])}
        all_eps = api_call(config["base"], api_key, f"/episode?seriesId={entity_id}") or []
        others = [e.get("title", "") for e in all_eps if isinstance(e, dict) and e.get("id") not in target_ids]
        series_title = (preview[0].get("series") or {}).get("title", "") if preview else ""
        clash = wrong_episode_title(action.title, targets, others, series_title)
        if targets and clash:
            log.warning("%s: HOLD %s, release names episode %r but would be filed as %r",
                        action.arr, action.title[:70], clash, targets[0])
            return False, f"held: release names a different episode ({clash})"

    files = []
    for item in preview:
        entry = {
            "path": item["path"],
            "quality": item["quality"],
            "languages": item.get("languages", [{"id": 1, "name": "English"}]),
            "downloadId": action.download_id,
            "id": item["id"],
            "indexerFlags": item.get("indexerFlags", 0),
        }

        if item.get("releaseGroup"):
            entry["releaseGroup"] = item["releaseGroup"]

        # Sonarr needs episodeIds and seriesId
        if action.arr == "sonarr":
            eps = item.get("episodes", [])
            if not eps:
                continue
            entry["seriesId"] = (item.get("series") or {}).get("id") or entity_id
            entry["seasonNumber"] = item.get("seasonNumber")
            entry["episodeIds"] = [e["id"] for e in eps]

        # Radarr needs movieId
        elif action.arr == "radarr":
            entry["movieId"] = entity_id or item.get("movie", {}).get("id")

        # Lidarr needs artistId, albumId, trackIds
        elif action.arr == "lidarr":
            entry["artistId"] = entity_id or item.get("artist", {}).get("id")
            album = item.get("album", {})
            if album:
                entry["albumId"] = album.get("id")
            tracks = item.get("tracks", [])
            if tracks:
                entry["trackIds"] = [t["id"] for t in tracks]
            entry["disableReleaseSwitching"] = True

        files.append(entry)

    if not files:
        return False, "preview has no episode/movie mapping"

    result = api_call(
        config["base"], api_key, "/command",
        method="POST",
        data={"name": "ManualImport", "importMode": config["import_mode"], "files": files},
    )
    ok = bool(result and result.get("id"))
    return ok, "" if ok else "ManualImport command rejected"


def host_path(container_path: str) -> str | None:
    """/downloads/... -> /mnt/downloads/... (None for anything else)."""
    if not container_path.startswith(DOWNLOADS_PREFIX):
        return None
    return os.path.join(DOWNLOADS_HOST, container_path[len(DOWNLOADS_PREFIX):])


def downloads_mount_healthy() -> bool:
    """If the NFS mount is down every download folder looks missing. Refuse then."""
    try:
        return os.path.isdir(DOWNLOADS_HOST) and any(os.scandir(DOWNLOADS_HOST))
    except OSError:
        return False


def job_dir(hp: str) -> str | None:
    """The download job's own folder: usenet/<job> (SAB) or torrents/complete/<job> (qBit).
    outputPath can be the job folder or a file inside it; both resolve to the same job dir."""
    rel = os.path.relpath(hp, DOWNLOADS_HOST).split(os.sep)
    depth = 3 if rel[0] == "torrents" and len(rel) > 1 and rel[1] in ("complete", "incomplete") else 2
    if rel[0] == ".." or len(rel) < depth:
        return None  # the client root itself, or outside the mount: never stale
    return os.path.join(DOWNLOADS_HOST, *rel[:depth])


def is_stale(action: ImportAction) -> bool:
    """The queue item's download job folder is gone from disk: nothing left to import."""
    hp = host_path(action.output_path)
    jd = job_dir(hp) if hp else None
    return bool(jd) and not os.path.exists(hp) and not os.path.exists(jd)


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
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def webhook_url() -> str | None:
    env = os.environ.get("SUPARR_DISCORD_WEBHOOK")
    if env is not None:
        return env or None
    try:
        with open(os.path.join(COMPOSE_DIR, ".env")) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return None
    for k in ("DISCORD_ALERTS_WEBHOOK_URL", "DISCORD_WEBHOOK_URL"):
        for line in lines:
            if line.startswith(k + "="):
                v = line.split("=", 1)[1].strip().strip("'\"")
                if v:
                    return v
    return None


def alert(lines: list[str]) -> None:
    if not lines:
        return
    msg = "\n".join(lines)
    log.warning("ALERT: %s", msg.replace("\n", " | "))
    url = webhook_url()
    if DRY_RUN or not url:
        return
    body = json.dumps({"username": "Auto-import", "content": msg[:1900]}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json",
                                     "User-Agent": "suparr-auto-import"}), timeout=20)
    except urllib.error.URLError as e:
        log.warning("Discord post failed: %s", e)


def execute_remove(config: dict, api_key: str, action: ImportAction,
                   delete_from_client: bool = False, blocklist: bool = False) -> bool:
    """Remove items from the queue."""
    result = api_call(
        config["base"], api_key, "/queue/bulk",
        method="DELETE",
        data={
            "ids": action.queue_ids,
            "removeFromClient": delete_from_client,
            "blocklist": blocklist,
            "skipRedownload": True,
        },
    )
    return result is not None


def main():
    log.info("Auto-import sweep starting%s", " (DRY RUN)" if DRY_RUN else "")

    total_actions = 0
    total_success = 0
    state = load_state()          # downloadId -> {n, title, arr, why, alerted}
    seen: set[str] = set()
    notes: list[str] = []
    mount_ok = downloads_mount_healthy()
    if not mount_ok:
        notes.append(f"🛑 auto-import: {DOWNLOADS_HOST} is missing or empty (NFS down?). "
                     f"Stale-entry cleanup skipped this sweep.")

    for arr_name, config in ARRS.items():
        api_key = get_api_key(arr_name)
        if not api_key:
            log.warning("%s: could not get API key, skipping", arr_name)
            continue

        actions = scan_queue(arr_name, config, api_key)
        if not actions:
            log.info("%s: queue clean", arr_name)
            continue

        log.info("%s: %d actions to take", arr_name, len(actions))

        for action in actions:
            total_actions += 1
            prefix = "[DRY RUN] " if DRY_RUN else ""

            if action.action == "import":
                log.info("%s%s: IMPORT %s (%s)", prefix, arr_name, action.title, action.reason)
                seen.add(action.download_id)
                if not DRY_RUN:
                    ok, why = execute_import(config, api_key, action)
                else:
                    ok, why = True, ""
                if ok:
                    total_success += 1
                    state.pop(action.download_id, None)
                    if not DRY_RUN:
                        log.info("  -> OK")
                elif why == "preview_empty" and mount_ok and is_stale(action):
                    # Download folder is gone (cleaned, or a duplicate's .N folder). Nothing
                    # can ever import: drop the queue entry only. Never removeFromClient
                    # (that deletes data) and never blocklist (the release wasn't bad).
                    ok_rm = execute_remove(config, api_key, action)
                    log.warning("  -> STALE (download folder gone: %s), removed from %s queue%s",
                                action.output_path[:100], arr_name, "" if ok_rm else " FAILED")
                    if ok_rm:
                        total_success += 1
                        state.pop(action.download_id, None)
                        notes.append(f"🧹 {arr_name}: dropped stale queue entry {action.title} "
                                     f"(download folder no longer exists; nothing deleted)")
                else:
                    # Leave it in the queue. A failed import is not proof the release is
                    # bad: from March to Nov 2026 a broken preview query sent ~5,000 good
                    # releases down a remove + blocklist path. queue-cleanup.sh or a human
                    # handles anything genuinely broken.
                    log.warning("  -> FAILED (%s), left in queue for manual review", why)
                    st = state.setdefault(action.download_id, {"n": 0, "alerted": False})
                    st.update(n=st["n"] + 1, title=action.title, arr=arr_name, why=why)
                    if st["n"] >= ALERT_AFTER_FAILS and not st["alerted"]:
                        st["alerted"] = True
                        notes.append(f"⚠️ {arr_name}: {action.title} has failed to import "
                                     f"{st['n']} sweeps in a row ({why}). Needs a look.")

            elif action.action == "remove":
                log.info("%s%s: REMOVE %s (%s)", prefix, arr_name, action.title, action.reason)
                if not DRY_RUN:
                    ok = execute_remove(config, api_key, action)
                    if ok:
                        total_success += 1
                    else:
                        log.warning("  -> FAILED")
                else:
                    total_success += 1

            elif action.action == "remove_and_delete":
                log.info("%s%s: REMOVE+DELETE %s (%s)", prefix, arr_name, action.title, action.reason)
                if not DRY_RUN:
                    ok = execute_remove(config, api_key, action, delete_from_client=True)
                    if ok:
                        total_success += 1
                    else:
                        log.warning("  -> FAILED")
                else:
                    total_success += 1

    log.info("Sweep complete: %d/%d actions succeeded", total_success, total_actions)
    if not DRY_RUN:
        # Forget downloads that left the queue (imported, removed by hand, etc.).
        save_state({k: v for k, v in state.items() if k in seen})
    if len(notes) > 15:
        notes = notes[:15] + [f"...and {len(notes) - 15} more, see /var/log/suparr-auto-import.log"]
    alert(notes)


if __name__ == "__main__":
    main()
