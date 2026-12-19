"""C6 campaign driver (notebook side): isolated VM -> install -> smoke -> 90-image run -> evidence -> cleanup.

One VM in the SYSTEM project, reached only through the wireguard jump host, with
a dedicated security group (22/tcp from the jump host /32 only), an ephemeral
ed25519 key injected through cloud-init and a host key taken from the Nova
console. Every created resource carries the campaign marker and is the only thing
cleanup may delete. No replay: a second invocation with an existing claim does
nothing. Cleanup always runs and must verify 404 for every owned resource.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = "a4da5d82465b44d5afda1dc0388b687d"
BASE_IMAGE = "2a57a904-fc77-46e6-851a-148e8cb0ca98"
NETWORK = "d28b092d-71aa-44e5-83ef-2d2ea1c8f3ce"
VOLUME_TYPE = "a8075c40-bb0e-4d23-bb63-c1174397e0f5"
FLAVOR = "20de6a71-1b81-4d7a-a36e-57f57bf218a7"  # cpu.8c_16g
EXTERNAL_NAME = "private_provider"
JUMP = "wireguard-dmslab"
JUMP_SOURCE = "172.30.0.50/32"
BOOT_GIB, DATA_GIB = 40, 200
KERNEL_SHA = "89f7d4f31f6ef77d0f8d45810de9e19e3f8dededf3dd6ebf89bb540d26d8c0fd"
CONFIG_SHA = "4d4aaaed367bd2fb6ed1238b94ea9bb095a5e5a0d0cc67d1cb70595643cc795a"
KERNEL_PATH = Path.home() / ".local/share/palimpsest-candidate-024/kernel-6.6.71.bzImage"
CONFIG_PATH = Path.home() / ".local/share/palimpsest-candidate-024/kernel-6.6.71.config"
SOURCE_COMMIT = "6a9fdb46524a395347d0e18952b8de4dc6b176b2"
START, END = os.environ.get("PALIMPSEST_C6_WINDOW", "2026-12-17T16:00:00Z,2026-12-18T09:00:00Z").split(",")
# Owner decision 2026-12-18 ~01:20 KST: low-disk-load experiments may run in parallel at any time, including during C8.
C8_INTERLOCK = False
MIN_REMAINING_S = 4 * 3600
STOP_MARGIN_S = 1800
AUTH_WARNINGS = ("AUTH_INSECURE_CLIENT_KEY_TYPE", "AUTH_INSECURE_KEYS_ALLOWED", "AUTH_INSECURE_KEYS_CREATABLE")
HOSTKEY = re.compile(r"-----BEGIN SSH HOST KEY KEYS-----\s*(.*?)-----END SSH HOST KEY KEYS-----", re.S)
ED25519 = re.compile(r"^(ssh-ed25519 [A-Za-z0-9+/=]+)", re.M)


class Stop(Exception):
    pass


def epoch(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def admit_window(now, start, end, reserved):
    lo, hi = epoch(start), epoch(end)
    if not lo <= now <= hi - MIN_REMAINING_S:
        raise Stop("fewer than four hours remain in the approved window")
    if any(lo < epoch(r_end) and epoch(r_start) < hi for r_start, r_end in reserved):
        raise Stop("window overlaps a reserved operations window")
    return hi


def host_key(console):
    block = HOSTKEY.search(console)
    key = ED25519.search(block.group(1)) if block else None
    if not key:
        raise Stop("ed25519 host key not found in console output")
    return key.group(1)


def user_data(public_key):
    return "#cloud-config\n" + json.dumps({
        "users": [{"name": "c6op", "shell": "/bin/bash", "sudo": "ALL=(ALL) NOPASSWD:ALL",
                   "lock_passwd": True, "ssh_authorized_keys": [public_key]}],
        "ssh_pwauth": False,
        "disable_root": True,
    })


class Ledger:
    def __init__(self, path, marker):
        self.path, self.marker, self.lock = Path(path), marker, threading.Lock()

    def write(self, event, **fields):
        with self.lock, self.path.open("a") as stream:
            print(json.dumps({"event": event, "marker": self.marker, "time_ns": time.time_ns(), **fields}, sort_keys=True),
                  file=stream, flush=True)
            os.fsync(stream.fileno())


class Remote:
    """ssh/scp through the jump host; the final hop is pinned to the console-derived host key."""

    def __init__(self, address, key, known_hosts):
        self.address = address
        proxy = f"ssh -oBatchMode=yes -W %h:%p {JUMP}"
        self.opts = ["-oBatchMode=yes", "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={known_hosts}",
                     "-oIdentitiesOnly=yes", f"-i{key}", "-oConnectTimeout=10", f"-oProxyCommand={proxy}"]

    def ssh(self, command, timeout=120):
        done = subprocess.run(["ssh", *self.opts, f"c6op@{self.address}", command], capture_output=True, timeout=timeout, check=False)
        return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")

    def put(self, local, remote, timeout=600):
        done = subprocess.run(["scp", *self.opts, str(local), f"c6op@{self.address}:{remote}"], capture_output=True, timeout=timeout, check=False)
        if done.returncode:
            raise Stop("scp failed: " + done.stderr.decode("utf-8", "replace")[-300:])

    def get(self, remote, local, timeout=600):
        # Runner outputs are root-owned 0600 (umask 077), so read them with sudo over SSH instead of scp.
        with open(local, "wb") as stream:
            done = subprocess.run(["ssh", *self.opts, f"c6op@{self.address}", "sudo cat -- " + shlex.quote(remote)],
                                  stdout=stream, stderr=subprocess.PIPE, timeout=timeout, check=False)
        if done.returncode:
            Path(local).unlink(missing_ok=True)
        return done.returncode == 0


class Campaign:
    def __init__(self, cloud, remote_factory, out, *, marker, end, source_tar, run_id="r1", clock=time.time, sleep=time.sleep):
        self.cloud, self.remote_factory = cloud, remote_factory
        self.out, self.marker, self.end = Path(out), marker, end
        self.source_tar, self.run_id, self.clock, self.sleep = Path(source_tar), run_id, clock, sleep
        self.ledger = Ledger(self.out / "ledger.jsonl", marker)
        self.remote = None
        self.created = {"sg": None, "boot": None, "data": None, "server": None, "fip": None}

    def need(self, seconds):
        if self.end - self.clock() < seconds:
            raise Stop("window exhausted")

    def provision(self):
        out = self.out
        key = out / "id_ed25519"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", self.marker, "-f", str(key)], check=True)
        pub = (out / "id_ed25519.pub").read_text().strip()
        self.ledger.write("intent", op="security-group")
        self.created["sg"] = self.cloud.security_group(f"{self.marker}-ssh", JUMP_SOURCE)
        self.ledger.write("security-group", id=self.created["sg"], source=JUMP_SOURCE)
        for name, size, image in (("boot", BOOT_GIB, BASE_IMAGE), ("data", DATA_GIB, None)):
            self.ledger.write("intent", op="volume", name=name)
            self.created[name] = self.cloud.volume(f"{self.marker}-{name}", size, image)
            self.ledger.write("volume", id=self.created[name], name=name, size=size)
        self.ledger.write("intent", op="server")
        self.created["server"] = self.cloud.server(f"{self.marker}-vm", user_data(pub), [self.created["boot"], self.created["data"]],
                                                   self.created["sg"])
        self.ledger.write("server", id=self.created["server"])
        self.ledger.write("intent", op="floating-ip")
        fip_id, address = self.cloud.floating_ip(self.marker, self.created["server"])
        self.created["fip"] = fip_id
        self.ledger.write("floating-ip", id=fip_id, address=address)
        deadline = self.clock() + 600
        while True:
            try:
                keyline = host_key(self.cloud.console(self.created["server"]))
                break
            except Stop:
                if self.clock() > deadline:
                    raise
                self.sleep(10)
        (out / "known_hosts").write_text(f"{address} {keyline}\n")
        self.remote = self.remote_factory(address, key, out / "known_hosts")
        deadline = self.clock() + 600
        while True:
            try:
                code, text, _ = self.remote.ssh("cloud-init status --wait && echo READY", timeout=300)
            except subprocess.TimeoutExpired:
                code, text = 255, ""
            if code == 0 and "READY" in text:
                break
            if self.clock() > deadline:
                raise Stop("SSH through the jump host did not become ready")
            self.sleep(10)
        self.ledger.write("ssh_ready", address=address)

    def stage(self):
        stage = self.out / "stage"
        stage.mkdir(mode=0o700)
        files = {"vmlinuz": KERNEL_PATH, "kernel.config": CONFIG_PATH, "palimpsest-src.tar": self.source_tar,
                 "c6_run.py": HERE / "c6_run.py", "c6_static.py": HERE / "c6_static.py",
                 "c6_probes.json": HERE / "c6_probes.json", "pinned.json": HERE / "pinned.json", "c6_install.sh": HERE / "c6_install.sh"}
        sums = {name: digest(path) for name, path in files.items()}
        if sums["vmlinuz"] != KERNEL_SHA or sums["kernel.config"] != CONFIG_SHA:
            raise Stop("kernel pair does not match the approved digests")
        (stage / "SHA256SUMS").write_text("".join(f"{value}  {name}\n" for name, value in sums.items()))
        self.ledger.write("staged", sums=sums, source_commit=SOURCE_COMMIT)
        code, _, err = self.remote.ssh("install -d -m 0700 /home/c6op/stage", 60)
        if code:
            raise Stop("remote stage directory: " + err[-200:])
        for name, path in files.items():
            self.remote.put(path, f"/home/c6op/stage/{name}")
        self.remote.put(stage / "SHA256SUMS", "/home/c6op/stage/SHA256SUMS")

    def install(self):
        self.stage()
        serial = self.created["data"]
        # Keep the script's own exit status: a pipeline into tail would hide set -e/pipefail aborts.
        cmd = (f"sudo SERIAL={serial} KERNEL_SHA={KERNEL_SHA} CONFIG_SHA={CONFIG_SHA} bash /home/c6op/stage/c6_install.sh "
               "> /home/c6op/install.log 2>&1; rc=$?; tail -5 /home/c6op/install.log; exit $rc")
        code, text, _ = self.remote.ssh(cmd, timeout=1800)
        self.ledger.write("install", returncode=code, tail=text[-800:])
        if code or "INSTALL_OK" not in text:
            raise Stop("runtime install failed")

    def runner(self, args):
        env = "source /srv/c6/env.sh; cd /srv/c6/run; "
        return "sudo -E bash -c " + shlex.quote(env + args)

    def smoke(self):
        base = ("python3 c6_run.py --pinned pinned.json --probes c6_probes.json --work /srv/c6/work --ledger /srv/c6/run/smoke.jsonl "
                "--state-home $PALIMPSEST_STATE_HOME --run-id smoke --only hello-world")
        code, text, _ = self.remote.ssh(self.runner(base), timeout=900)
        ok = self.remote.get("/srv/c6/run/smoke.jsonl", self.out / "smoke.jsonl")
        rows = [json.loads(x) for x in (self.out / "smoke.jsonl").read_text().splitlines()] if ok else []
        result = next((r for r in rows if r["event"] == "image_result" and r["image"] == "hello-world"), None)
        self.ledger.write("smoke", returncode=code, result=result)
        if not result or result["status"] != "exited_0" or result["static"] != "deps_resolved":
            raise Stop("hello-world smoke did not pass; the 90-image run is not started")

    def execute(self):
        stop_after = self.end - STOP_MARGIN_S
        launch = (f"setsid nohup python3 c6_run.py --pinned pinned.json --probes c6_probes.json --work /srv/c6/work "
                  f"--ledger /srv/c6/run/ledger.jsonl --state-home $PALIMPSEST_STATE_HOME --run-id {self.run_id} "
                  f"--stop-after {stop_after} > /srv/c6/run/stdout.log 2>&1 & echo $! > /srv/c6/run/pid")
        code, _, err = self.remote.ssh(self.runner(launch), timeout=60)
        if code:
            raise Stop("runner did not start: " + err[-200:])
        self.ledger.write("runner_started", stop_after=stop_after)
        while True:
            self.sleep(60)
            try:
                code, text, _ = self.remote.ssh("sudo bash -c 'kill -0 $(cat /srv/c6/run/pid) 2>/dev/null && echo RUNNING || echo DONE; "
                                                "grep -c image_result /srv/c6/run/ledger.jsonl || true'", timeout=60)
            except subprocess.TimeoutExpired:
                continue
            if "DONE" in text:
                _, log, _ = self.remote.ssh("sudo tail -5 /srv/c6/run/stdout.log", timeout=60)
                if "STOP:" in log:
                    raise Stop("runner stopped itself: " + log.strip()[-300:])
                return
            if self.clock() > self.end - 600:
                raise Stop("runner did not finish before the window end")

    def collect(self):
        if self.remote is None:
            return
        for name in ("ledger.jsonl", "stdout.log", "versions.txt", "smoke.jsonl"):
            ok = self.remote.get(f"/srv/c6/run/{name}", self.out / f"vm-{name}")
            self.ledger.write("collected", name=name, ok=ok, sha256=digest(self.out / f"vm-{name}") if ok else None)
        self.remote.get("/home/c6op/install.log", self.out / "vm-install.log")

    def retry(self, fn, *args):
        """Bounded retry of one cleanup call across brief API/network outages (about 30 minutes)."""
        for attempt in range(60):
            try:
                return fn(*args)
            except self.cloud.transient as error:
                self.ledger.write("cleanup_retry", call=getattr(fn, "__name__", "call"), attempt=attempt, detail=str(error)[:160])
                self.sleep(30)
        return fn(*args)

    def cleanup(self, keep_volumes=False):
        owned = self.retry(self.cloud.list_owned)
        if keep_volumes:
            # Owner policy (2026-12-18): after a problem delete the VM, keep its volumes for troubleshooting.
            self.ledger.write("volumes_retained", volumes=owned["volumes"])
            owned["volumes"] = []
        self.ledger.write("cleanup_begin", owned=owned)
        for kind in ("fips", "servers", "volumes", "sgs"):
            for ident in owned[kind]:
                self.retry(self.cloud.delete, kind, ident)
        absent = {kind: [self.retry(self.cloud.absent, kind, i) for i in owned[kind]] for kind in owned}
        self.ledger.write("cleanup_done", absent=absent)
        if not all(all(v) for v in absent.values()):
            raise Stop("cleanup could not verify 404 for every owned resource")

    def adopt(self):
        """Re-bind to this campaign's already provisioned and installed VM from its own ledger (no new resources)."""
        rows = [json.loads(x) for x in (self.out / "ledger.jsonl").read_text().splitlines()]
        address = next(r["address"] for r in rows if r["event"] == "floating-ip")
        if not any(r["event"] == "install" and r.get("returncode") == 0 for r in rows):
            raise Stop("no successful install to adopt")
        self.remote = self.remote_factory(address, self.out / "id_ed25519", self.out / "known_hosts")
        self.ledger.write("adopted", address=address)

    def run(self, adopt=False):
        status, detail = "complete", ""
        try:
            if adopt:
                self.adopt()
            else:
                self.provision()
                self.install()
            self.smoke()
            self.execute()
        except Stop as error:
            status, detail = "stopped", str(error)
        except Exception as error:  # noqa: BLE001 - record any stage failure before cleanup
            status, detail = "failed", f"{type(error).__name__}: {error}"[:300]
        finally:
            if status != "complete":
                self.ledger.write("stage_failed", status=status, detail=detail)
            try:
                self.collect()
            except (subprocess.SubprocessError, OSError, Stop) as error:
                self.ledger.write("collect_failed", detail=str(error)[:200])
            self.cleanup(keep_volumes=status != "complete")
        self.ledger.write("final", status=status, detail=detail)
        return status, detail


