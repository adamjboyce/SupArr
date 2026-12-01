#!/usr/bin/env bash
# =============================================================================
# Config Backup — tar+gzip APPDATA (+ optional Postgres dump), rotation,
# Discord alert on failure, freshness marker for external watchdogs.
# =============================================================================
# Runs inside an Alpine container with GNU tar (not busybox — busybox tar lacks
# --one-file-system and silently failed every run from 2026-03 to 2026-12).
#
# Env:
#   APPDATA                 dir to archive (mounted read-only)       [/data]
#   BACKUP_DIR              where archives land (ideally a NAS mount) [/backups]
#   BACKUP_EXCLUDE_FILE     tar exclude patterns, one per line, relative to
#                           APPDATA's parent (e.g. "data/plex/.../Cache")  [unset]
#   BACKUP_RETENTION_DAYS   delete archives older than this            [28]
#   BACKUP_INTERVAL         seconds between runs                       [604800]
#   PG_HOST / PG_USER / PGPASSWORD   if PG_HOST is set, pg_dumpall to
#                           ${MACHINE_NAME}-postgres-<ts>.sql.gz alongside the tar
#   MACHINE_NAME, DISCORD_ALERTS_WEBHOOK_URL / DISCORD_WEBHOOK_URL
#
# Writes ${BACKUP_DIR}/last-success.json after every fully successful run.
# =============================================================================
set -uo pipefail

BACKUP_DIR="${BACKUP_DIR:-/backups}"
APPDATA="${APPDATA:-/data}"
BACKUP_EXCLUDE_FILE="${BACKUP_EXCLUDE_FILE:-}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-28}"
BACKUP_INTERVAL="${BACKUP_INTERVAL:-604800}"  # 7 days in seconds
DISCORD_WEBHOOK_URL="${DISCORD_ALERTS_WEBHOOK_URL:-${DISCORD_WEBHOOK_URL:-}}"
MACHINE_NAME="${MACHINE_NAME:-unknown}"
PG_HOST="${PG_HOST:-}"
PG_USER="${PG_USER:-postgres}"

log()  { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [OK] $1"; }
warn() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [!!] $1"; }

notify_discord() {
    local message="$1"
    if [ -z "$DISCORD_WEBHOOK_URL" ]; then return; fi
    local payload
    payload=$(jq -n --arg c "$message" --arg u "Backup Bot" \
        '{username: $u, content: $c}')
    curl -sf -m 15 -X POST "$DISCORD_WEBHOOK_URL" \
        -H "Content-Type: application/json" \
        -d "$payload" > /dev/null 2>&1 || warn "Discord notification failed to send"
}

fail() {
    warn "Backup failed: $1"
    notify_discord "🔴 **${MACHINE_NAME}** — config backup FAILED: $1"
    return 1
}

run_backup() {
    local ts tar_file tmp errf rc size
    ts=$(date +%Y%m%d-%H%M%S)
    tar_file="${BACKUP_DIR}/${MACHINE_NAME}-config-${ts}.tar.gz"
    tmp="${tar_file}.partial"
    errf=$(mktemp)

    mkdir -p "$BACKUP_DIR" || { fail "cannot create ${BACKUP_DIR}"; return 1; }
    if ! tar --version 2>/dev/null | grep -q "GNU tar"; then
        fail "GNU tar not installed in container (busybox tar is not supported)"; return 1
    fi

    local excl=()
    if [ -n "$BACKUP_EXCLUDE_FILE" ]; then
        [ -r "$BACKUP_EXCLUDE_FILE" ] || { fail "exclude file ${BACKUP_EXCLUDE_FILE} not readable"; return 1; }
        excl=(--exclude-from="$BACKUP_EXCLUDE_FILE")
    fi

    log "Starting backup of ${APPDATA} → ${tar_file}"
    tar -czf "$tmp" --one-file-system --warning=no-file-changed --warning=no-file-removed \
        "${excl[@]}" -C "$(dirname "$APPDATA")" "$(basename "$APPDATA")" 2>"$errf"
    rc=$?
    # GNU tar: 0 = ok, 1 = some files changed while reading (live app data; acceptable), 2 = fatal
    if [ "$rc" -gt 1 ]; then
        local why; why=$(grep -v "^tar: Removing" "$errf" | tail -3 | tr '\n' ' ')
        rm -f "$tmp" "$errf"
        fail "tar exit ${rc}: ${why:-no detail}"; return 1
    fi
    rm -f "$errf"
    mv "$tmp" "$tar_file"
    size=$(du -sh "$tar_file" | cut -f1)
    log "Config archive complete: ${tar_file} (${size}, tar rc=${rc})"

    local pg_file=""
    if [ -n "$PG_HOST" ]; then
        pg_file="${BACKUP_DIR}/${MACHINE_NAME}-postgres-${ts}.sql.gz"
        log "Dumping Postgres on ${PG_HOST} as ${PG_USER}..."
        if pg_dumpall -h "$PG_HOST" -U "$PG_USER" 2>/tmp/pgerr | gzip > "${pg_file}.partial"; then
            mv "${pg_file}.partial" "$pg_file"
            log "Postgres dump complete: ${pg_file} ($(du -sh "$pg_file" | cut -f1))"
        else
            rm -f "${pg_file}.partial"
            fail "pg_dumpall failed: $(tail -2 /tmp/pgerr | tr '\n' ' ')"; return 1
        fi
    fi

    jq -n --arg ts "$(date -Iseconds)" --arg tar "$(basename "$tar_file")" \
        --arg size "$size" --arg pg "$(basename "${pg_file:-none}")" \
        '{timestamp: $ts, archive: $tar, size: $size, postgres: $pg}' \
        > "${BACKUP_DIR}/last-success.json"
    return 0
}

rotate() {
    # Runs after every attempt, success or not — a failing job must not pile up old files.
    find "$BACKUP_DIR" -maxdepth 1 \( -name "${MACHINE_NAME}-config-*.tar.gz" -o -name "${MACHINE_NAME}-postgres-*.sql.gz" \) \
        -mtime "+${BACKUP_RETENTION_DAYS}" -delete 2>/dev/null || true
    find "$BACKUP_DIR" -maxdepth 1 -name "${MACHINE_NAME}-*.partial" -mmin +720 -delete 2>/dev/null || true
    log "Rotation: removed archives older than ${BACKUP_RETENTION_DAYS} days"
}

log "Backup service started for ${MACHINE_NAME}"
log "Backup dir: ${BACKUP_DIR} | Retention: ${BACKUP_RETENTION_DAYS} days | Interval: ${BACKUP_INTERVAL}s | Postgres: ${PG_HOST:-off}"
while true; do
    run_backup || true
    rotate
    sleep "$BACKUP_INTERVAL"
done
