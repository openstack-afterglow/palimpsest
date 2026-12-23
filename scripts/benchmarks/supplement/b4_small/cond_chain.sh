#!/bin/bash
# Runs after every other timed campaign (REUSE-EXTRA-END). 5 operations x {started in a stall, started in calm} x 5.
# A crash (API or SSH outage) continues with what is left; finished operations are never repeated. A file named PAUSE holds new starts.
cd "$(dirname "$0")"; export OS_CLIENT_CONFIG_FILE=$HOME/code/palimpsest/clouds.yaml
log() { echo "$(date '+%F %T') $*" >> cond_chain.log; }
log "waiting for REUSE-EXTRA-END"
until grep -q REUSE-EXTRA-END reuse_extra.log; do sleep 60; done
sleep 60
prev=()
for n in 1 2 3 4 5 6; do
  log "start cond$n after ${prev[*]:-nothing}"
  "$HOME/code/palimpsest/.venv/bin/python" -u cond.py run "cond$n" 5 60 "${prev[@]}" > "cond$n.out" 2>&1; rc=$?
  log "end cond$n rc=$rc"
  [ -f "cond$n/ledger.jsonl" ] && prev+=("cond$n")
  [ $rc -eq 0 ] && break
  sleep 600
done
log "COND-END rc=$rc"
