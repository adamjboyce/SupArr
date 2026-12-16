#!/usr/bin/env bash
# =============================================================================
# Docker Boot Recovery — recovers from a boot-time NFS-mount dependency race
# =============================================================================
# Root cause (found 2026-07-22, Spyglass): docker.service has
# RequiresMountsFor=/mnt/media. That mount is autofs (x-systemd.automount),
# triggered on first access. On some boots, network-online.target is
# satisfied before DHCP actually completes (classic ifupdown/dhclient false
# signal — networking.service reports "done" once it launches dhclient in
# the background, not once a lease is acquired). If the automount's first
# trigger lands in that window, `mount.nfs` fails instantly with "Network
# is unreachable" (exit 32) — not a timeout, so x-systemd.mount-timeout=120
# doesn't help. Once that .mount unit is marked failed, systemd does NOT
# retry it, and docker.service's start job fails as a dependency failure —
# permanently, for the rest of that boot, even though the network and NFS
# share are both fine seconds later. Confirmed: Docker sat down 4+ hours on
# Spyglass until manually restarted.
#
# This is a safety net, not a fix for the underlying race (touching
# ifupdown/network-online.target timing on a live production box is a
# bigger, riskier change than warranted for a boot-order race). Runs once,
# ~2 minutes after boot (via docker-boot-recovery.timer) — by then DHCP and
# NFS are reliably ready, so a fresh `systemctl start docker` succeeds.
#
# On Privateer, suparr-startup.service (tiered-startup.sh) also has
# Requires=docker.service and fails the same way at the same moment. If we
# had to recover docker.service here, re-trigger it too — otherwise Docker
# dumps all "restart: unless-stopped" containers up simultaneously instead
# of the intended staggered tiers.
# =============================================================================
set -uo pipefail

LOG="/var/log/docker-boot-recovery.log"
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG"; }

# Resolve Discord alerts webhook: check whichever compose dir exists on this host
WEBHOOK=""
for ENV_DIR in /opt/suparr/machine1-plex /opt/suparr/machine2-arr; do
    [ -f "${ENV_DIR}/.env" ] || continue
    WEBHOOK=$(grep '^DISCORD_ALERTS_WEBHOOK_URL=' "${ENV_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d "'" | tr -d '"')
    [ -z "$WEBHOOK" ] && WEBHOOK=$(grep '^DISCORD_WEBHOOK_URL=' "${ENV_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d "'" | tr -d '"')
    [ -n "$WEBHOOK" ] && break
done

notify() {
    [ -z "$WEBHOOK" ] && return
    local payload
    payload=$(jq -n --arg c "$1" --arg u "Docker Boot Recovery" '{username: $u, content: $c}') 2>/dev/null || return
    curl -sf -X POST "$WEBHOOK" -H "Content-Type: application/json" -d "$payload" > /dev/null 2>&1 || true
}

if systemctl is-active --quiet docker; then
    log "Docker already active — no recovery needed"
    exit 0
fi

log "Docker not active at boot+120s — attempting recovery"
notify "**$(hostname)**: Docker failed to start at boot (NFS mount dependency race) — attempting auto-recovery."

if ! systemctl start docker; then
    log "systemctl start docker FAILED"
    notify "**$(hostname) — ALERT**: Docker auto-recovery FAILED (systemctl start docker did not succeed). Manual intervention required."
    exit 1
fi

sleep 5
if ! systemctl is-active --quiet docker; then
    log "docker.service still not active after start attempt"
    notify "**$(hostname) — ALERT**: Docker auto-recovery FAILED (service not active after start). Manual intervention required."
    exit 1
fi

log "Docker recovered successfully"

# Privateer-only: re-trigger the tiered startup orchestrator, since it also
# failed (Requires=docker.service) and won't fire again on its own.
if [ -f /etc/systemd/system/suparr-startup.service ]; then
    log "Re-triggering suparr-startup.service (tiered container bring-up)"
    systemctl start suparr-startup.service || log "WARNING: suparr-startup.service restart failed — containers may need manual bring-up"
fi

# Every other enabled service that depends on docker.service failed with
# result 'dependency' at the same moment, and Restart=always does not cover
# dependency failures, so they stay dead for the rest of the boot. Found
# 2026-12-16: Spyglass filemonitor.service (Stash scan trigger) sat dead from
# the 12-12 reboot, so 4 days of imports never reached Stash. Privateer has
# audio-health-worker, sab-connection-monitor and sab-failure-watchdog in the
# same position. Start whatever is enabled but not active.
restarted=()
while read -r u; do
    [ "$u" = docker.service ] || [ "$u" = suparr-startup.service ] && continue
    [ "$(systemctl is-enabled "$u" 2>/dev/null)" = enabled ] || continue
    systemctl is-active --quiet "$u" && continue
    if systemctl start "$u"; then
        restarted+=("$u"); log "Restarted dependent $u"
    else
        log "WARNING: could not start dependent $u"
        notify "**$(hostname) — ALERT**: $u did not start after Docker recovery. Manual check needed."
    fi
done < <(systemctl list-dependencies --reverse --plain docker.service --no-pager | sed 's/^[^a-zA-Z0-9]*//' | grep '\.service$')

notify "**$(hostname)**: Docker auto-recovered after boot-time failure. Containers should be coming back up now.${restarted[*]:+ Also restarted: ${restarted[*]}.}"
exit 0
