#!/bin/bash
# tdarr-cache-guard.sh: keep Tdarr's transcode cache from eating its disk.
#
# Tdarr normally cleans its own work dirs, but aborted or crashed jobs leave
# tdarr-workDir* folders behind. The cache usually shares the root filesystem
# (${APPDATA}/tdarr/transcode_cache, mounted as /temp), so a runaway cache can
# take the whole box down.
#
# Trims the OLDEST work dirs while either limit is exceeded:
#   - cache larger than TDARR_CACHE_MAX_GB (default 150)
#   - free space on the cache filesystem below TDARR_CACHE_MIN_FREE_GB (default 50)
# The 2 newest work dirs are never touched (they may belong to running jobs).
#
# Env:
#   TDARR_CACHE_DIR          default /opt/media-stack/tdarr/transcode_cache
#   TDARR_CACHE_MAX_GB       default 150
#   TDARR_CACHE_MIN_FREE_GB  default 50
#   TDARR_CACHE_KEEP         newest dirs to always keep, default 2
#   DRY_RUN=1                log what would be deleted, delete nothing
#
# Installed by init-machine1-plex.sh (root cron, every 15 min).

set -u

CACHE_DIR="${TDARR_CACHE_DIR:-/opt/media-stack/tdarr/transcode_cache}"
MAX_GB="${TDARR_CACHE_MAX_GB:-150}"
MIN_FREE_GB="${TDARR_CACHE_MIN_FREE_GB:-50}"
KEEP="${TDARR_CACHE_KEEP:-2}"
DRY_RUN="${DRY_RUN:-0}"

log() { echo "[$(date '+%F %T')] [tdarr-cache-guard] $*"; }

# Resolve symlinks so du/df measure the real location.
[ -d "$CACHE_DIR" ] || exit 0
CACHE_DIR="$(readlink -f "$CACHE_DIR")"

MAX_KB=$((MAX_GB * 1024 * 1024))
MIN_FREE_KB=$((MIN_FREE_GB * 1024 * 1024))

cache_kb() { du -sk "$CACHE_DIR" 2>/dev/null | awk '{print $1+0}'; }
free_kb()  { df -Pk "$CACHE_DIR" 2>/dev/null | awk 'NR==2 {print $4+0}'; }
gb()       { awk -v k="$1" 'BEGIN {printf "%.1f", k/1048576}'; }

over_limit() {
    local c f
    c=$(cache_kb); f=$(free_kb)
    [ -n "$c" ] && [ -n "$f" ] || return 1
    [ "$c" -gt "$MAX_KB" ] || [ "$f" -lt "$MIN_FREE_KB" ]
}

over_limit || exit 0

log "over limit: cache=$(gb "$(cache_kb)")GB (max ${MAX_GB}GB), free=$(gb "$(free_kb)")GB (min ${MIN_FREE_GB}GB). Trimming oldest work dirs, keeping newest ${KEEP}."

# Oldest first (ls -dtr), minus the newest $KEEP.
mapfile -t CANDIDATES < <(ls -dtr "$CACHE_DIR"/tdarr-workDir* 2>/dev/null | head -n -"$KEEP")

if [ "${#CANDIDATES[@]}" -eq 0 ]; then
    log "nothing eligible to trim (only ${KEEP} or fewer work dirs). Still over limit."
    exit 1
fi

for dir in "${CANDIDATES[@]}"; do
    if [ "$DRY_RUN" = "1" ]; then
        log "DRY_RUN would delete $dir"
        continue
    fi
    rm -rf -- "$dir"
    log "deleted $dir"
    if ! over_limit; then
        log "back under limits: cache=$(gb "$(cache_kb)")GB, free=$(gb "$(free_kb)")GB"
        exit 0
    fi
done

[ "$DRY_RUN" = "1" ] && exit 0
log "trimmed all eligible dirs, still over limit: cache=$(gb "$(cache_kb)")GB, free=$(gb "$(free_kb)")GB"
exit 1
