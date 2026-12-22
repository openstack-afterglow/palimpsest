#!/bin/bash
# Replaces reuse_chain.sh after reuse-pilot failed: the guest check summed a 200 MiB model through one int64 copy (1.6 GB) and was OOM-killed on 2 GiB.
# Cause known, nothing to diagnose: delete that pilot's own volumes/snapshots, then pilot2 -> 5 repetitions -> cold10b.
cd "$(dirname "$0")"; export OS_CLIENT_CONFIG_FILE=$HOME/code/palimpsest/clouds.yaml OS_CLOUD=openstack
PY=$HOME/code/palimpsest/.venv/bin/python; O=$HOME/.local/share/palimpsest-supp/venv/bin/openstack; M=bs-4b88cefa1915-
log() { echo "$(date '+%F %T') $*" >> reuse_chain.log; }
sweep() {  # clones first, then snapshots, then their source volumes; only names starting with this pilot's marker
  L=$($O volume list --status available -f value -c ID -c Name) || return 1
  echo "$L" | grep " $M" | while read id n; do $O volume delete "$id" && log "delete requested $n"; done; sleep 45
  S=$($O volume snapshot list -f value -c ID -c Name) || return 1
  echo "$S" | grep " $M" | while read id n; do $O volume snapshot delete "$id" && log "delete requested $n"; done; sleep 45
}
for i in 1 2 3 4; do sweep; L=$($O volume list -f value -c Name) && S=$($O volume snapshot list -f value -c Name) && ! printf '%s\n%s\n' "$L" "$S" | grep -q "^$M" && { log "pilot leftovers: 0"; break; }; done
log "start reuse-pilot2"; "$PY" -u reuse.py run reuse-pilot2 1 5 > reuse-pilot2.out 2>&1; log "end reuse-pilot2 rc=$?"
if "$PY" - <<'P'
import json, sys
R = [json.loads(x) for x in open("reuse-pilot2/ledger.jsonl")]
A = [r for r in R if r["event"] == "arm_result"]
sys.exit(0 if len(A) == 3 and not any(r["failed"] for r in A) else 1)
P
then log "start reuse5"; "$PY" -u reuse.py run reuse5 5 16 > reuse5.out 2>&1; log "REUSE-END rc=$?"
else log "REUSE-END pilot2 failed, campaign not started"; fi
sleep 60
log "start cold10b"; "$PY" -u cold.py run cold10b 10 4 12 layer,golden,docker-layer 4 > cold10b.out 2>&1; log "COLD10B-END rc=$?"