class SdkCloud:
    def __init__(self, marker, auth_warnings=()):
        sys.path.insert(0, str(HERE.parent))
        import rbd_pair

        self.rbd, self.marker, self.auth_warnings = rbd_pair, marker, tuple(auth_warnings)
        import openstack

        self.c = openstack.connect(connect_retries=8, cloud="openstack", interface="public", verify=True, api_timeout=60, block_storage_api_version="3.1")
        self.c.authorize()
        if self.c.current_project_id != PROJECT:
            raise Stop("project mismatch")

    @property
    def transient(self):
        return self.rbd.TRANSIENT

    def preflight(self):
        warnings = self.rbd.health(extra_warnings=self.auth_warnings)
        compute = self.c.compute.get_quota_set(PROJECT, usage=True)
        storage = self.c.block_storage.get_quota_set(PROJECT, usage=True)
        for name, quota, amount in (("instances", compute, 1), ("cores", compute, 8), ("ram", compute, 16384),
                                    ("volumes", storage, 2), ("gigabytes", storage, BOOT_GIB + DATA_GIB)):
            limit, used = quota[name], quota.usage.get(name)
            if type(limit) is not int or type(used) is not int or (limit >= 0 and limit - used < amount):
                raise Stop(f"quota not available: {name}")
        return warnings

    def security_group(self, name, source):
        sg = self.c.network.create_security_group(name=name, description=f"{self.marker} C6 isolated VM")
        self.c.network.create_security_group_rule(security_group_id=sg.id, direction="ingress", ethertype="IPv4", protocol="tcp",
                                                  port_range_min=22, port_range_max=22, remote_ip_prefix=source)
        return sg.id

    def volume(self, name, size, image):
        kw = {"imageRef": image} if image else {}
        v = self.c.block_storage.create_volume(name=name, size=size, volume_type=VOLUME_TYPE, metadata={"palimpsest_proof": self.marker}, **kw)
        vid = str(uuid.UUID(v.id))
        self.rbd.until(lambda: self.c.block_storage.get_volume(vid), "available", 900)
        return vid

    def server(self, name, data, volumes, sg):
        mapping = [{"uuid": vid, "source_type": "volume", "destination_type": "volume", "boot_index": 0 if i == 0 else -1,
                    "delete_on_termination": False} for i, vid in enumerate(volumes)]
        import base64

        s = self.c.compute.create_server(name=name, networks=[{"uuid": NETWORK}], flavor_id=FLAVOR, block_device_mapping=mapping,
                                         user_data=base64.b64encode(data.encode()).decode(), security_groups=[{"name": sg}],
                                         metadata={"palimpsest_proof": self.marker})
        sid = str(uuid.UUID(s.id))
        self.rbd.until(lambda: self.c.compute.get_server(sid), "active", 750)
        return sid

    def floating_ip(self, marker, server):
        ext = next(n for n in self.c.network.networks(is_router_external=True) if n.name == EXTERNAL_NAME)
        port = next(self.c.network.ports(device_id=server))
        fip = self.c.network.create_ip(floating_network_id=ext.id, port_id=port.id, description=f"{marker} C6")
        return fip.id, fip.floating_ip_address

    def console(self, server):
        return self.c.compute.get_server_console_output(server, length=300)["output"]

    def list_owned(self):
        mine = lambda meta: (meta or {}).get("palimpsest_proof") == self.marker  # noqa: E731
        return {
            "fips": [f.id for f in self.c.network.ips() if f.project_id == PROJECT and self.marker in (f.description or "")],
            "servers": [s.id for s in self.c.compute.servers(details=True) if s.project_id == PROJECT and mine(s.metadata)],
            "volumes": [v.id for v in self.c.block_storage.volumes(details=True) if v.project_id == PROJECT and mine(v.metadata)],
            "sgs": [g.id for g in self.c.network.security_groups() if g.project_id == PROJECT and self.marker in (g.description or "")],
        }

    def delete(self, kind, ident):
        if kind == "fips":
            self.c.network.delete_ip(ident, ignore_missing=False)
        elif kind == "servers":
            self.c.compute.delete_server(ident, ignore_missing=False)
            self.rbd.absence(self.c.compute.get_server, ident)
        elif kind == "volumes":
            self.rbd.until(lambda: self.c.block_storage.get_volume(ident), "available", 600)
            self.c.block_storage.delete_volume(ident, ignore_missing=False)
        else:
            self.c.network.delete_security_group(ident, ignore_missing=False)

    def absent(self, kind, ident):
        import openstack

        getter = {"fips": self.c.network.get_ip, "servers": self.c.compute.get_server,
                  "volumes": self.c.block_storage.get_volume, "sgs": self.c.network.get_security_group}[kind]
        for _ in range(60):
            try:
                getter(ident)
            except openstack.exceptions.NotFoundException:
                return True
            time.sleep(3)
        return False


