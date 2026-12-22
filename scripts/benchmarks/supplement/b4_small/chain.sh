#!/bin/bash
# 10 VMs -> 20 VMs -> 1/2/4 x 5 rounds. Each step needs the previous one complete with nothing left behind.
cd "$(dirname "$0")"; export OS_CLIENT_CONFIG_FILE=$HOME/code/palimpsest/clouds.yaml
PY=$HOME/code/palimpsest/.venv/bin/python
step() {
  echo "$(date '+%F %T') start $1" >> chain.log
  "$PY" -u small.py run "$1" "$2" "$3" > "$1.out" 2>&1; rc=$?
  ok=$("$PY" - "$1" <<'P'
import json,sys
d=sys.argv[1]
try:
    st=json.load(open(d+'/state.json'))['status']; last=[json.loads(l) for l in open(d+'/ledger.jsonl')][-1]
    print('yes' if st=='complete' and last['event']=='orchestrator_clean' and not (last['servers'] or last['volumes'] or last['snapshots']) else 'no')
except Exception as e: print('no',type(e).__name__)
P
)
  echo "$(date '+%F %T') end $1 rc=$rc clean=$ok" >> chain.log
  [ "$rc" = 0 ] && [ "$ok" = yes ]
}
step stage10 10 1 && step stage20 20 1 && step main5 1,2,4 5
echo "$(date '+%F %T') CHAIN-END rc=$?" >> chain.log
