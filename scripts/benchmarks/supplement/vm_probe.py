"""Fixed single-VM probe runner for the supplementary experiments (2026-12).

One run = one exact-owned Nova server (boot-from-volume) plus an optional blank
data volume, a tracked guest probe executed as root by cloud-init, results
returned over the serial console, and exact-owned cleanup with provider 404.

No floating IP, SSH or security-group change is needed: the guest prints
`PB-MARK <name> <unix_ns>` timeline lines and base64/gzip result parts framed as
`PB-PART <index> <count> <sha256>` ... `PB-PART-END <index>`.  Nova returns only
the last ~100 KiB of the console, so parts are emitted slowly and collected
incrementally while the guest is still running.

Usage:
    python vm_probe.py run --config CONFIG.json --output NEW_DIR
    python vm_probe.py cleanup --output DIR

Credentials come from the caller's OS_CLIENT_CONFIG_FILE/clouds.yaml only; they
are never written to user-data, evidence or stdout.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

import openstack

SCHEMA = "palimpsest.supplement-probe.v1"
PART_RE = re.compile(r"^PB-PART (\d+) (\d+) ([0-9a-f]{64})$")
B64_RE = re.compile(r"^PB:([A-Za-z0-9+/=]+)$")
MARK_RE = re.compile(r"^PB-MARK ([A-Za-z0-9_.:-]+) (\d+)$")

EMITTER = r'''
import base64, gzip, hashlib, sys, time, subprocess
from pathlib import Path
payload = gzip.compress(Path(sys.argv[1]).read_bytes(), 9)
digest = hashlib.sha256(payload).hexdigest()
text = base64.b64encode(payload).decode()
size = 30000
parts = [text[i:i + size] for i in range(0, len(text), size)] or [""]
subprocess.run(["dmesg", "-n", "1"], check=False)
for index, part in enumerate(parts):
    with open("/dev/console", "w") as console:
        console.write("PB-PART %d %d %s\n" % (index, len(parts), digest))
        for offset in range(0, len(part), 120):
            console.write("PB:" + part[offset:offset + 120] + "\n")
        console.write("PB-PART-END %d\n" % index)
        console.flush()
    time.sleep(int(sys.argv[2]))
with open("/dev/console", "w") as console:
    console.write("PB-DONE %s\n" % digest)
'''

MOUNT = r'''
import json, subprocess, sys, os
from pathlib import Path
volume, size_gib = sys.argv[1], int(sys.argv[2])
serials = {volume, volume.replace("-", ""), volume[:20], volume.replace("-", "")[:20]}
rows = json.loads(subprocess.check_output(["lsblk", "--json", "--bytes", "--output", "NAME,SERIAL,SIZE,FSTYPE,TYPE,MOUNTPOINT"], text=True))["blockdevices"]
found = [r for r in rows if r.get("type") == "disk" and r.get("serial") in serials]
assert len(found) == 1, found
row = found[0]
assert row["size"] == size_gib * 1024**3 and not row.get("fstype") and not row.get("children"), row
device = "/dev/" + row["name"]
if row.get("mountpoint") or subprocess.check_output(["wipefs", "-n", "--noheadings", device]).strip():
    raise RuntimeError("expected a blank unmounted data volume")
subprocess.run(["mkfs.ext4", "-q", device], check=True)
Path("/mnt/store").mkdir(parents=True, exist_ok=True)
subprocess.run(["mount", "-o", "nosuid,nodev", device, "/mnt/store"], check=True)
Path("/var/lib/pb-store.json").write_text(json.dumps({"volume_id": volume, "device": device}))
'''


def _gz(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data, 9)).decode()


def _connect(project_id: str):
    c = openstack.connect(cloud=os.environ.get("OS_CLOUD", "openstack"), interface="public", verify=True, api_timeout=60)
    c.authorize()
    if c.current_project_id != project_id:
        raise SystemExit("authenticated project differs from configured project_id")
    return c


def _save(out: Path, state: dict) -> None:
    tmp = out / "state.json.tmp"
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(out / "state.json")


def _retry(fn, what: str, attempts: int = 6):
    for attempt in range(attempts):
        try:
            return fn()
        except openstack.exceptions.NotFoundException:
            raise
        except Exception as error:  # read-only provider calls only
            if attempt == attempts - 1:
                raise
            print(f"retry {what}: {type(error).__name__}", flush=True)
            time.sleep(10)


def _wait_volume(c, volume_id: str, deadline: float) -> None:
    while True:
        v = _retry(lambda: c.block_storage.get_volume(volume_id), "volume status")
        if v.status == "available":
            return
        if v.status not in ("creating", "downloading") or time.time() > deadline:
            raise SystemExit(f"volume {volume_id} status {v.status}")
        time.sleep(2)


def _decode(parts: dict[int, list[str]], count: int, digest: str) -> bytes:
    payload = base64.b64decode("".join("".join(parts[i]) for i in range(count)))
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("result digest mismatch")
    return gzip.decompress(payload)


def _scan(text: str, parts: dict, meta: dict, marks: dict) -> None:
    current = None
    for line in text.splitlines():
        line = line.strip()
        if m := MARK_RE.match(line):
            marks.setdefault(m.group(1), int(m.group(2)))
            continue
        if m := PART_RE.match(line):
            current = int(m.group(1))
            meta["count"], meta["digest"] = int(m.group(2)), m.group(3)
            if current in meta.setdefault("complete", []):
                current = None
            else:
                parts[current] = []
            continue
        if line.startswith("PB-PART-END ") and current is not None:
            if int(line.split()[1]) == current:
                meta["complete"].append(current)
            current = None
            continue
        if current is not None and (m := B64_RE.match(line)):
            parts[current].append(m.group(1))
        if line.startswith("PB-DONE "):
            meta["done"] = line.split()[1]


def run(config: dict, out: Path) -> int:
    if config.get("schema") != SCHEMA:
        raise SystemExit("unsupported config schema")
    probe_path = Path(config["probe"]).resolve()
    if probe_path.parent != Path(__file__).resolve().parent or probe_path.name != "layer_depth_probe.py":
        raise SystemExit("only the fixed layer-depth probe is admitted")
    probe = probe_path.read_bytes()
    marker = config.get("marker_prefix", "pb") + "-" + uuid.uuid4().hex[:8]
    state = {
        "marker": marker,
        "project_id": config["project_id"],
        "config_sha256": hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest(),
        "probe_sha256": hashlib.sha256(probe).hexdigest(),
        "phase": "intent",
    }
    _save(out, state)
    c = _connect(config["project_id"])
    flavor = [f for f in c.compute.flavors() if f.name == config["flavor_name"]]
    if len(flavor) != 1:
        raise SystemExit("flavor not uniquely visible")
    flavor = flavor[0]
    state["flavor"] = {"id": flavor.id, "name": flavor.name, "vcpus": flavor.vcpus, "ram": flavor.ram}
    _save(out, state)
    meta = {"palimpsest_proof": marker}
    data_gib = int(config.get("data_gib", 0))
    if data_gib:
        dv = c.block_storage.create_volume(name=marker + "-data", size=data_gib, volume_type=config["volume_type_id"], metadata=meta)
        state["data_volume"] = dv.id
        _save(out, state)
    t_boot = time.time()
    bv = c.block_storage.create_volume(
        name=marker + "-boot", size=int(config["boot_gib"]), volume_type=config["volume_type_id"],
        imageRef=config["image_id"], metadata=meta,
    )
    state["boot_volume"] = bv.id
    _save(out, state)
    deadline = time.time() + 900
    _wait_volume(c, bv.id, deadline)
    state["boot_volume_create_seconds"] = round(time.time() - t_boot, 3)
    if data_gib:
        _wait_volume(c, state["data_volume"], deadline)
    files = [
        {"path": "/opt/pb/probe.py", "permissions": "0755", "encoding": "gz+b64", "content": _gz(probe)},
        {"path": "/opt/pb/emit.py", "permissions": "0644", "encoding": "gz+b64", "content": _gz(EMITTER.encode())},
        {"path": "/opt/pb/mount.py", "permissions": "0644", "encoding": "gz+b64", "content": _gz(MOUNT.encode())},
        {"path": "/opt/pb/args.json", "permissions": "0644", "content": json.dumps(config.get("probe_args", []))},
    ]
    script = ["set -u", "echo PB-MARK runcmd-start $(date +%s%N) > /dev/console", "mkdir -p /var/lib/pb-out"]
    if data_gib:
        script.append(f"python3 /opt/pb/mount.py {state['data_volume']} {data_gib} || exit 1")
    script += [
        "echo PB-MARK probe-start $(date +%s%N) > /dev/console",
        "python3 -c 'import json,subprocess,sys;a=json.load(open(\"/opt/pb/args.json\"));"
        "sys.exit(subprocess.call([\"python3\",\"/opt/pb/probe.py\",\"--out\",\"/var/lib/pb-out\",*a]))'"
        " > /var/lib/pb-out/probe.log 2>&1; echo $? > /var/lib/pb-out/exit-code",
        "echo PB-MARK probe-end $(date +%s%N) > /dev/console",
        "python3 - <<'EOF'\nimport json\nfrom pathlib import Path\no=Path('/var/lib/pb-out')\n"
        "r={'exit_code':int((o/'exit-code').read_text()),'log_tail':(o/'probe.log').read_text()[-6000:]}\n"
        "p=o/'result.json'\nr['result']=json.loads(p.read_text()) if p.exists() else None\n"
        "(o/'envelope.json').write_text(json.dumps(r))\nEOF",
        f"python3 /opt/pb/emit.py /var/lib/pb-out/envelope.json {int(config.get('part_interval_seconds', 40))}",
    ]
    payload = {
        "package_update": bool(config.get("packages")),
        "package_upgrade": False,
        "packages": config.get("packages", []),
        "bootcmd": [["sh", "-c", "echo PB-MARK bootcmd $(date +%s%N) > /dev/console"]],
        "write_files": files,
        "runcmd": [["bash", "-c", "\n".join(script)]],
    }
    user_data = "#cloud-config\n" + json.dumps(payload)
    if len(user_data.encode()) > 60000:
        raise SystemExit("user-data exceeds bound")
    mapping = [{"uuid": bv.id, "source_type": "volume", "destination_type": "volume", "boot_index": 0, "delete_on_termination": False}]
    if data_gib:
        mapping.append({"uuid": state["data_volume"], "source_type": "volume", "destination_type": "volume", "boot_index": -1, "delete_on_termination": False})
    state["phase"] = "creating-server"
    _save(out, state)
    request_ns = time.time_ns()
    server = c.compute.create_server(
        name="pal-" + marker, flavor_id=flavor.id, networks=[{"uuid": config["network_id"]}],
        security_groups=[{"name": config.get("security_group", "default")}],
        user_data=base64.b64encode(user_data.encode()).decode(), block_device_mapping=mapping, metadata=meta,
    )
    state.update(server=server.id, request_unix_ns=request_ns, phase="server-requested")
    _save(out, state)
    server = c.compute.wait_for_server(server, status="ACTIVE", wait=900)
    state.update(active_unix_ns=time.time_ns(), host_id=server.host_id, phase="active")
    _save(out, state)
    parts: dict[int, list[str]] = {}
    pmeta: dict = {}
    marks: dict = {}
    deadline = time.time() + int(config.get("timeout_seconds", 7200))
    text = ""
    while time.time() < deadline:
        try:
            text = c.compute.get_server_console_output(server.id, length=None).get("output", "") or ""
        except Exception as error:
            print(f"console retry: {type(error).__name__}", flush=True)
            time.sleep(15)
            continue
        _scan(text, parts, pmeta, marks)
        if pmeta.get("done") and len(pmeta.get("complete", [])) == pmeta.get("count"):
            break
        time.sleep(15)
    (out / "console-tail.log").write_text(text)
    state["marks_unix_ns"] = marks
    if not (pmeta.get("count") and len(pmeta.get("complete", [])) == pmeta["count"]):
        state["phase"] = "result-missing"
        _save(out, state)
        print(json.dumps({"marker": marker, "phase": state["phase"]}))
        return 1
    envelope = json.loads(_decode(parts, pmeta["count"], pmeta["digest"]))
    (out / "envelope.json").write_text(json.dumps(envelope, indent=1))
    state.update(phase="collected", probe_exit_code=envelope["exit_code"])
    _save(out, state)
    print(json.dumps({"marker": marker, "phase": state["phase"], "probe_exit_code": envelope["exit_code"]}))
    return 0 if envelope["exit_code"] == 0 else 2


def cleanup(out: Path) -> int:
    state = json.loads((out / "state.json").read_text())
    c = _connect(state["project_id"])
    marker = state["marker"]

    def gone(fn) -> bool:
        for attempt in range(6):
            try:
                fn()
                return False
            except openstack.exceptions.NotFoundException:
                return True
            except Exception as error:  # transient provider/connection failure: re-read, never re-delete
                print(f"retry existence check: {type(error).__name__}", flush=True)
                time.sleep(10)
        return False

    if state.get("server"):
        try:
            s = c.compute.get_server(state["server"])
            if s.name != "pal-" + marker or (s.metadata or {}).get("palimpsest_proof") != marker:
                raise SystemExit("server ownership mismatch; refusing")
            c.compute.delete_server(s.id)
        except openstack.exceptions.NotFoundException:
            pass
        end = time.time() + 600
        while not gone(lambda: c.compute.get_server(state["server"])):
            if time.time() > end:
                raise SystemExit("server delete timeout")
            time.sleep(4)
    for key in ("boot_volume", "data_volume"):
        vid = state.get(key)
        if not vid:
            continue
        try:
            v = c.block_storage.get_volume(vid)
        except openstack.exceptions.NotFoundException:
            continue
        suffix = "boot" if key == "boot_volume" else "data"
        if v.name != f"{marker}-{suffix}" or (v.metadata or {}).get("palimpsest_proof") != marker:
            raise SystemExit(f"{key} ownership mismatch; refusing")
        end = time.time() + 300
        while v.status in ("in-use", "detaching") and time.time() < end:
            time.sleep(3)
            v = c.block_storage.get_volume(vid)
        if v.status not in {"available", "error"} or v.attachments:
            raise SystemExit(f"{key} not safely detached; inspect before cleanup")
        c.block_storage.delete_volume(vid, ignore_missing=False)
        end = time.time() + 600
        while not gone(lambda vid=vid: c.block_storage.get_volume(vid)):
            if time.time() > end:
                raise SystemExit(f"{key} delete timeout")
            time.sleep(4)
    residual = [v.id for v in c.block_storage.volumes() if (v.metadata or {}).get("palimpsest_proof") == marker]
    servers = [s.id for s in c.compute.servers() if (s.metadata or {}).get("palimpsest_proof") == marker]
    state.update(cleanup={"residual_volumes": residual, "residual_servers": servers, "finished_unix": time.time()})
    state["phase"] = "cleaned" if not residual and not servers else "cleanup-incomplete"
    _save(out, state)
    print(json.dumps({"marker": marker, "phase": state["phase"], **state["cleanup"]}))
    return 0 if state["phase"] == "cleaned" else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    r = sub.add_parser("run")
    r.add_argument("--config", required=True, type=Path)
    r.add_argument("--output", required=True, type=Path)
    r.add_argument("--keep", action="store_true", help="skip cleanup after collection")
    k = sub.add_parser("cleanup")
    k.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.action == "cleanup":
        return cleanup(args.output)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        code = run(json.loads(args.config.read_text()), args.output)
    finally:
        if not args.keep and (args.output / "state.json").exists():
            if cleanup(args.output):
                raise SystemExit("cleanup incomplete; stop allocation")
    return code


if __name__ == "__main__":
    sys.exit(main())
