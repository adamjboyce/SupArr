#!/usr/bin/env bash
# =============================================================================
# Download Cleanup — removes stale completed AND incomplete downloads
# =============================================================================
# Completed downloads (NAS — /mnt/downloads/), via completed-cleanup.py:
#   - usenet/*              → deleted only when PROVEN imported (arr import
#   - torrents/complete/*     history by download id / source file, an
#                             identical-size library copy, or the recorded
#                             source release), 7+ days old, not still active
#                             in the client; plus junk with no media at all.
#                             Unproven entries are listed, never deleted.
#                             Torrents still in qBittorrent are removed through
#                             its API. (Until 2026-12-10 usenet pointed at a
#                             folder that never existed, and torrents were
#                             deleted by age with no import check.)
#
# Incomplete downloads:
#   - usenet-incomplete/*   → 48 hours (local disk). SABnzbd finishes or fails
#                             in hours; anything older is a dead partial.
#   - torrent stalled 7d+   → Removed via qBittorrent API (stalledDL/error
#                             state with zero progress for 7+ days = dead).
#
# Runs via cron daily at 4 AM.
# =============================================================================
set -uo pipefail

# Incomplete dirs live on INCOMPLETE_ROOT (fast local disk, kept off the
# arr-postgres disk); falls back to ${APPDATA}/downloads like the compose file.
COMPOSE_DIR="${COMPOSE_DIR:-/opt/suparr/machine2-arr}"
_envval() { grep "^$1=" "${COMPOSE_DIR}/.env" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d "'\""; }
_appdata="$(_envval APPDATA)"; _incroot="$(_envval INCOMPLETE_ROOT)"
USENET_INCOMPLETE="${_incroot:-${_appdata:-/opt/arr-stack}/downloads}/usenet-incomplete"
USENET_INCOMPLETE_AGE_HOURS=48
QBIT_STALLED_AGE_DAYS=7
QBIT_API="http://localhost:8080/api/v2"
LOG="/var/log/suparr-download-cleanup.log"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLEANUP_MAX_TB="${CLEANUP_MAX_TB:-1}"   # nightly cap per client; refuses bigger runs

# cron already appends stdout to $LOG; tee -a here as well wrote every line twice
log() { echo "[$(date "+%Y-%m-%d %H:%M:%S")] $1"; }

cleanup_completed() {
    local client="$1" label="$2" out rc
    out=$(CLEANUP_MAX_TB="$CLEANUP_MAX_TB" python3 "$SCRIPT_DIR/completed-cleanup.py" --client "$client" --apply --junk 2>&1); rc=$?
    echo "$out" | grep -E "imported |junk |abandoned-unpack|keep-unproven|deleted|REFUSING|missing or|could not|did not remove|Traceback|Error" \
        | sed 's/^[0-9-]* [0-9:]* //' | while IFS= read -r l; do log "$label: $l"; done
    [ "$rc" -ne 0 ] && log "WARN: completed-cleanup.py --client $client exited $rc"
}

cleanup_usenet_incomplete() {
    # Usenet incomplete downloads older than 48h are dead partials.
    # SABnzbd either completes or fails within hours. Anything lingering
    # is a failed download whose files were never cleaned up.
    if [ ! -d "$USENET_INCOMPLETE" ]; then
        log "WARN: $USENET_INCOMPLETE does not exist — skipping"
        return
    fi

    local before
    before=$(du -s "$USENET_INCOMPLETE" 2>/dev/null | awk '{print $1}')

    # Find directories older than threshold (each download is a directory)
    local deleted=0
    local age_minutes=$(( USENET_INCOMPLETE_AGE_HOURS * 60 ))
    while IFS= read -r -d '' dir; do
        rm -rf "$dir" 2>/dev/null && deleted=$((deleted + 1))
    done < <(find "$USENET_INCOMPLETE" -maxdepth 1 -mindepth 1 -type d -mmin +"$age_minutes" -print0 2>/dev/null)

    # Also clean stale files directly in the directory
    while IFS= read -r -d '' file; do
        rm -f "$file" 2>/dev/null && deleted=$((deleted + 1))
    done < <(find "$USENET_INCOMPLETE" -maxdepth 1 -mindepth 1 -type f -mmin +"$age_minutes" -print0 2>/dev/null)

    local after
    after=$(du -s "$USENET_INCOMPLETE" 2>/dev/null | awk '{print $1}')

    local freed_mb=$(( (before - after) / 1024 ))
    if [ "$deleted" -gt 0 ]; then
        log "Usenet-incomplete: removed $deleted items older than ${USENET_INCOMPLETE_AGE_HOURS}h (freed ~${freed_mb}MB)"
    else
        log "Usenet-incomplete: nothing to clean"
    fi
}

cleanup_stalled_torrents() {
    # Remove torrents stuck in stalledDL/error state for 7+ days via API.
    # These have no seeds and will never complete. Deletes files too.
    local response
    response=$(curl -sf "${QBIT_API}/torrents/info?filter=all" 2>/dev/null)
    if [ -z "$response" ]; then
        log "WARN: Could not reach qBittorrent API — skipping stalled cleanup"
        return
    fi

    local result
    result=$(echo "$response" | python3 -c "
import sys, json, time
t = json.load(sys.stdin)
now = time.time()
threshold = $QBIT_STALLED_AGE_DAYS * 86400
stalled = []
for x in t:
    if x['progress'] >= 1:
        continue
    if x['state'] in ('stalledDL', 'error', 'missingFiles'):
        age = now - x.get('added_on', now)
        if age >= threshold:
            stalled.append(x['hash'])
if stalled:
    print('|'.join(stalled))
    print(len(stalled), file=sys.stderr)
else:
    print('', file=sys.stderr)
" 2>/tmp/qbit_stalled_count.txt)

    local count
    count=$(cat /tmp/qbit_stalled_count.txt 2>/dev/null)

    if [ -n "$result" ]; then
        curl -sf -X POST "${QBIT_API}/torrents/delete" \
            -d "hashes=${result}&deleteFiles=true" > /dev/null 2>&1
        log "Stalled torrents: removed ${count} torrents stalled ${QBIT_STALLED_AGE_DAYS}+ days (with files)"
    else
        log "Stalled torrents: none found over ${QBIT_STALLED_AGE_DAYS}d threshold"
    fi
    rm -f /tmp/qbit_stalled_count.txt
}

log "=== Download cleanup started ==="
cleanup_completed torrents "Torrents-complete"
cleanup_completed usenet "Usenet-complete"
cleanup_usenet_incomplete
cleanup_stalled_torrents
log "=== Download cleanup complete ==="
