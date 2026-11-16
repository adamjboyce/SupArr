#!/usr/bin/env bash
# =============================================================================
# Queue Cleanup — removes stale/rejected items from *arr queues
# =============================================================================
# Per-item action, by rejection reason:
#   - Numbering mismatch ("was unexpected considering", "was not found in the
#     grabbed release"): remove + BLOCKLIST, keep files in the download client.
#     Without the blocklist, missing-search re-grabs the exact same release and
#     it loops forever (Family Guy S11: 43 daily re-grabs, 2026-11-16). Files are
#     kept because the content is usually fine, just numbered differently —
#     salvageable by a manual import mapped by episode title.
#   - Not an upgrade / no eligible files: remove + blocklist + delete from client.
#     The download is useless either way.
#   - Path not accessible: LEFT IN QUEUE, logged. Usually a transient NFS issue;
#     blocklisting would throw away good releases.
#   - "Automatic import is not possible" (matched by ID): left for auto-import.py.
# Every action is logged with title and reason.
#
# Usage: queue-cleanup.sh [--dry-run]
# Runs via cron. Covers Sonarr and Radarr.
# =============================================================================
set -uo pipefail

DRY_RUN=false
[ "${1:-}" = "--dry-run" ] && DRY_RUN=true

log() { echo "[$(date "+%Y-%m-%d %H:%M:%S")] $1"; }

get_api_key() {
    local container="$1"
    docker exec "$container" cat /config/config.xml 2>/dev/null | grep -oP '(?<=<ApiKey>)[^<]+'
}

cleanup_arr() {
    local NAME="$1" PORT="$2" CONTAINER="$3" UNKNOWN_PARAM="$4"
    local APIKEY
    APIKEY=$(get_api_key "$CONTAINER")
    if [ -z "$APIKEY" ]; then
        log "WARN: Could not get $NAME API key"
        return
    fi

    local result
    result=$(curl -sf "http://localhost:${PORT}/api/v3/queue?pageSize=1000&${UNKNOWN_PARAM}=true" \
        -H "X-Api-Key: ${APIKEY}" 2>/dev/null)

    if [ -z "$result" ]; then
        log "WARN: Could not fetch $NAME queue"
        return
    fi

    # One line per actionable item: <id>\t<removeFromClient>\t<reason>\t<title>
    local plan
    plan=$(echo "$result" | python3 -c '
import sys, json
RULES = [
    # (keyword, action, reason)
    ("was unexpected considering",             "keep",   "numbering_mismatch"),
    ("was not found in the grabbed release",   "keep",   "numbering_mismatch"),
    ("Not a quality revision upgrade",         "delete", "not_upgrade"),
    ("Not an upgrade for existing",            "delete", "not_upgrade"),
    ("No files found are eligible for import", "delete", "no_files"),
    ("path does not exist or is not accessible", "skip", "path_unavailable"),
]
d = json.load(sys.stdin)
for r in d.get("records", []):
    msgs = [m for sm in r.get("statusMessages", []) for m in sm.get("messages", [])]
    for kw, action, reason in RULES:
        if any(kw in m for m in msgs):
            rid, title = r["id"], r.get("title", "?").replace("\t", " ")[:100]
            print(f"{rid}\t{action}\t{reason}\t{title}")
            break
' 2>/dev/null)

    if [ -z "$plan" ]; then
        log "$NAME: queue clean"
        return
    fi

    local removed=0 skipped=0 failed=0
    while IFS=$'\t' read -r id action reason title; do
        if [ "$action" = "skip" ]; then
            log "$NAME: LEAVE [$reason] $title"
            skipped=$((skipped + 1))
            continue
        fi
        local from_client=false
        [ "$action" = "delete" ] && from_client=true
        if $DRY_RUN; then
            log "$NAME: DRY-RUN would blocklist [$reason] removeFromClient=$from_client $title"
            continue
        fi
        if curl -sf -X DELETE \
            "http://localhost:${PORT}/api/v3/queue/${id}?removeFromClient=${from_client}&blocklist=true&skipRedownload=false" \
            -H "X-Api-Key: ${APIKEY}" > /dev/null 2>&1; then
            log "$NAME: BLOCKLIST [$reason] removeFromClient=$from_client $title"
            removed=$((removed + 1))
        else
            log "$NAME: FAILED to remove [$reason] $title"
            failed=$((failed + 1))
        fi
    done <<< "$plan"
    log "$NAME: blocklisted ${removed}, left ${skipped}, failed ${failed}"
}

log "=== Queue cleanup started$($DRY_RUN && echo " (DRY RUN)") ==="
cleanup_arr "Sonarr" 8989 "sonarr" "includeUnknownSeriesItems"
cleanup_arr "Radarr" 7878 "radarr" "includeUnknownMovieItems"
log "=== Queue cleanup complete ==="
