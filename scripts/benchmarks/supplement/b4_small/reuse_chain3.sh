#!/bin/bash
# reuse-pilot2: the layer arm passed; golden-fresh failed because lsblk listed the just-attached root partition before udev had probed its
# filesystem (harness race, fixed in reuse_guest.py and cold_guest.py). Let pilot2's last arm finish, then decide:
# golden-patch passed -> its golden build+deploy path is proven -> 5 repetitions; same race again -> pilot3 first; anything else -> skip.
cd "$(dirname "$0")"; export OS_CLIENT_CONFIG_FILE=$HOME/code/palimpsest/clouds.yaml OS_CLOUD=openstack
PY=$HOME/code/palimpsest/.venv/bin/python; O=$HOME/.local/share/palimpsest-supp/venv/bin/openstack; M=bs-22ddacbb6efe-u0-golden-fresh-
log() { echo "$(date '+%F %T') $*" >> reuse_chain.log; }
OLD=$(ps -axo pid=,command= | awk '$2=="/bin/bash" && $3=="./reuse_chain2.sh" {print $1}'); [ "$(echo "$OLD" | wc -w)" -eq 1 ] || { log "chain3 aborted: chain2 pid not unique: $OLD"; exit 1; }
kill -STOP "$OLD" && log "NOTE chain3 took over (chain2 pid $OLD paused; its running pilot2 continues). udev race fixed."
until [ -f reuse-pilot2/state.json ]; do sleep 10; done; sleep 10
kill -KILL "$OLD"; log "end reuse-pilot2 (seen by chain3)"
sweep() {  # only the golden-fresh arm of pilot2, whose cause is known; clones, then snapshots, then sources
  L=$($O volume list --status available -f value -c ID -c Name) || return 1
  echo "$L" | grep " $M" | while read id n; do $O volume delete "$id" && log "delete requested $n"; done; sleep 45
  S=$($O volume snapshot list -f value -c ID -c Name) || return 1
  echo "$S" | grep " $M" | while read id n; do $O volume snapshot delete "$id" && log "delete requested $n"; done; sleep 45
}
for i in 1 2 3 4; do sweep; L=$($O volume list -f value -c Name) && S=$($O volume snapshot list -f value -c Name) && ! printf '%s\n%s\n' "$L" "$S" | grep -q "^$M" && { log "pilot2 golden-fresh leftovers: 0"; break; }; done
verdict() { "$PY" - "$1" "$2" <<'P'
import json, sys
A = {r["arm"]: r["failed"] for r in map(json.loads, open(sys.argv[1] + "/ledger.jsonl")) if r["event"] == "arm_result"}
if sys.argv[2] == "all":
    print("go" if len(A) == 3 and not any(A.values()) else "no")
else:
    f = A.get("golden-patch", "missing")
    print("go" if f is None and A.get("layer", "x") is None else "pilot" if f and "not enough values to unpack" in f else "no")
P
}
V=$(verdict reuse-pilot2 patch); log "pilot2 verdict: $V"
if [ "$V" = pilot ]; then log "start reuse-pilot3"; "$PY" -u reuse.py run reuse-pilot3 1 5 > reuse-pilot3.out 2>&1; log "end reuse-pilot3 rc=$?"; V=$(verdict reuse-pilot3 all); sleep 30; fi
if [ "$V" = go ]; then log "start reuse5"; "$PY" -u reuse.py run reuse5 5 16 > reuse5.out 2>&1; log "REUSE-END rc=$?"
else log "REUSE-END campaign not started, verdict $V"; fi
sleep 60
log "start cold10b"; "$PY" -u cold.py run cold10b 10 4 12 layer,golden,docker-layer 4 > cold10b.out 2>&1; log "COLD10B-END rc=$?"
