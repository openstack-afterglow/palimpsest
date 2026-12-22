#!/bin/bash
# After rounds10: one pilot repetition of every arm, then 10 repetitions of the arms whose pilot passed.
cd "$(dirname "$0")"; export OS_CLIENT_CONFIG_FILE=$HOME/code/palimpsest/clouds.yaml
PY=$HOME/code/palimpsest/.venv/bin/python
log() { echo "$(date '+%F %T') $*" >> cold_chain.log; }
log "waiting for rounds10"
until [ -f rounds10/state.json ]; do sleep 20; done
sleep 60
log "start cold-pilot"; "$PY" -u cold.py run cold-pilot 1 4 6 layer,golden,docker-layer > cold-pilot.out 2>&1; log "end cold-pilot rc=$?"
ARMS=$("$PY" - <<'P'
import json
R=[json.loads(l) for l in open('cold-pilot/ledger.jsonl')]
print(','.join(r['arm'] for r in R if r['event']=='arm_result' and not r['failed']))
P
)
log "pilot passed: ${ARMS:-none}"
[ -n "$ARMS" ] || { log "COLD-END nothing to repeat"; exit 1; }
log "start cold10 $ARMS"; "$PY" -u cold.py run cold10 10 4 20 "$ARMS" > cold10.out 2>&1; log "COLD-END rc=$?"
