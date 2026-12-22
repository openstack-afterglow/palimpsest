#!/bin/bash
# After rounds10b: one pilot repetition of reuse.py, then 5 repetitions if the pilot passed, then the missing cold repetitions (4..9).
cd "$(dirname "$0")"; export OS_CLIENT_CONFIG_FILE=$HOME/code/palimpsest/clouds.yaml
PY=$HOME/code/palimpsest/.venv/bin/python
log() { echo "$(date '+%F %T') $*" >> reuse_chain.log; }
log "waiting for ROUNDS-END"
until grep -q ROUNDS-END resume_rounds.log; do sleep 30; done
sleep 60
# Leftovers of the finished cold10 arm whose cleanup timed out (measurement is recorded). Only this campaign's own marker.
export OS_CLOUD=openstack; O=$HOME/.local/share/palimpsest-supp/venv/bin/openstack; M=bs-1ef91b8d80d4-
L=$($O volume list --status available -f value -c ID -c Name) && echo "$L" | grep " $M" | grep -v -- '-target$' | while read id n; do $O volume delete "$id" && log "deleted $n"; done
S=$($O volume snapshot list -f value -c ID -c Name) && echo "$S" | grep " ${M}store-snap$" | while read id n; do $O volume snapshot delete "$id" && log "deleted $n"; done
sleep 60
L=$($O volume list --status available -f value -c ID -c Name) && echo "$L" | grep " $M" | while read id n; do $O volume delete "$id" && log "deleted $n"; done
sleep 60
log "start reuse-pilot"; "$PY" -u reuse.py run reuse-pilot 1 5 > reuse-pilot.out 2>&1; log "end reuse-pilot rc=$?"
if "$PY" - <<'P'
import json, sys
R = [json.loads(x) for x in open("reuse-pilot/ledger.jsonl")]
A = [r for r in R if r["event"] == "arm_result"]
sys.exit(0 if len(A) == 3 and not any(r["failed"] for r in A) else 1)
P
then log "start reuse5"; "$PY" -u reuse.py run reuse5 5 16 > reuse5.out 2>&1; log "REUSE-END rc=$?"
else log "REUSE-END pilot failed, campaign not started"; fi
sleep 60
log "start cold10b"; "$PY" -u cold.py run cold10b 10 4 12 layer,golden,docker-layer 4 > cold10b.out 2>&1; log "COLD10B-END rc=$?"
