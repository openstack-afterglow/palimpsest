"""Shared-storage benchmark: Cinder RBD vs Manila CephFS (native) vs Manila NFS (CephFS via NFS-Ganesha).

Tenant path: client VMs on the project network with a floating IP on private_provider, so storage
traffic crosses the Neutron router like an ordinary tenant workload. Clients are driven over SSH
through the jump host (ephemeral cloud-init key, console-pinned host key). Measures:

* Manila control plane: share create->available, access allow->active, delete->404 latency.
* Single-client data plane: fio seqwrite/seqread (1 MiB, QD16), randwrite/randread (4 KiB, QD32x4),
  plus a metadata workload (create/stat/unlink of small files); 3 rounds, rotated target order.
* Multi-client scaling: 1/2/4 clients concurrently (own file / own RBD volume), aggregate bandwidth/IOPS.

Every created object carries the campaign marker. Success: delete everything and verify 404.
Problem: delete VMs/FIP/SG only, keep volumes and shares for troubleshooting (owner policy 2026-12-18).
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = "a4da5d82465b44d5afda1dc0388b687d"
BASE_IMAGE = "2a57a904-fc77-46e6-851a-148e8cb0ca98"
NETWORK = "d28b092d-71aa-44e5-83ef-2d2ea1c8f3ce"
VOLUME_TYPE = "a8075c40-bb0e-4d23-bb63-c1174397e0f5"
FLAVOR = "20de6a71-1b81-4d7a-a36e-57f57bf218a7"  # cpu.8c_16g
SHARE_TYPE = "cephfs"
EXTERNAL_NAME = "private_provider"
JUMP = "wireguard-dmslab"
JUMP_SOURCE = "172.30.0.50/32"
CLIENTS = 4
DIAG_MAX_BYTES = 256 * 1024  # console tail kept per server for failure diagnostics
GUEST_DIAG_MAX_BYTES = 256 * 1024  # entire guest JSON, including escaping and metadata
GUEST_STREAM_MAX_BYTES = 12 * 1024  # per stdout/stderr JSON string (10 commands)
GUEST_DIAG_TIMEOUT_S = 15  # per SSH call, including connection setup
READINESS_STDERR_MAX_BYTES = 1024
GUEST_CHECKS = (
    ("cloud_init_status", "cloud-init status --long"),
    ("cloud_init_output", "sudo -n tail -n 300 /var/log/cloud-init-output.log"),
    ("cloud_init_warnings", "sudo -n grep -iE 'error|fail|warn' /var/log/cloud-init.log | tail -n 100"),
    ("packages", "dpkg-query -W fio ceph-common nfs-common jq"),
    ("system_state", "systemctl is-system-running"),
    ("resolver", "cat /etc/resolv.conf"),
    ("addresses", "ip -br addr"),
    ("routes", "ip route"),
    ("apt_sources", "grep -rh ^deb /etc/apt/sources.list /etc/apt/sources.list.d/ 2>/dev/null; ls /etc/apt/sources.list.d/"),
    ("apt_simulation", "timeout 10 apt-get -s install fio"),
)
BOOT_GIB, RBD_GIB, SHARE_GIB = 20, 60, 400
TARGETS = ("rbd", "cephfs", "nfs")
ROUNDS = 3
SCALE_ROUNDS = 2
SCALE_COUNTS = (1, 2, 4)
RUNTIME_S = 60
CONTROL_SAMPLES = 5
AUTH_WARNINGS = ("AUTH_INSECURE_CLIENT_KEY_TYPE", "AUTH_INSECURE_KEYS_ALLOWED", "AUTH_INSECURE_KEYS_CREATABLE")
PROFILES = {
    "seqwrite": "--rw=write --bs=1M --iodepth=16 --numjobs=1 --size=8G",
    "seqread": "--rw=read --bs=1M --iodepth=16 --numjobs=1 --size=8G",
    "randwrite": "--rw=randwrite --bs=4k --iodepth=32 --numjobs=4 --size=2G --group_reporting",
    "randread": "--rw=randread --bs=4k --iodepth=32 --numjobs=4 --size=2G --group_reporting",
}
SCALE_PROFILES = ("seqwrite", "seqread", "randread")
QD_SWEEP = (1, 4, 16, 32)  # 4 KiB random read, numjobs=1, lead client, one pass per target (baseline template B2/C1)
HOSTKEY = re.compile(r"-----BEGIN SSH HOST KEY KEYS-----\s*(.*?)-----END SSH HOST KEY KEYS-----", re.S)
ED25519 = re.compile(r"^(ssh-ed25519 [A-Za-z0-9+/=]+)", re.M)
META_SCRIPT = r"""
import os, sys, time, json
d = sys.argv[1]; n = int(sys.argv[2]); os.makedirs(d, exist_ok=True)
payload = b"x" * 4096; out = {}
t = time.monotonic()
for i in range(n):
    with open(f"{d}/f{i}", "wb") as f: f.write(payload)