# ---- scheduled entry point -------------------------------------------------
ROOT = Path(os.environ.get("PALIMPSEST_C6_ROOT", Path.home() / ".local/share/palimpsest-proofs/supplement-20261215/c6-20261218"))
C8 = Path.home() / ".local/share/palimpsest-proofs/spec-goal-20261103/cohort-0343-20261210"
LOCK = Path("/private/tmp/palimpsest-cohort-0343-window.lock")
WORKTREE = Path.home() / ".cache/plm-worktrees/exp-supplement"
PIN_FILES = ("c6_run.py", "c6_static.py", "c6_probes.json", "pinned.json", "c6_install.sh", "c6_campaign.py")


def pin_inputs():
    sources = {name: digest(HERE / name) for name in PIN_FILES}
    sources["kernel"], sources["kernel.config"] = digest(KERNEL_PATH), digest(CONFIG_PATH)
    c8 = {p.name: digest(p) for p in (C8 / "owner-selections").glob("c8*.json")}
    return {"sources": sources, "c8": c8}


def verify_pins(pins):
    current = pin_inputs()
    if current["sources"] != pins["sources"]:
        raise Stop("pinned input changed; no automatic launch")
    if current["c8"] != pins["c8"]:
        raise Stop("C8 owner selections changed; no automatic launch")
    if not C8_INTERLOCK:
        return
    approvals = list((C8 / "window-approvals").glob("*.json"))
    if not approvals:
        raise Stop("C8 approval inventory missing")
    lo, hi = epoch(START), epoch(END)
    for path in approvals:
        row = json.loads(path.read_bytes())
        a, b = row.get("since_unix_ns"), row.get("until_unix_ns")
        if type(a) is not int or type(b) is not int or not 0 < a < b:
            raise Stop(f"unknown C8 approval shape: {path.name}")
        if a < int(hi) * 10**9 and int(lo) * 10**9 < b:
            raise Stop(f"overlaps C8 approval: {path.name}")


