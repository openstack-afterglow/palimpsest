#!/bin/bash
# rounds10b stopped inside round 5 (SSH timeout in a lineage lookup, after the VMs had computed). Rounds 3-4 and pairs 10,1,20 of
# round 5 are complete. Continue from pair 3 of round 5 (sizes 4 and 2), then rounds 6..9, after the reuse and cold campaigns.
cd "$(dirname "$0")"; export OS_CLIENT_CONFIG_FILE=$HOME/code/palimpsest/clouds.yaml
log() { echo "$(date '+%F %T') $*" >> resume_rounds2.log; }
log "waiting for COLD10B-END"
until grep -q COLD10B-END reuse_chain.log; do sleep 30; done
sleep 60
# Volumes of r5-g4: all four VMs computed, the stop cause is known, nothing left to diagnose.
export OS_CLOUD=openstack; O=$HOME/.local/share/palimpsest-supp/venv/bin/openstack
L=$($O volume list --status available -f value -c ID -c Name) && echo "$L" | grep -E ' bs-72fc88589d21-r5-g4-[0-3]-boot$' | while read id n; do $O volume delete "$id" && log "deleted $n"; done
sleep 60
log "start rounds10c"
"$HOME/code/palimpsest/.venv/bin/python" -u rounds.py run rounds10c 1,2,4,10,20 10 14 5 3 > rounds10c.out 2>&1
log "ROUNDS-END rc=$?"