os.sync(); out["create_ops"] = n / (time.monotonic() - t)
os.system("echo 3 > /proc/sys/vm/drop_caches")
t = time.monotonic()
for i in range(n): os.stat(f"{d}/f{i}")
out["stat_ops"] = n / (time.monotonic() - t)
t = time.monotonic()
for i in range(n): os.unlink(f"{d}/f{i}")
os.sync(); out["unlink_ops"] = n / (time.monotonic() - t)
os.rmdir(d); print(json.dumps(out))
"""


class Stop(Exception):
    pass


class ShareError(Stop):
    def __init__(self, sid, message):
        super().__init__(message)
        self.sid = sid


def epoch(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def host_key(console):
    block = HOSTKEY.search(console)
    key = ED25519.search(block.group(1)) if block else None
    if not key:
        raise Stop("ed25519 host key not found in console output")
    return key.group(1)


def user_data(public_key):
    return "#cloud-config\n" + json.dumps({
        "users": [{"name": "sbop", "shell": "/bin/bash", "sudo": "ALL=(ALL) NOPASSWD:ALL", "lock_passwd": True,
                   "ssh_authorized_keys": [public_key]}],
        "ssh_pwauth": False, "disable_root": True,
        "package_update": True, "packages": ["fio", "ceph-common", "nfs-common", "jq"],
    })


def plan(seed=20261218):
    """Single-client rounds with rotated target order, then scaling blocks with shuffled client counts."""
    single = []
    for rnd in range(ROUNDS):
        order = TARGETS[rnd % 3:] + TARGETS[:rnd % 3]
        for target in order:
            single.append({"round": rnd, "target": target})
    scale = []
    for rnd in range(SCALE_ROUNDS):
        for target in TARGETS[rnd % 3:] + TARGETS[:rnd % 3]:
            counts = list(SCALE_COUNTS)
            random.Random(f"{seed}:{rnd}:{target}").shuffle(counts)
            for count in counts:
                scale.append({"round": rnd, "target": target, "clients": count})
    return single, scale


def fio_command(profile, path, name):
    return (f"sudo fio --name={name} --filename={path} --direct=1 --ioengine=libaio --time_based --runtime={RUNTIME_S} "
            f"--ramp_time=5 {PROFILES[profile]} --output-format=json")


def fio_summary(text):
    data = json.loads(text[text.index("{"):])
    job = data["jobs"][0]
    side = job["write"] if job["write"]["io_bytes"] > job["read"]["io_bytes"] else job["read"]
    pct = side.get("clat_ns", {}).get("percentile", {})
    return {"bw_mib_s": side["bw"] / 1024, "iops": side["iops"], "clat_p50_ms": pct.get("50.000000", 0) / 1e6,
            "clat_p95_ms": pct.get("95.000000", 0) / 1e6, "clat_p99_ms": pct.get("99.000000", 0) / 1e6, "io_bytes": side["io_bytes"], "jobs": len(data["jobs"])}


class Ledger:
    def __init__(self, path, marker):
        self.path, self.marker, self.lock = Path(path), marker, threading.Lock()

    def write(self, event, **fields):
        with self.lock, self.path.open("a") as stream:
            print(json.dumps({"event": event, "marker": self.marker, "time_ns": time.time_ns(), **fields}, sort_keys=True),
                  file=stream, flush=True)
            os.fsync(stream.fileno())


class Remote:
    def __init__(self, address, key, known_hosts):
        self.address = address
        proxy = f"ssh -oBatchMode=yes -W %h:%p {JUMP}"
        self.opts = ["-oBatchMode=yes", "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={known_hosts}",
                     "-oIdentitiesOnly=yes", f"-i{key}", "-oConnectTimeout=10", f"-oProxyCommand={proxy}"]

    def ssh(self, command, timeout=300):
        done = subprocess.run(["ssh", *self.opts, f"sbop@{self.address}", command], capture_output=True, timeout=timeout, check=False)
        return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")

    def must(self, command, timeout=300):
        code, out, err = self.ssh(command, timeout)
        if code:
            raise Stop(f"remote command failed ({code}): {command[:80]}: {err[-300:]}")
        return out


def diagnostic_tail(text, limit):
    if isinstance(text, bytes):  # TimeoutExpired may carry raw subprocess output
        text = text.decode("utf-8", "replace")
    text = text or ""
    tail = text[-limit:]
    while len(json.dumps(tail)) > limit:  # control characters and Unicode can expand on disk
        tail = tail[max(1, len(tail) // 2):]
    return tail, len(tail) < len(text)


class Bench:
    def __init__(self, cloud, remote_factory, out, *, marker, end, clock=time.time, sleep=time.sleep):
        self.cloud, self.remote_factory = cloud, remote_factory
        self.out, self.marker, self.end, self.clock, self.sleep = Path(out), marker, end, clock, sleep
        self.ledger = Ledger(self.out / "ledger.jsonl", marker)
        self.clients = []  # dicts: name, server, address, remote, rbd
        self.shares = {}  # proto -> {id, export}
        self.retain = set()  # problem artifacts kept even after a successful campaign
        self.nfs_mode = "manila"
        self.nfs_server = None
        self.sg = None
        self.key = None
        self.names = {}  # server id -> name, for diagnostics only
        self.diagnosed = set()
        self.readiness_failure = None

    def need(self, seconds):
        if self.end - self.clock() < seconds:
            raise Stop("window exhausted")

    # ---- diagnostics (best effort; never blocks or alters provisioning/cleanup) ----
    def diagnose(self, server, reason, name=None):
        """Save a server's console tail (<= DIAG_MAX_BYTES, mode 0600) and status/fault/host to the campaign dir; ledger the path.

        Read-only provider calls, no retries; any failure is ledgered best-effort and swallowed.
        """
        if server in self.diagnosed:
            return
        self.diagnosed.add(server)
        name = name or self.names.get(server) or str(server)
        try:
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name))[:80] or "server"
            record = {"server": server, "name": name, "reason": str(reason)[:300], "console_error": None, "info_error": None,
                      "info": None, "console_truncated": False}
            console = ""
            try:
                console = str(self.cloud.console(server) or "")
            except Exception as error:  # noqa: BLE001 - diagnostics must not raise
                record["console_error"] = f"{type(error).__name__}: {error}"[:300]
            data = console.encode("utf-8", "replace")
            if len(data) > DIAG_MAX_BYTES:
                data, record["console_truncated"] = data[-DIAG_MAX_BYTES:], True
            info_fn = getattr(self.cloud, "server_info", None)
            if info_fn is not None:
                try:
                    info = info_fn(server)
                    record["info"] = json.loads(json.dumps(info, default=str))
                except Exception as error:  # noqa: BLE001
                    record["info_error"] = f"{type(error).__name__}: {error}"[:300]
            path = self.out / f"diagnostics-{safe}.json"
            record["console_tail"] = data.decode("utf-8", "replace")
            blob = json.dumps(record, sort_keys=True, indent=1).encode()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(blob)
            os.chmod(path, 0o600)
            info = record["info"] if isinstance(record["info"], dict) else {}
            self.ledger.write("server_diagnostics", server=server, name=name, reason=record["reason"], file=str(path),
                              console_bytes=len(data), console_error=record["console_error"], status=info.get("status"),
                              fault=info.get("fault"), host=info.get("host"))
        except Exception as error:  # noqa: BLE001
            try:
                self.ledger.write("server_diagnostics_failed", server=server, error=f"{type(error).__name__}: {error}"[:300])
            except Exception:  # noqa: BLE001
                pass

    def diagnose_all(self, reason):
        try:
            servers = list(self.cloud.list_owned()["servers"])
        except Exception:  # noqa: BLE001
            servers = list(self.names)
        for server in servers:
            self.diagnose(server, reason)

    def diagnose_guest(self, client):
        """Collect bounded, read-only evidence over the existing SSH remote before Stop."""
        server, name = client["server"], client["name"]
        try:
            checks = {}
            cap = GUEST_STREAM_MAX_BYTES + 1  # extra byte exposes truncation
            for label, command in GUEST_CHECKS:
                # Bound both SSH streams at the guest and retain the probe's exit status.
                probe = f"{{ {command}; }} 2> >(tail -c {cap} >&2) | tail -c {cap}"
                code, stdout, stderr, error = None, "", "", None
                try:
                    code, stdout, stderr = client["remote"].ssh(f"bash -o pipefail -c {shlex.quote(probe)}", GUEST_DIAG_TIMEOUT_S)
                except subprocess.TimeoutExpired as exc:
                    stdout, stderr, error = exc.stdout, exc.stderr, "TimeoutExpired"
                except Exception as exc:  # noqa: BLE001 - continue to the next probe
                    error = f"{type(exc).__name__}: {exc}"[:300]
                stdout, stdout_truncated = diagnostic_tail(stdout, GUEST_STREAM_MAX_BYTES)
                stderr, stderr_truncated = diagnostic_tail(stderr, GUEST_STREAM_MAX_BYTES)
                checks[label] = {"command": command, "exit_code": code, "error": error, "stdout": stdout,
                                 "stderr": stderr, "stdout_truncated": stdout_truncated, "stderr_truncated": stderr_truncated}
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:80] or "server"
            path = self.out / f"diagnostics-{safe}-guest.json"
            blob = json.dumps({"server": server, "name": name, "checks": checks}, sort_keys=True).encode()
            if len(blob) > GUEST_DIAG_MAX_BYTES:
                raise ValueError("guest diagnostics exceeded size budget")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(blob)
            self.ledger.write("guest_diagnostics", server=server, name=name, file=str(path), file_bytes=len(blob))
        except Exception as error:  # noqa: BLE001 - never replace the readiness Stop
            try:
                self.ledger.write("guest_diagnostics_failed", server=server, name=name, error=f"{type(error).__name__}: {error}"[:300])
            except Exception:  # noqa: BLE001
                pass

    # ---- provisioning ---------------------------------------------------
    def provision(self):
        key = self.out / "id_ed25519"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", self.marker, "-f", str(key)], check=True)
        pub = (self.out / "id_ed25519.pub").read_text().strip()
        self.key, self.pub = key, pub
        sg = self.sg = self.cloud.security_group(f"{self.marker}-ssh", JUMP_SOURCE)
        self.ledger.write("security-group", id=sg)

        def one(i):
            name = f"{self.marker}-c{i}"
            boot = self.cloud.volume(f"{name}-boot", BOOT_GIB, BASE_IMAGE)
            rbd = self.cloud.volume(f"{name}-rbd", RBD_GIB, None)
            self.ledger.write("volume", id=boot, name=f"{name}-boot")
            self.ledger.write("volume", id=rbd, name=f"{name}-rbd")
            server = self.cloud.server(name, user_data(pub), [boot, rbd], sg)
            self.names[server] = name
            self.ledger.write("server", id=server, name=name)
            fip, address = self.cloud.floating_ip(self.marker, server)
            self.ledger.write("floating-ip", id=fip, address=address, server=server)
            return {"name": name, "server": server, "address": address, "rbd": rbd, "fip": fip}

        with ThreadPoolExecutor(CLIENTS) as pool:
            self.clients = list(pool.map(one, range(CLIENTS)))
        for client in self.clients:
            deadline = self.clock() + 900
            while True:
                try:
                    line = host_key(self.cloud.console(client["server"]))
                    break
                except Stop:
                    if self.clock() > deadline:
                        raise
                    self.sleep(10)
            known = self.out / f"known_hosts-{client['name']}"
            known.write_text(f"{client['address']} {line}\n")
            client["remote"] = self.remote_factory(client["address"], key, known)
        started = self.clock()
        for client in self.clients:
            deadline = self.clock() + 1200
            while True:
                try:
                    code, text, stderr = client["remote"].ssh("cloud-init status --wait >/dev/null; command -v fio && echo READY", 900)
                except subprocess.TimeoutExpired as error:
                    code, text, stderr = None, "", error.stderr
                if code == 0 and "READY" in text:
                    break
                if self.clock() > deadline:
                    snippet, _ = diagnostic_tail(stderr, READINESS_STDERR_MAX_BYTES)
                    if code is None:
                        outcome = "ssh_timeout"
                    elif code == 255 or code < 0:  # OpenSSH error or locally signaled process
                        outcome = "ssh_error"
                    else:
                        outcome = "ready_check_failed"
                    self.readiness_failure = {"name": client["name"], "ssh_exit_code": code, "stderr": snippet,
                                              "outcome": outcome}
                    self.diagnose_guest(client)
                    self.diagnose(client["server"], "not ready over SSH", client["name"])
                    raise Stop(f"{client['name']} not ready over SSH")
                self.sleep(15)
            self.ledger.write("client_ready", name=client["name"], address=client["address"],
                              ready_after_s=round(self.clock() - started, 1))

    def manila_failure(self, proto, error):
        self.retain.add(error.sid)
        self.ledger.write("manila_unavailable", proto=proto, share=error.sid, detail=str(error),
                          messages=self.cloud.share_messages(error.sid))

    def control_plane(self):
        """Manila latency samples on small throwaway shares, then the two measured shares."""
        for proto in ("CEPHFS", "NFS"):
            for i in range(CONTROL_SAMPLES):
                self.need(1800)
                try:
                    sid, export, create_s = self.cloud.share(f"{self.marker}-cp-{proto.lower()}-{i}", proto, 1)
                except ShareError as error:
                    if proto == "CEPHFS":
                        raise
                    self.manila_failure(proto, error)
                    self.nfs_mode = "vm"
                    break
                kind, to = ("cephx", f"{self.marker}-cp{i}") if proto == "CEPHFS" else ("ip", self.clients[0]["address"])
                rule, _, allow_s = self.cloud.allow(sid, kind, to)
                deny_s = self.cloud.deny(sid, rule)
                delete_s = self.cloud.delete_share(sid)
                self.ledger.write("control", proto=proto, sample=i, create_s=create_s, allow_s=allow_s, deny_s=deny_s,
                                  delete_s=delete_s, export=export)
        for proto in ("CEPHFS", "NFS") if self.nfs_mode == "manila" else ("CEPHFS",):
            try:
                sid, export, create_s = self.cloud.share(f"{self.marker}-{proto.lower()}", proto, SHARE_GIB)
            except ShareError as error:
                if proto == "CEPHFS":
                    raise
                self.manila_failure(proto, error)
                self.nfs_mode = "vm"
                continue
            self.shares[proto] = {"id": sid, "export": export}
            self.ledger.write("share", proto=proto, id=sid, export=export, create_s=create_s)
        if self.nfs_mode == "vm":
            self.nfs_vm()

    def nfs_vm(self):
        """Fallback NFS target: kernel nfsd on a tenant VM backed by a Cinder RBD volume (not Manila)."""
        name = f"{self.marker}-nfs"
        boot = self.cloud.volume(f"{name}-boot", BOOT_GIB, BASE_IMAGE)
        data = self.cloud.volume(f"{name}-data", SHARE_GIB, None)
        self.cloud.allow_port(self.sg, 2049, "192.168.0.0/24")
        payload = user_data(self.pub).replace('"jq"]', '"jq", "nfs-kernel-server"]')
        server = self.cloud.server(name, payload, [boot, data], self.sg)
        self.names[server] = name
        fip, address = self.cloud.floating_ip(self.marker, server)
        private = self.cloud.private_ip(server)
        self.ledger.write("nfs_server", server=server, boot=boot, data=data, address=address, private=private)
        deadline = self.clock() + 900
        while True:
            try:
                line = host_key(self.cloud.console(server))
                break
            except Stop:
                if self.clock() > deadline:
                    raise
                self.sleep(10)
        known = self.out / "known_hosts-nfs"
        known.write_text(f"{address} {line}\n")
        remote = self.remote_factory(address, self.key, known)
        deadline = self.clock() + 1200
        while True:
            try:
                code, text, _ = remote.ssh("cloud-init status --wait >/dev/null; command -v exportfs && echo READY", 900)
            except subprocess.TimeoutExpired:
                code, text = 255, ""
            if code == 0 and "READY" in text:
                break
            if self.clock() > deadline:
                raise Stop("NFS server VM not ready")
            self.sleep(15)
        remote.must(f"dev=/dev/disk/by-id/virtio-{data[:20]}; test -b $dev; sudo blkid $dev && exit 3; "
                    "sudo mkfs.ext4 -q -E lazy_itable_init=0,lazy_journal_init=0 $dev && sudo mkdir -p /srv/nfs && sudo mount $dev /srv/nfs && "
                    "sudo chmod 1777 /srv/nfs && echo '/srv/nfs 192.168.0.0/24(rw,sync,no_root_squash,no_subtree_check)' | "
                    "sudo tee /etc/exports >/dev/null && sudo sed -i 's/^#\\? *RPCNFSDCOUNT=.*/RPCNFSDCOUNT=16/' /etc/default/nfs-kernel-server; "
                    "sudo systemctl restart nfs-kernel-server && sudo exportfs -ra && sudo exportfs -v", 900)
        self.nfs_server = {"server": server, "address": address, "private": private, "remote": remote}
        self.shares["NFS"] = {"id": None, "export": f"{private}:/srv/nfs"}

    def mount(self):
        cephfs, nfs = self.shares["CEPHFS"], self.shares["NFS"]
        _, key, allow_s = self.cloud.allow(cephfs["id"], "cephx", self.marker)
        self.ledger.write("access", proto="CEPHFS", allow_s=allow_s)
        for client in self.clients if self.nfs_mode == "manila" else ():
            rule, _, allow_s = self.cloud.allow(nfs["id"], "ip", client["address"])
            self.ledger.write("access", proto="NFS", client=client["name"], allow_s=allow_s)
        mons, path = cephfs["export"].rsplit(":/", 1)
        nfs_host, nfs_path = nfs["export"].split(":", 1)
        for client in self.clients:
            r = client["remote"]
            serial = client["rbd"][:20]
            r.must(f"dev=/dev/disk/by-id/virtio-{serial}; test -b $dev; sudo blkid $dev && exit 3; "
                   f"sudo mkfs.ext4 -q -E lazy_itable_init=0,lazy_journal_init=0 $dev && sudo mkdir -p /mnt/rbd && sudo mount $dev /mnt/rbd", 600)
            secret = shlex.quote(key)
            r.must(f"sudo mkdir -p /mnt/cephfs && umask 077 && echo {secret} | sudo tee /etc/ceph/sb.secret >/dev/null && "
                   f"sudo mount -t ceph {shlex.quote(mons)}:/{shlex.quote(path)} /mnt/cephfs -o name={self.marker},secretfile=/etc/ceph/sb.secret", 120)
            r.must(f"sudo mkdir -p /mnt/nfs && sudo mount -t nfs -o vers=4.1,proto=tcp {shlex.quote(nfs_host)}:{shlex.quote(nfs_path)} /mnt/nfs", 120)
            r.must(f"for m in rbd cephfs nfs; do sudo mkdir -p /mnt/$m/{client['name']}; done; sudo chmod 1777 /mnt/*/{client['name']}")
            mounts = r.must("findmnt -no SOURCE,FSTYPE,OPTIONS /mnt/rbd /mnt/cephfs /mnt/nfs")
            self.ledger.write("mounted", client=client["name"], nfs_mode=self.nfs_mode, mounts=mounts.strip().splitlines())

    # ---- measurement ----------------------------------------------------
    def fio(self, client, target, profile, tag):
        path = f"/mnt/{target}/{client['name']}/{'seq' if profile.startswith('seq') else 'rand'}.dat"
        if "read" in profile:
            client["remote"].must("sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null")
        text = client["remote"].must(fio_command(profile, path, tag), RUNTIME_S + 600)
        return fio_summary(text)

    def single(self, steps):
        lead = self.clients[0]
        for step in steps:
            self.need(RUNTIME_S * 6 + 1800)
            for profile in ("seqwrite", "seqread", "randwrite", "randread"):
                result = self.fio(lead, step["target"], profile, f"{step['target']}-{profile}-r{step['round']}")
                self.ledger.write("single", **step, profile=profile, **result)
            meta = lead["remote"].must(f"sudo python3 -c {shlex.quote(META_SCRIPT)} /mnt/{step['target']}/{lead['name']}/meta 5000", 1800)
            self.ledger.write("metadata", **step, files=5000, **json.loads(meta.strip().splitlines()[-1]))

    def qd_sweep(self):
        lead = self.clients[0]
        for target in TARGETS:
            for qd in QD_SWEEP:
                self.need(RUNTIME_S * 2 + 1800)
                path = f"/mnt/{target}/{lead['name']}/rand.dat"
                lead["remote"].must("sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null")
                text = lead["remote"].must(
                    f"sudo fio --name=qd{qd} --filename={path} --direct=1 --ioengine=libaio --time_based --runtime={RUNTIME_S} "
                    f"--ramp_time=5 --rw=randread --bs=4k --iodepth={qd} --numjobs=1 --size=2G --output-format=json", RUNTIME_S + 600)
                self.ledger.write("qd_sweep", target=target, iodepth=qd, **fio_summary(text))

    def scale(self, steps):
        for step in steps:
            self.need(RUNTIME_S * 4 + 1800)
            group = self.clients[: step["clients"]]
            for profile in SCALE_PROFILES:  # seqread reads the file each client just wrote
                with ThreadPoolExecutor(len(group)) as pool:
                    rows = list(pool.map(lambda c, p=profile, t=step["target"]: self.fio(c, t, p, f"scale-{c['name']}"), group))
                self.ledger.write("scale", **step, profile=profile, per_client=rows,
                                  aggregate_bw_mib_s=sum(r["bw_mib_s"] for r in rows), aggregate_iops=sum(r["iops"] for r in rows))

    # ---- cleanup --------------------------------------------------------
    def cleanup(self, keep_storage):
        for client in self.clients:
            remote = client.get("remote")
            if remote is not None:
                try:
                    remote.ssh("sudo umount -l /mnt/nfs /mnt/cephfs /mnt/rbd", 120)
                except subprocess.SubprocessError:
                    pass
        owned = self.cloud.list_owned()
        if self.retain:
            self.ledger.write("problem_artifacts_retained", ids=sorted(self.retain))
            owned = {k: [i for i in v if i not in self.retain] for k, v in owned.items()}
        if keep_storage:
            self.ledger.write("storage_retained", volumes=owned["volumes"], shares=owned["shares"])
            owned["volumes"], owned["shares"] = [], []
        self.ledger.write("cleanup_begin", owned=owned)
        for kind in ("fips", "servers", "shares", "volumes", "sgs"):
            for ident in owned[kind]:
                self.cloud.delete(kind, ident)
        absent = {k: [self.cloud.absent(k, i) for i in owned[k]] for k in owned}
        self.ledger.write("cleanup_done", absent=absent)
        if not all(all(v) for v in absent.values()):
            raise Stop("cleanup could not verify 404 for every deleted resource")

    def run(self):
        status, detail = "complete", ""
        single, scale = plan()
        try:
            self.provision()
            self.control_plane()
            self.mount()
            self.single(single)
            self.qd_sweep()
            self.scale(scale)
        except Stop as error:
            status, detail = ("window_end" if "window exhausted" in str(error) else "stopped"), str(error)
        except (subprocess.SubprocessError, OSError, RuntimeError, TimeoutError, ValueError, KeyError) as error:
            status, detail = "failed", f"{type(error).__name__}: {error}"[:400]
        finally:
            if status not in ("complete", "window_end"):
                self.diagnose_all(detail or status)
            self.cleanup(keep_storage=status not in ("complete", "window_end"))
        extra = {"readiness_failure": self.readiness_failure} if self.readiness_failure is not None else {}
        self.ledger.write("final", status=status, detail=detail, **extra)
        return status, detail


class SdkCloud:
    def __init__(self, marker, auth_warnings=()):
        sys.path.insert(0, str(HERE))
        import openstack
        import rbd_pair

        self.rbd, self.marker, self.auth_warnings = rbd_pair, marker, tuple(auth_warnings)
        self.local = threading.local()
        self.openstack = openstack

    @property
    def c(self):
        if not hasattr(self.local, "conn"):
            conn = self.openstack.connect(connect_retries=8, cloud="openstack", interface="public", verify=True, api_timeout=60,
                                          block_storage_api_version="3.1")
            conn.authorize()
            if conn.current_project_id != PROJECT:
                raise Stop("project mismatch")
            self.local.conn = conn
        return self.local.conn

    def preflight(self):
        warnings = self.rbd.health(extra_warnings=self.auth_warnings)
        compute = self.c.compute.get_quota_set(PROJECT, usage=True)
        storage = self.c.block_storage.get_quota_set(PROJECT, usage=True)
        for name, quota, amount in (("instances", compute, CLIENTS), ("cores", compute, 8 * CLIENTS), ("ram", compute, 16384 * CLIENTS),
                                    ("volumes", storage, 2 * CLIENTS), ("gigabytes", storage, (BOOT_GIB + RBD_GIB) * CLIENTS)):
            limit, used = quota[name], quota.usage.get(name)
            if type(limit) is not int or type(used) is not int or (limit >= 0 and limit - used < amount):
                raise Stop(f"quota not available: {name}")
        return warnings

    def security_group(self, name, source):
        sg = self.c.network.create_security_group(name=name, description=f"{self.marker} storage bench")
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
        # NoValidHost (2026-12-18: 3 compute hosts down) is a definitive refusal: delete the
        # errored server (404 verified) and request again after 5 min, at most 6 times.
        for attempt in range(7):
            s = self.c.compute.create_server(name=name, networks=[{"uuid": NETWORK}], flavor_id=FLAVOR, block_device_mapping=mapping,
                                             user_data=base64.b64encode(data.encode()).decode(), security_groups=[{"name": sg}],
                                             metadata={"palimpsest_proof": self.marker})
            sid = str(uuid.UUID(s.id))
            try:
                self.rbd.until(lambda sid=sid: self.c.compute.get_server(sid), "active", 900)
                return sid
            except RuntimeError:
                fault = (self.c.compute.get_server(sid).fault or {}).get("message", "")
                if "No valid host" not in fault or attempt == 6:
                    raise
                self.c.compute.delete_server(sid, ignore_missing=False)
                self.rbd.absence(self.c.compute.get_server, sid)
                time.sleep(300)
        raise AssertionError("unreachable")

    def floating_ip(self, marker, server):
        ext = next(n for n in self.c.network.networks(is_router_external=True) if n.name == EXTERNAL_NAME)
        port = next(self.c.network.ports(device_id=server))
        fip = self.c.network.create_ip(floating_network_id=ext.id, port_id=port.id, description=f"{marker} storage bench")
        return fip.id, fip.floating_ip_address

    def console(self, server):
        return self.c.compute.get_server_console_output(server, length=300)["output"]

    def server_info(self, server):
        s = self.c.compute.get_server(server)
        return {"status": s.status, "vm_state": getattr(s, "vm_state", None), "task_state": getattr(s, "task_state", None),
                "power_state": getattr(s, "power_state", None), "fault": s.fault, "host": getattr(s, "hypervisor_hostname", None),
                "compute_host": getattr(s, "compute_host", None), "created_at": s.created_at, "updated_at": s.updated_at}

    def allow_port(self, sg, port, cidr):
        self.c.network.create_security_group_rule(security_group_id=sg, direction="ingress", ethertype="IPv4", protocol="tcp",
                                                  port_range_min=port, port_range_max=port, remote_ip_prefix=cidr)

    def private_ip(self, server):
        s = self.c.compute.get_server(server)
        return next(a["addr"] for net in s.addresses.values() for a in net if a.get("OS-EXT-IPS:type") == "fixed")

    def share_messages(self, sid):
        ep = self.c.shared_file_system.get_endpoint().rstrip("/")
        r = self.c.session.get(f"{ep}/messages?resource_id={sid}", headers={"X-OpenStack-Manila-API-Version": "2.37"})
        return [m.get("user_message") for m in r.json().get("messages", [])]

    def share(self, name, proto, size):
        m = self.c.shared_file_system
        start = time.monotonic()
        s = m.create_share(name=name, share_protocol=proto, size=size, share_type=SHARE_TYPE,
                           metadata={"palimpsest_proof": self.marker}, description=f"{self.marker} storage bench")
        sid = s.id
        deadline = time.monotonic() + 900
        while True:
            s = m.get_share(sid)
            if s.status == "available":
                break
            if s.status.startswith("error") or time.monotonic() > deadline:
                raise ShareError(sid, f"share {name} status {s.status}")
            time.sleep(1)
        elapsed = time.monotonic() - start
        exports = [e for e in m.export_locations(sid) if not getattr(e, "is_admin_only", False)]
        preferred = [e for e in exports if getattr(e, "preferred", False)] or exports
        return sid, preferred[0].path, elapsed

    def allow(self, sid, kind, to):
        m = self.c.shared_file_system
        start = time.monotonic()
        rule = m.create_access_rule(sid, access_type=kind, access_to=to, access_level="rw")
        deadline = time.monotonic() + 600
        while True:
            current = next((r for r in m.access_rules(m.get_share(sid)) if r.id == rule.id), None)
            if current is not None and current.state == "active":
                return rule.id, current.access_key, time.monotonic() - start
            if (current is not None and current.state == "error") or time.monotonic() > deadline:
                raise Stop(f"access rule {kind} not active")
            time.sleep(1)

    def deny(self, sid, rule):
        m = self.c.shared_file_system
        start = time.monotonic()
        m.delete_access_rule(rule, sid)
        deadline = time.monotonic() + 600
        while any(r.id == rule for r in m.access_rules(m.get_share(sid))):
            if time.monotonic() > deadline:
                raise Stop("access rule deny timeout")
            time.sleep(1)
        return time.monotonic() - start

    def delete_share(self, sid):
        start = time.monotonic()
        self.c.shared_file_system.delete_share(sid, ignore_missing=False)
        if not self.absent("shares", sid):
            raise Stop("share delete not confirmed")
        return time.monotonic() - start

    def list_owned(self):
        mine = lambda meta: (meta or {}).get("palimpsest_proof") == self.marker  # noqa: E731
        return {
            "fips": [f.id for f in self.c.network.ips() if f.project_id == PROJECT and self.marker in (f.description or "")],
            "servers": [s.id for s in self.c.compute.servers(details=True) if s.project_id == PROJECT and mine(s.metadata)],
            "shares": [s.id for s in self.c.shared_file_system.shares(details=True) if s.project_id == PROJECT and mine(s.metadata)],
            "volumes": [v.id for v in self.c.block_storage.volumes(details=True) if v.project_id == PROJECT and mine(v.metadata)],
            "sgs": [g.id for g in self.c.network.security_groups() if g.project_id == PROJECT and self.marker in (g.description or "")],
        }

    def delete(self, kind, ident):
        if kind == "fips":
            self.c.network.delete_ip(ident, ignore_missing=False)
        elif kind == "servers":
            self.c.compute.delete_server(ident, ignore_missing=False)
            self.rbd.absence(self.c.compute.get_server, ident)
        elif kind == "shares":
            self.c.shared_file_system.delete_share(ident, ignore_missing=False)
        elif kind == "volumes":
            self.rbd.until(lambda: self.c.block_storage.get_volume(ident), "available", 600)
            self.c.block_storage.delete_volume(ident, ignore_missing=False)
        else:
            self.c.network.delete_security_group(ident, ignore_missing=False)

    def absent(self, kind, ident):
        getter = {"fips": self.c.network.get_ip, "servers": self.c.compute.get_server, "shares": self.c.shared_file_system.get_share,
                  "volumes": self.c.block_storage.get_volume, "sgs": self.c.network.get_security_group}[kind]
        for _ in range(100):
            try:
                getter(ident)
            except self.openstack.exceptions.NotFoundException:
                return True
            time.sleep(3)
        return False


# ---- scheduled entry point -------------------------------------------------
ROOT = Path.home() / ".local/share/palimpsest-proofs/supplement-20261215/storage-20261219"
LOCK = Path("/private/tmp/palimpsest-cohort-0343-window.lock")
START, END = "2026-12-19T09:05:00Z", "2026-12-19T13:05:00Z"  # after the requested C8 window (22:30Z-09:00Z); disk-heavy
MIN_REMAINING_S = 3 * 3600


C8_APPROVALS = Path.home() / ".local/share/palimpsest-proofs/spec-goal-20261103/cohort-0343-20261210/window-approvals"


def c8_approval_overlap(start_s, end_s):
    """Refuse a disk-heavy run whose window overlaps any recorded C8 grant (same rule as the CUDA runner).

    The owner allowed only low-disk-load experiments alongside C8; this campaign is not one of them.
    """
    approvals = list(C8_APPROVALS.glob("*.json"))
    if not approvals:
        raise Stop("C8 approval inventory missing")
    for p in approvals:
        if p.is_symlink() or not p.is_file():
            raise Stop("unsafe C8 approval file")
        row = json.loads(p.read_bytes())
        lo, hi = row.get("since_unix_ns"), row.get("until_unix_ns")
        if row.get("schema") not in ("palimpsest.c8.window-approval.v1", "palimpsest.c8.window-approval.v2") \
                or type(lo) is not int or type(hi) is not int or not 0 < lo < hi:
            raise Stop(f"unknown C8 approval shape: {p.name}")
        if lo < int(end_s) * 10**9 and int(start_s) * 10**9 < hi:
            raise Stop(f"overlaps C8 approval: {p.name}")
PIN_FILES = ("storage_bench.py", "rbd_pair.py")


def _digest(path):
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _save(status, **fields):
    tmp = ROOT / "state.pending"
    with tmp.open("x") as stream:
        json.dump({"status": status, "observed": datetime.now(UTC).isoformat(), "window": [START, END], **fields}, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(ROOT / "state.json")


def _lock():
    import fcntl

    fd = os.open(LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def main(argv):
    os.umask(0o077)
    os.environ.setdefault("OS_CLIENT_CONFIG_FILE", str(Path.home() / "code/palimpsest/clouds.yaml"))
    pins = {name: _digest(HERE / name) for name in PIN_FILES}
    if argv == ["--write-pins"]:
        with (ROOT / "pins.json").open("x") as stream:
            json.dump(pins, stream, indent=2)
        return 0
    if argv == ["--verify-inputs"]:
        if pins != json.loads((ROOT / "pins.json").read_text()):
            raise SystemExit("pinned input changed")
        print("inputs verified; no provider calls")
        return 0
    if argv:
        raise SystemExit("unexpected argument")
    if time.time() < epoch(START):
        print("Early invocation; no claim, lock or provider operations", flush=True)
        return 0
    try:
        with (ROOT / "claim.json").open("x") as claim:
            json.dump({"claimed_unix": time.time(), "pid": os.getpid()}, claim)
    except FileExistsError:
        print("Prior attempt retained; no replay", flush=True)
        return 0
    latest = epoch(END) - MIN_REMAINING_S
    try:
        if pins != json.loads((ROOT / "pins.json").read_text()):
            raise Stop("pinned input changed; no automatic launch")
        c8_approval_overlap(epoch(START), epoch(END))
        fd = None
        while fd is None:
            fd = _lock()
            if fd is None:
                if time.time() + 60 > latest:
                    raise Stop("shared cohort lock still held at the latest admissible start")
                time.sleep(60)
        try:
            marker = "sb-" + uuid.uuid4().hex[:12]
            cloud = SdkCloud(marker, AUTH_WARNINGS)
            while True:
                try:
                    warnings = cloud.preflight()
                    break
                except (RuntimeError, subprocess.SubprocessError, Stop) as error:
                    print(f"Admission refused: {error}"[:300], flush=True)
                    if time.time() + 120 > latest:
                        raise
                    time.sleep(120)
            out = ROOT / "campaign"
            out.mkdir(mode=0o700)
            _save("running", marker=marker, warnings=warnings)
            status, detail = Bench(cloud, Remote, out, marker=marker, end=epoch(END)).run()
            _save(status, marker=marker, detail=detail)
            return 0 if status in ("complete", "window_end") else 2
        finally:
            os.close(fd)
    except (Stop, RuntimeError, subprocess.SubprocessError, OSError, ValueError) as error:
        _save("held_or_unverified", detail=f"{type(error).__name__}: {error}"[:400])
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