def c8_runner_alive():
    done = subprocess.run(["pgrep", "-f", "run-window-d1.sh|cohort-0343"], capture_output=True, text=True, check=False)
    return bool(done.stdout.strip())


def lock_cohort():
    import fcntl
    import stat

    fd = os.open(LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        attrs = os.fstat(fd)
        if not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_nlink != 1 or stat.S_IMODE(attrs.st_mode) != 0o600:
            raise Stop("unsafe C8 lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


def save_state(status, **fields):
    data = {"status": status, "observed": datetime.now(UTC).isoformat(), "window": [START, END], **fields}
    tmp = ROOT / "state.pending"
    with tmp.open("x") as stream:
        json.dump(data, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(ROOT / "state.json")
    print(json.dumps(data), flush=True)


def scheduled(accept_auth):
    sys.path.insert(0, str(HERE.parent))
    import torch_pair

    now = time.time()
    if now < epoch(START):
        print("Early invocation; no claim, lock or provider operations", flush=True)
        return 0
    try:
        with (ROOT / "claim.json").open("x") as claim:
            json.dump({"claimed_unix": now, "pid": os.getpid()}, claim)
            claim.flush()
            os.fsync(claim.fileno())
    except FileExistsError:
        print("Prior attempt retained; no replay", flush=True)
        return 0
    try:
        pins = json.loads((ROOT / "pins.json").read_text())
        verify_pins(pins)
        admit_window(now, START, END, torch_pair.C8_RESERVED if C8_INTERLOCK else ())
        marker = "c6-" + uuid.uuid4().hex[:12]
        cloud = SdkCloud(marker, AUTH_WARNINGS if accept_auth else ())
        while True:  # read-only observation; nothing is created before admission
            try:
                warnings = cloud.preflight()
                break
            except (RuntimeError, subprocess.SubprocessError, Stop) as error:
                print(f"Admission refused: {type(error).__name__}: {error}", flush=True)
                if time.time() + 120 > epoch(END) - MIN_REMAINING_S:
                    raise
                time.sleep(120)
        if C8_INTERLOCK and c8_runner_alive():
            raise Stop("a C8 cohort window runner is still active")
        fd = None
        try:
            verify_pins(pins)
            end = admit_window(time.time(), START, END, torch_pair.C8_RESERVED if C8_INTERLOCK else ())
            out = ROOT / "campaign"
            out.mkdir(mode=0o700)
            tar = out / "palimpsest-src.tar"
            subprocess.run(["git", "-C", str(WORKTREE), "archive", "--format=tar", "-o", str(tar), SOURCE_COMMIT], check=True)
            save_state("running", marker=marker, warnings=warnings, source_tar_sha256=digest(tar))
            status, detail = Campaign(cloud, Remote, out, marker=marker, end=end, source_tar=tar).run()
            save_state(status, marker=marker, detail=detail)
            return 0 if status == "complete" else 2
        finally:
            if fd is not None:
                os.close(fd)
    except (Stop, RuntimeError, subprocess.SubprocessError, OSError, ValueError) as error:
        save_state("held_or_unverified", category=type(error).__name__, detail=str(error)[:400],
                   campaign_started=(ROOT / "campaign/ledger.jsonl").exists())
        return 2


def adopt_existing():
    """Continue the claimed campaign on its surviving VM after a crash in cleanup; never provisions anything new."""
    out = ROOT / "campaign"
    state = json.loads((ROOT / "state.json").read_text())
    if state.get("status") != "running":
        raise SystemExit("only a crashed running campaign can be adopted")
    verify_pins(json.loads((ROOT / "pins.json").read_text()))
    cloud = SdkCloud(state["marker"], AUTH_WARNINGS)
    owned = cloud.list_owned()
    if len(owned["servers"]) != 1 or len(owned["volumes"]) != 2:
        raise SystemExit(f"unexpected owned resources: {owned}")
    status, detail = Campaign(cloud, Remote, out, marker=state["marker"], end=epoch(END), source_tar=out / "palimpsest-src.tar",
                              run_id="r2").run(adopt=True)
    save_state(status, marker=state["marker"], detail=detail, adopted=True)
    return 0 if status == "complete" else 2


def main(argv):
    os.umask(0o077)
    os.environ.setdefault("OS_CLIENT_CONFIG_FILE", str(Path.home() / "code/palimpsest/clouds.yaml"))
    if argv == ["--write-pins"]:
        with (ROOT / "pins.json").open("x") as stream:
            json.dump(pin_inputs(), stream, indent=2)
        return 0
    if argv == ["--verify-inputs"]:
        verify_pins(json.loads((ROOT / "pins.json").read_text()))
        print("Configuration and reservation checks passed; no provider calls")
        return 0
    if argv in ([], ["--accept-ceph-auth-warnings"]):
        return scheduled(bool(argv))
    if argv == ["--adopt-existing"]:
        return adopt_existing()
    raise SystemExit("unexpected argument")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
