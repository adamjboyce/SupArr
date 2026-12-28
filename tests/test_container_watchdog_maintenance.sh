#!/usr/bin/env bash
# Tests for the container-watchdog maintenance switch, against a stub `docker`.
# Run: bash tests/test_container_watchdog_maintenance.sh
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WD="$ROOT/scripts/container-watchdog.sh"; MT="$ROOT/scripts/suparr-maintenance.sh"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/compose"
cat > "$T/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "$STATE/calls"
if [ "$1 $2" = "compose ps" ]; then
  if [ -f "$STATE/up_done" ]; then echo "fake-svc running"; else echo "fake-svc exited"; fi
elif [ "$1 $2" = "compose up" ]; then touch "$STATE/up_done"; echo "Container fake-svc Started"; fi
STUB
printf '#!/bin/sh\nexit 0\n' > "$T/bin/sleep"
chmod +x "$T/bin/docker" "$T/bin/sleep"
export PATH="$T/bin:$PATH" COMPOSE_DIR="$T/compose" STATE="$T" SUPARR_MAINTENANCE_FLAG="$T/flag"
fails=0; pass(){ echo "PASS $1"; }; fail(){ echo "FAIL $1"; fails=$((fails+1)); }
reset(){ rm -f "$T/calls" "$T/up_done" "$T/flag"; }
ups(){ grep -c "^compose up" "$T/calls" 2>/dev/null || true; }

reset; out=$(bash "$WD" --quiet 2>&1); rc=$?
[ "$(ups)" = 1 ] && [ $rc = 0 ] && pass "no flag: recovers (compose up once)" || fail "no flag: ups=$(ups) rc=$rc $out"

reset; bash "$MT" on 30 test migration >/dev/null; out=$(bash "$WD" --quiet 2>&1); rc=$?
[ "$(ups)" = 0 ] && [ $rc = 0 ] && echo "$out" | grep -q "Maintenance mode until.*test migration.*Down: fake-svc" \
  && pass "valid flag: skips recovery, reports down + reason" || fail "valid flag: ups=$(ups) rc=$rc $out"
[ -f "$T/flag" ] && pass "valid flag: left in place" || fail "valid flag removed"

reset; printf '%s\nold job\n' "$(( $(date +%s) - 60 ))" > "$T/flag"; out=$(bash "$WD" --quiet 2>&1)
[ "$(ups)" = 1 ] && [ ! -f "$T/flag" ] && echo "$out" | grep -q "expired or invalid (old job)" \
  && pass "expired flag: cleared, recovery runs" || fail "expired flag: ups=$(ups) $out"

reset; printf 'garbage\n' > "$T/flag"; out=$(bash "$WD" --quiet 2>&1)
[ "$(ups)" = 1 ] && [ ! -f "$T/flag" ] && pass "garbled flag: cleared, recovery runs" || fail "garbled flag: ups=$(ups) $out"

reset; bash "$MT" on 2000 x >/dev/null 2>&1; rc=$?; [ $rc = 2 ] && [ ! -f "$T/flag" ] && pass "helper rejects >1440 min" || fail "helper max rc=$rc"
reset; bash "$MT" on 0 x >/dev/null 2>&1; rc=$?; [ $rc = 2 ] && pass "helper rejects 0 min" || fail "helper 0 rc=$rc"
reset; bash "$MT" on >/dev/null; s=$(bash "$MT" status); exp=$(head -1 "$T/flag"); d=$(( exp - $(date +%s) ))
[ $d -gt 7100 ] && [ $d -le 7200 ] && echo "$s" | grep -q "ON until" && pass "helper default 120 min + status ON" || fail "helper default d=$d $s"
bash "$MT" off >/dev/null; [ "$(bash "$MT" status)" = "maintenance OFF" ] && [ ! -f "$T/flag" ] && pass "helper off" || fail "helper off"

echo; [ $fails = 0 ] && echo "ALL PASS" || { echo "$fails FAILED"; exit 1; }
