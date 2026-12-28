#!/usr/bin/env bash
# =============================================================================
# suparr-maintenance.sh — pause container-watchdog recovery during maintenance
# =============================================================================
# container-watchdog.sh (cron :00/:30) restarts any stopped compose container.
# That breaks maintenance that stops containers on purpose (2026-12-28: it
# restarted SABnzbd mid-migration). This sets a flag the watchdog honours.
#
#   suparr-maintenance.sh on [minutes] [reason...]   default 120, max 1440
#   suparr-maintenance.sh off
#   suparr-maintenance.sh status
#
# The flag always expires: a forgotten flag can't disable recovery forever.
# Flag file: ${SUPARR_MAINTENANCE_FLAG:-/var/lib/suparr/maintenance}
#   line 1: expiry (epoch seconds), line 2: reason
# =============================================================================
set -euo pipefail
FLAG="${SUPARR_MAINTENANCE_FLAG:-/var/lib/suparr/maintenance}"
MAX_MIN=1440

case "${1:-status}" in
  on)
    min="${2:-120}"
    [[ "$min" =~ ^[0-9]+$ ]] && [ "$min" -ge 1 ] || { echo "minutes must be a positive integer" >&2; exit 2; }
    [ "$min" -le "$MAX_MIN" ] || { echo "max is $MAX_MIN minutes" >&2; exit 2; }
    shift; shift 2>/dev/null || true
    reason="${*:-unspecified}"
    mkdir -p "$(dirname "$FLAG")"
    printf '%s\n%s\n' "$(( $(date +%s) + min * 60 ))" "$reason" > "$FLAG.tmp" && mv "$FLAG.tmp" "$FLAG"
    echo "maintenance ON for ${min} min (until $(date -d @"$(head -1 "$FLAG")" '+%F %T')): $reason"
    ;;
  off)
    rm -f "$FLAG"; echo "maintenance OFF"
    ;;
  status)
    if [ -f "$FLAG" ]; then
      exp=$(head -1 "$FLAG"); now=$(date +%s)
      if [[ "$exp" =~ ^[0-9]+$ ]] && [ "$exp" -gt "$now" ]; then
        echo "maintenance ON until $(date -d @"$exp" '+%F %T') ($(( (exp - now + 59) / 60 )) min left): $(sed -n 2p "$FLAG")"
      else
        echo "maintenance flag present but EXPIRED/invalid (watchdog will clear it): $FLAG"
      fi
    else
      echo "maintenance OFF"
    fi
    ;;
  *) echo "usage: $0 on [minutes] [reason] | off | status" >&2; exit 2 ;;
esac
