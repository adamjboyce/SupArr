#!/usr/bin/env bash
# =============================================================================
# Container Watchdog — detect and recover dead containers after updates
# =============================================================================
# Runs on the host via cron (not inside a container). Checks all compose
# services for exited containers and brings them back with `docker compose up`.
# Alerts Discord on recovery or persistent failure.
#
# Install (run once):
#   crontab -e
#   # Run 15 min after Watchtower (5:00am), then every 30 min as safety net
#   15 5 * * * /opt/suparr/scripts/container-watchdog.sh
#   */30 * * * * /opt/suparr/scripts/container-watchdog.sh --quiet
#
# The --quiet flag suppresses Discord alerts for routine "all healthy" checks.
# Only the 5:15am post-Watchtower run sends recovery alerts.
#
# Maintenance: `suparr-maintenance.sh on [minutes] [reason]` makes this script
# report but not recover until the flag expires (default 2 h) or `... off`.
# =============================================================================
set -euo pipefail

COMPOSE_DIR="${COMPOSE_DIR:-/opt/suparr/machine2-arr}"
DISCORD_WEBHOOK_URL="${DISCORD_ALERTS_WEBHOOK_URL:-}"
QUIET=false

# Load .env for Discord webhook if not set: alerts webhook first, fall back to content webhook
if [ -z "$DISCORD_WEBHOOK_URL" ] && [ -f "${COMPOSE_DIR}/.env" ]; then
    DISCORD_WEBHOOK_URL=$(grep '^DISCORD_ALERTS_WEBHOOK_URL=' "${COMPOSE_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d "'" | tr -d '"' || true)
fi
if [ -z "$DISCORD_WEBHOOK_URL" ] && [ -f "${COMPOSE_DIR}/.env" ]; then
    DISCORD_WEBHOOK_URL=$(grep '^DISCORD_WEBHOOK_URL=' "${COMPOSE_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d "'" | tr -d '"' || true)
fi

for arg in "$@"; do
    case "$arg" in
        --quiet) QUIET=true ;;
    esac
done

log()  { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [watchdog] $1"; }
warn() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [watchdog] [!!] $1"; }

notify_discord() {
    local message="$1"
    if [ -z "$DISCORD_WEBHOOK_URL" ]; then return; fi
    local payload
    payload=$(jq -n --arg c "$message" --arg u "Container Watchdog" \
        '{username: $u, content: $c}')
    curl -sf -X POST "$DISCORD_WEBHOOK_URL" \
        -H "Content-Type: application/json" \
        -d "$payload" > /dev/null 2>&1 || true
}

cd "$COMPOSE_DIR"

# Maintenance switch (scripts/suparr-maintenance.sh). While the flag is valid,
# report what's down but recover nothing. An expired or garbled flag is cleared
# and alerted, so a forgotten flag can't disable recovery for good.
MAINT_FLAG="${SUPARR_MAINTENANCE_FLAG:-/var/lib/suparr/maintenance}"
if [ -f "$MAINT_FLAG" ]; then
    maint_exp=$(head -1 "$MAINT_FLAG" 2>/dev/null || true)
    maint_reason=$(sed -n 2p "$MAINT_FLAG" 2>/dev/null || true)
    if [[ "$maint_exp" =~ ^[0-9]+$ ]] && [ "$maint_exp" -gt "$(date +%s)" ]; then
        down=$(docker compose ps -a --format '{{.Name}} {{.State}}' 2>/dev/null | awk '$2=="exited"||$2=="dead"{print $1}' | tr '\n' ' ')
        log "Maintenance mode until $(date -d @"$maint_exp" '+%F %T') (${maint_reason:-no reason}): skipping recovery. Down: ${down:-none}"
        exit 0
    fi
    rm -f "$MAINT_FLAG"
    warn "Maintenance flag expired or invalid (${maint_reason:-no reason}); cleared, resuming normal recovery"
    notify_discord "**Container Watchdog** — maintenance flag expired (${maint_reason:-no reason}) and was cleared; normal recovery resumed. If maintenance is still running, re-enable it with suparr-maintenance.sh on."
fi

# Get all compose service containers and their states
exited_containers=()
while IFS= read -r line; do
    name=$(echo "$line" | awk '{print $1}')
    state=$(echo "$line" | awk '{print $2}')
    if [ "$state" = "exited" ] || [ "$state" = "dead" ]; then
        exited_containers+=("$name")
    fi
done < <(docker compose ps -a --format '{{.Name}} {{.State}}' 2>/dev/null)

if [ ${#exited_containers[@]} -eq 0 ]; then
    if [ "$QUIET" = false ]; then
        log "All containers healthy"
    fi
    exit 0
fi

# Found dead containers — attempt recovery
warn "Found ${#exited_containers[@]} dead container(s): ${exited_containers[*]}"

# Use docker compose up to recreate properly (handles network_mode deps)
log "Running docker compose up -d..."
compose_output=$(docker compose up -d 2>&1) || true
log "$compose_output"

# Wait for health checks
sleep 15

# Verify recovery
still_dead=()
while IFS= read -r line; do
    name=$(echo "$line" | awk '{print $1}')
    state=$(echo "$line" | awk '{print $2}')
    if [ "$state" = "exited" ] || [ "$state" = "dead" ]; then
        still_dead+=("$name")
    fi
done < <(docker compose ps -a --format '{{.Name}} {{.State}}' 2>/dev/null)

# Report results
recovered=()
for container in "${exited_containers[@]}"; do
    found_dead=false
    for dead in "${still_dead[@]+"${still_dead[@]}"}"; do
        if [ "$container" = "$dead" ]; then
            found_dead=true
            break
        fi
    done
    if [ "$found_dead" = false ]; then
        recovered+=("$container")
    fi
done

if [ ${#recovered[@]} -gt 0 ]; then
    log "Recovered: ${recovered[*]}"
    # Auto-recovery succeeded — logged, not sent to Discord. Only unrecovered failures alert.
fi

if [ ${#still_dead[@]} -gt 0 ]; then
    warn "STILL DEAD: ${still_dead[*]}"
    notify_discord "**Container Watchdog — ALERT** — Failed to recover: ${still_dead[*]}. Manual intervention required."
    exit 1
fi

log "All containers recovered successfully"
