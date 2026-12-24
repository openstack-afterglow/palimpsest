#!/usr/bin/env python3
"""In-container half of the oci-root carrier boot test: one VM network, stand-in services, QEMU.

Started by `scripts/run_oci_root_carrier_tcg.py` inside a container that has NET_ADMIN and
/dev/net/tun but no outside network. It builds what a Nova port gives a guest:

* a bridge with a tap device; dnsmasq hands out one address, a router, a name server and the
  classless route to 169.254.169.254 (DHCP option 121, as Neutron does);
* a stand-in Nova metadata service on 169.254.169.254:80 (user data and meta_data.json), which can
  answer 503 for a while or until told otherwise; dnsmasq can be started late, and restarted
  without its name service;
* a stand-in Hub on HTTPS with a certificate of the run's throwaway CA, serving the layer, result
  and restart-status routes of the instance-bootstrap API and logging every request. It can drop
  the reply to a stored result, hold every PUT unanswered, and after the capability's expiry it
  acknowledges only an identical replay of the stored result, as the Hub does for oci-root;
* QEMU x86_64 in full emulation (TCG, no KVM), serial console to a file, QMP for power button.

Each scenario records what was observed on the console, over SSH and in the Hub log into
`summary.json`. Nothing is assumed: a check passes only on text or state read back from the guest.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

GATEWAY = "10.77.0.1"
GUEST = "10.77.0.15"
METADATA = "169.254.169.254"
HUB_PORT = 8443
SSH = ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "LogLevel=ERROR"]


def sh(*argv: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv, check=check, text=True, capture_output=True, **kwargs)


class Evidence:
    def __init__(self, directory: Path):
        self.directory = directory
        self.checks: list[dict] = []
        self.facts: dict = {}
        self.lock = threading.Lock()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:2000]})
        print(("PASS " if ok else "FAIL ") + name + (" :: " + str(detail)[:300] if detail else ""), flush=True)
        return bool(ok)

    def log(self, name: str, record: dict) -> None:
        with self.lock, (self.directory / name).open("a") as stream:
            stream.write(json.dumps({"time": round(time.time(), 3), **record}, sort_keys=True) + "\n")

    def records(self, name: str) -> list[dict]:
        path = self.directory / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def save(self) -> bool:
        ok = bool(self.checks) and all(item["ok"] for item in self.checks)
        document = {"passed": ok, "facts": self.facts, "checks": self.checks}
        (self.directory / "summary.json").write_text(json.dumps(document, indent=1, sort_keys=True) + "\n")
        return ok


def network(evidence: Evidence, names: dict[str, str]) -> list[str]:
    """Build the bridge and return the dnsmasq command; `Services` decides when DHCP starts answering."""
    for argv in (
        ("ip", "link", "add", "br0", "type", "bridge"),
        ("ip", "addr", "add", GATEWAY + "/24", "dev", "br0"),
        ("ip", "addr", "add", METADATA + "/32", "dev", "br0"),
        ("ip", "tuntap", "add", "dev", "tap0", "mode", "tap"),
        ("ip", "link", "set", "tap0", "master", "br0"),
        ("ip", "link", "set", "tap0", "up"),
        ("ip", "link", "set", "br0", "up"),
    ):
        sh(*argv)
    argv = ["dnsmasq", "--keep-in-foreground", "--user=root", "--interface=br0", "--bind-interfaces"]
    argv += ["--no-resolv", "--no-hosts", "--dhcp-authoritative", "--dhcp-leasefile=/tmp/dnsmasq.leases"]
    argv += [
        f"--dhcp-range={GUEST},{GUEST},255.255.255.0,1h",
        f"--dhcp-option=3,{GATEWAY}",
        f"--dhcp-option=6,{GATEWAY}",
    ]
    argv += [f"--dhcp-option=121,{METADATA}/32,{GATEWAY}", "--log-dhcp", "--log-queries"]
    argv += [f"--log-facility={evidence.directory / 'dnsmasq.log'}"]
    argv += [f"--address=/{name}/{address}" for name, address in names.items()]
    return argv


def serve_metadata(evidence: Evidence, case: Path, unavailable_seconds: float = 0) -> dict:
    """`unavailable_seconds`: answer 503 for that long, counted from the first request (review N1).

    Returns a switch: while its `outage` is true every request is answered 503 (review R3).
    """
    first: list[float] = []
    switch = {"outage": False}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            files = {"/openstack/latest/user_data": "user_data", "/openstack/latest/meta_data.json": "meta_data.json"}
            name = files.get(self.path)
            first.append(time.time())
            status = 200 if name else 404
            if time.time() - first[0] < unavailable_seconds or switch["outage"]:
                name, status = None, 503
            body = (case / name).read_bytes() if name else b""
            evidence.log("metadata.jsonl", {"path": self.path, "status": status, "from": self.client_address[0]})
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer((METADATA, 80), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return switch


class Hub:
    """The three guest routes of the instance-bootstrap API, with the Hub's status codes."""

    def __init__(self, evidence: Evidence, case: Path, settings: dict):
        self.evidence, self.case, self.settings = evidence, case, settings
        self.spec = json.loads((case / "user_data").read_text())["spec"]
        self.base = "/v1/instance-bootstrap/" + self.spec["instance_id"]
        self.layers = {
            layer["digest"]: case / "layers" / (layer["digest"].split(":")[1] + ".squashfs")
            for layer in self.spec["layers"]
        }
        self.result: bytes | None = None
        self.refuse_results = int(settings.get("refuse_results", 0))
        self.drop_result_ack = settings.get("mode") == "reboot"
        self.corrupt = settings.get("corrupt_layer")
        # Review N5: accept every PUT and never finish answering it, until `release` is set.
        self.stall_puts = bool(settings.get("stall_puts"))
        self.release = threading.Event()

    def start(self) -> None:
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def answer(self, status: int, body: bytes = b"", note: str = "") -> None:
                hub.evidence.log(
                    "hub.jsonl", {"method": self.command, "path": self.path, "status": status, "note": note}
                )
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def bearer(self) -> str:
                return (self.headers.get("Authorization") or "").removeprefix("Bearer ")

            def do_GET(self):
                digest = self.path.removeprefix(hub.base + "/layers/")
                if self.bearer() != hub.spec["capability"] or digest not in hub.layers:
                    return self.answer(404, note="capability or layer not found")
                data = hub.layers[digest].read_bytes()
                note = f"layer bytes={len(data)}"
                if hub.corrupt == digest:
                    middle = len(data) // 2
                    data = data[:middle] + bytes([data[middle] ^ 0xFF]) + data[middle + 1 :]
                    note += " CORRUPTED one byte (same length)"
                self.answer(200, data, note)

            def do_PUT(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if hub.stall_puts and not hub.release.is_set():
                    # Status -1 denotes a request that was read and is deliberately never answered in full.
                    hub.evidence.log(
                        "hub.jsonl",
                        {"method": "PUT", "path": self.path, "status": -1, "note": body.decode("utf-8", "replace")},
                    )
                    # Not silence but a reply that never ends: a byte every few seconds keeps each
                    # socket operation of the client within its own timeout, so only a deadline
                    # for the whole call can end it.
                    try:
                        self.wfile.write(b"HTTP/1.1 204 ")
                        self.wfile.flush()
                        while not hub.release.wait(5):
                            self.wfile.write(b"x")
                            self.wfile.flush()
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                if self.path == hub.base + "/result":
                    if self.bearer() != hub.spec["capability"]:
                        return self.answer(404, note="capability not found")
                    if time.time() >= hub.spec["expires_at"]:
                        # As the Hub does for an oci-root row (review N6): after the expiry only an
                        # identical replay of the stored result is acknowledged, and nothing changes.
                        if hub.result is not None and hub.result == body:
                            note = "identical replay after expiry " + body.decode("utf-8", "replace")
                            return self.answer(204, note=note)
                        return self.answer(404, note="capability expired")
                    if hub.refuse_results > 0:
                        hub.refuse_results -= 1
                        return self.answer(503, note="stand-in outage: " + body.decode("utf-8", "replace"))
                    if hub.result is not None and hub.result != body:
                        return self.answer(
                            409, note="already sealed; different body " + body.decode("utf-8", "replace")[:300]
                        )
                    replay = hub.result == body
                    hub.result = body
                    note = ("identical replay " if replay else "sealed ") + body.decode("utf-8", "replace")
                    if hub.drop_result_ack:
                        # Commit, then close without an HTTP response. Status 0 denotes no response.
                        self.close_connection = True
                        hub.evidence.log("hub.jsonl", {"method": "PUT", "path": self.path, "status": 0, "note": note})
                        return
                    return self.answer(204, note=note)
                if self.path == hub.base + "/restart-status":
                    restart = hub.spec.get("restart") or {}
                    if not restart or self.bearer() != restart.get("capability"):
                        return self.answer(404, note="restart capability not found")
                    return self.answer(204, note=body.decode("utf-8", "replace"))
                self.answer(404)

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.case / "tls/server.pem", self.case / "tls/server.key")
        server = http.server.ThreadingHTTPServer((GATEWAY, HUB_PORT), Handler)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def puts(self, suffix: str) -> list[dict]:
        return [r for r in self.evidence.records("hub.jsonl") if r["method"] == "PUT" and r["path"].endswith(suffix)]

    def gets(self) -> list[dict]:
        return [r for r in self.evidence.records("hub.jsonl") if r["method"] == "GET"]


class Dhcp:
    """dnsmasq, started at once or later: a port whose DHCP answers late is one of the cases."""

    def __init__(self, argv: list[str]):
        self.argv = argv
        self.process: subprocess.Popen | None = None

    def start(self, *, dns: bool = True) -> None:
        """`dns=False`: DHCP only. Nothing listens on port 53, so every name lookup fails (review R2)."""
        if self.process is None:
            self.process = subprocess.Popen(self.argv + ([] if dns else ["--port=0"]))

    def kill(self) -> None:
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            self.process = None


class Machine:
    """One QEMU process per boot of the same disk."""

    def __init__(self, evidence: Evidence, disk: Path, bus: str, memory: int):
        self.evidence, self.disk, self.bus, self.memory = evidence, disk, bus, memory
        self.boots = 0
        self.process: subprocess.Popen | None = None
        self.console = Path()
        self.started = 0.0
        # Where this boot's part of the shared service logs begins: a later boot must be judged by
        # what it did itself, not by what an earlier boot of the same case left in the logs.
        self.lease_offset = 0
        self.metadata_offset = 0

    def boot(self) -> None:
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError("previous QEMU still running")
        self.boots += 1
        self.console = self.evidence.directory / f"console-boot{self.boots}.log"
        lease = self.evidence.directory / "dnsmasq.log"
        self.lease_offset = lease.stat().st_size if lease.exists() else 0
        self.metadata_offset = len(self.evidence.records("metadata.jsonl"))
        qmp = "/tmp/qmp.sock"
        if os.path.exists(qmp):
            os.unlink(qmp)
        argv = [
            "qemu-system-x86_64",
            "-machine",
            "pc",
            "-accel",
            "tcg",
            "-cpu",
            "max",
            "-smp",
            "1",
            "-m",
            str(self.memory),
        ]
        argv += ["-nodefaults", "-display", "none", "-no-reboot", "-rtc", "base=utc"]
        argv += ["-serial", f"file:{self.console}", "-qmp", f"unix:{qmp},server=on,wait=off"]
        argv += ["-drive", f"if=none,id=d0,file={self.disk},format=raw"]
        if self.bus == "virtio-scsi":
            argv += ["-device", "virtio-scsi-pci,id=scsi0", "-device", "scsi-hd,drive=d0,bus=scsi0.0"]
        else:
            argv += ["-device", "virtio-blk-pci,drive=d0"]
        argv += ["-netdev", "tap,id=n0,ifname=tap0,script=no,downscript=no"]
        argv += ["-device", "virtio-net-pci,netdev=n0,mac=52:54:00:77:00:15"]
        self.started = time.time()
        self.process = subprocess.Popen(
            ["nice", "-n", "10", *argv], stderr=(self.evidence.directory / f"qemu-boot{self.boots}.stderr").open("w")
        )
        self.evidence.facts.setdefault("qemu_argv", argv)

    def text(self) -> str:
        return self.console.read_text(errors="replace") if self.console.exists() else ""

    def lease_log(self) -> str:
        """dnsmasq's DHCP and DNS log since this boot started."""
        path = self.evidence.directory / "dnsmasq.log"
        return path.read_bytes()[self.lease_offset :].decode(errors="replace") if path.exists() else ""

    def metadata_paths(self, status: int = 200) -> list[str]:
        """Metadata paths answered with `status` since this boot started."""
        records = self.evidence.records("metadata.jsonl")[self.metadata_offset :]
        return [record["path"] for record in records if record["status"] == status]

    def lines(self, event: str) -> list[str]:
        return [line.strip() for line in self.text().splitlines() if line.startswith("palimpsest-init: " + event)]

    def wait(self, pattern: str, seconds: float) -> re.Match | None:
        """Wait for a console pattern until timeout or QEMU exit."""
        until = time.time() + seconds
        compiled = re.compile(pattern, re.M)
        while time.time() < until:
            found = compiled.search(self.text())
            if found:
                return found
            if self.process is not None and self.process.poll() is not None:
                return compiled.search(self.text())
            time.sleep(1)
        return None

    def qmp(self, *commands: str) -> list[dict]:
        replies = []
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(20)
            connection.connect("/tmp/qmp.sock")
            stream = connection.makefile("rw")
            json.loads(stream.readline())
            for command in ("qmp_capabilities", *commands):
                stream.write(json.dumps({"execute": command}) + "\n")
                stream.flush()
                while True:
                    reply = json.loads(stream.readline())
                    if "return" in reply or "error" in reply:
                        replies.append(reply)
                        break
        return replies

    def exited(self, seconds: float) -> bool:
        try:
            self.process.wait(seconds)
            return True
        except subprocess.TimeoutExpired:
            return False

    def kill(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait()


class Guest:
    """SSH as root with the run's throwaway key, pinned to the host key printed on the console."""

    def __init__(self, evidence: Evidence, case: Path):
        self.evidence, self.key = evidence, "/tmp/ssh-key"
        shutil.copyfile(case / "ssh/id_ed25519", self.key)
        os.chmod(self.key, 0o600)
        self.known = "/tmp/known_hosts"

    def identity(self, case: Path, name: str) -> str:
        """Another private key of the case (`ssh-next`, `ssh-user`), usable as `run(..., key=)`."""
        path = f"/tmp/ssh-key-{name}"
        shutil.copyfile(case / name / "id_ed25519", path)
        os.chmod(path, 0o600)
        return path

    def pin(self, machine: Machine) -> str | None:
        lines = machine.lines("ssh-host-key")
        if not lines:
            return None
        found = re.search(r"fingerprint=(\S+) key=(\S+ \S+)", lines[-1])
        Path(self.known).write_text(f"{GUEST} {found[2]}\n")
        return found[1]

    def run(
        self, command: str, *, options: tuple[str, ...] = (), timeout: float = 180, key: str | None = None
    ) -> subprocess.CompletedProcess:
        argv = [*SSH, "-i", key or self.key, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes"]
        argv += ["-o", f"UserKnownHostsFile={self.known}", *options, f"root@{GUEST}", command]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            done = subprocess.CompletedProcess(argv, 124, "", "ssh timed out")
        self.evidence.log(
            "ssh.jsonl",
            {
                "command": command,
                "identity": os.path.basename(key or self.key),
                "options": list(options),
                "status": done.returncode,
                "stdout": done.stdout[-4000:],
                "stderr": done.stderr[-2000:],
            },
        )
        return done


# A running workload can create a new zombie between any two instructions. Track one deliberately
# orphaned process through adoption and exit instead of sampling that race.
ORPHAN = r"""set -eu
for n in $(seq 1 30); do [ "$(cat /srv/app/orphans 2>/dev/null || echo 0)" -ge 3 ] && break; sleep 1; done
[ "$(cat /srv/app/orphans)" -ge 3 ]
p=$(sh -c 'sleep 8 </dev/null >/dev/null 2>&1 & echo $!')
parent=$(awk '/^PPid:/ {print $2}' "/proc/$p/status")
printf 'orphan pid=%s parent=%s\n' "$p" "$parent"
[ "$parent" = 1 ]
for n in $(seq 1 15); do
  if [ ! -e "/proc/$p" ]; then echo 'adopted orphan reaped'; exit 0; fi
  sleep 1
done
cat "/proc/$p/status" 2>/dev/null || :
exit 1"""
# A well-formed public key with a constant payload: "a key the user added". No private key exists.
USER_KEY = (
    "ssh-ed25519 "
    + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"u" * 32).decode()
    + " added@by-the-user"
)
READY = r"^palimpsest-init: result status=ready code=- delivered=1"
FAILED = r"^palimpsest-init: failed stage=(\S+) code=(\S+)"


def boot_ready(evidence: Evidence, machine: Machine, label: str, seconds: float = 900) -> bool:
    machine.boot()
    found = machine.wait(READY + "|" + FAILED, seconds)
    took = round(time.time() - machine.started, 1)
    evidence.facts[f"{label}_seconds_to_result"] = took
    return evidence.check(
        f"{label}: guest reported ready",
        bool(found) and "status=ready" in found[0],
        f"{took}s {found[0] if found else machine.text()[-600:]}",
    )


def inspect_root(
    evidence: Evidence,
    machine: Machine,
    guest: Guest,
    label: str,
    os_id: str,
    *,
    metadata: tuple[str, ...] = ("user_data", "meta_data.json"),
    resolves_hub: bool = True,
    layers: int = 2,
    workload: str | None = "workload: pid",
) -> None:
    """Console and SSH evidence that the composed image is the root of PID 1, the workload and SSH.

    DHCP, DNS and metadata are judged by this boot's own part of the service logs. A reboot whose
    result is acknowledged reads only `meta_data.json`, and it resolves the Hub's name only when
    it still has a call to make (the restart-status report); the caller says which applies.
    """
    text = machine.text()
    lease = machine.lease_log()
    evidence.check(
        f"{label}: DHCP lease with classless route to metadata, in this boot",
        f"DHCPACK(br0) {GUEST}" in lease and "classless-static-route" in lease,
        re.findall(r".*DHCPACK.*", lease)[-1:],
    )
    evidence.check(f"{label}: console shows network up", bool(machine.lines("network")), machine.lines("network"))
    served = machine.metadata_paths()
    evidence.check(
        f"{label}: metadata served {' and '.join(metadata)} in this boot",
        {path.rsplit("/", 1)[1] for path in served} == set(metadata),
        served,
    )
    if resolves_hub:
        evidence.check(
            f"{label}: Hub name resolved through the DHCP name server, in this boot",
            "query[A] hub.palimpsest.test" in lease,
            "",
        )
    fingerprint = guest.pin(machine)
    evidence.check(
        f"{label}: console printed SSH availability and host key",
        bool(fingerprint) and bool(machine.lines("ssh available=1")),
        machine.lines("ssh"),
    )
    evidence.facts[f"{label}_host_key"] = fingerprint
    done = guest.run("cat /etc/os-release; echo ---; cat /proc/1/mountinfo | head -40")
    evidence.check(f"{label}: SSH key login as root", done.returncode == 0, done.stderr)
    evidence.check(f"{label}: SSH session sees the image's os-release", f"ID={os_id}" in done.stdout, done.stdout[:300])
    done = guest.run(
        "id -u; readlink /proc/self/exe >/dev/null; stat -c '%d:%i' / /proc/1/root/ /proc/self/root/; awk '$5==\"/\"{print $9, $5}' /proc/self/mountinfo; awk '$5==\"/\"{print $9, $5}' /proc/1/mountinfo"
    )
    lines = done.stdout.split()
    evidence.check(
        f"{label}: SSH session root is PID 1's root and it is overlay",
        done.returncode == 0
        and lines[:1] == ["0"]
        and len(set(lines[1:4])) == 1
        and done.stdout.count("overlay /") == 2,
        done.stdout + done.stderr,
    )
    done = guest.run(r"""
set -eu
parent() { awk '/^PPid:/ {print $2}' "/proc/$1/status"; }
root_id() { stat -c %d:%i "/proc/$1/root/"; }
own=$(stat -c %d:%i /)
work=$(cat /srv/app/pid)
conn=$(parent "$$")
server=$(parent "$conn")
[ "$(parent "$work")" = 1 ]
[ "$(parent "$server")" = 1 ]
[ "$(readlink "/proc/$conn/exe")" = /.palimpsest/carrier/pal/bin/dropbear ]
[ "$(readlink "/proc/$server/exe")" = /.palimpsest/carrier/pal/bin/dropbear ]
for pid in 1 "$work" "$server" "$conn" "$$"; do
  actual=$(root_id "$pid")
  printf 'required pid=%s root=%s\n' "$pid" "$actual"
  [ "$actual" = "$own" ] || exit 1
 done
for p in /proc/[0-9]*; do
  # A kernel thread can retain an initramfs fs_struct; it executes no userspace image.
  # The kernel's explicit Kthread field, not a missing/intermittent cmdline, identifies it.
  if actual=$(root_id "${p##*/}" 2>/dev/null); then
    if [ "$actual" != "$own" ]; then
      if grep -q '^Kthread:[[:space:]]*1$' "$p/status" 2>/dev/null; then
        printf 'kernel-thread pid=%s root=%s\n' "${p##*/}" "$actual"
        continue
      fi
      printf 'unexpected root pid=%s root=%s\n' "${p##*/}" "$actual" >&2
      exit 1
    fi
    printf 'observed pid=%s root=%s\n' "${p##*/}" "$actual"
  else
    # Zombies and children that exited mid-scan have neither root nor a cmdline.
    [ -z "$(tr -d '\0' 2>/dev/null < "$p/cmdline")" ] || exit 1
  fi
 done
printf 'complete root=%s\n' "$own"
""")
    evidence.check(
        f"{label}: PID 1, the workload, the SSH server and the session all have that one root",
        done.returncode == 0 and done.stdout.count("required pid=") == 5 and "complete root=" in done.stdout,
        done.stderr + done.stdout,
    )
    evidence.check(
        f"{label}: SSH connections re-exec without ELF loader failure",
        bool(re.search(r"Child connection from " + re.escape(GATEWAY), machine.text()))
        and not re.search(r"fexecve failed|error while loading shared libraries", machine.text()),
    )
    done = guest.run(
        "cat /srv/app/layer2-marker /srv/app/layer3-marker 2>&1; grep -c . /srv/app/boots; mount | grep -c squashfs; grep overlay /proc/mounts | head -2"
    )
    evidence.check(
        f"{label}: files of every layer are visible and lowers are SquashFS",
        "layer2" in done.stdout and "layer3" in done.stdout and "lowerdir=" in done.stdout,
        done.stdout[-800:],
    )
    done = guest.run(
        "echo written-over-ssh-$$ > /from-ssh; sync; sleep 6; cat /srv/app/seen-from-ssh; cat /srv/app/heartbeat; cat /etc/hostname; cat /etc/resolv.conf"
    )
    evidence.check(
        f"{label}: workload sees a file written over SSH, SSH sees files written by the workload",
        done.stdout.startswith("written-over-ssh-") and GATEWAY in done.stdout,
        done.stdout,
    )
    evidence.check(
        f"{label}: digest verification lines for every layer",
        len(machine.lines("layer")) >= layers and all("verified=1" in line for line in machine.lines("layer")),
        machine.lines("layer"),
    )
    done = guest.run(
        "hostname; stat -c '%a %U %n' /.palimpsest/state/log /.palimpsest/state/log/workload.log; "
        "ls -l /dev/fd /dev/stdin /dev/stdout /dev/stderr; wc -c < /.palimpsest/state/log/workload.log; "
        "ulimit -n; ulimit -Hn; echo ---; tail -c 2000 /.palimpsest/state/log/workload.log"
    )
    name = (machine.lines("instance") or [""])[0]
    evidence.check(
        f"{label}: kernel host name, standard-stream links and open-file limits",
        done.returncode == 0
        and done.stdout.split("\n", 1)[0] == evidence.facts.get("hostname")
        and all(f"/dev/{link} -> /proc/self/fd" in done.stdout for link in ("fd", "stdin", "stdout", "stderr"))
        and "\n65536\n1048576\n---" in done.stdout,
        done.stdout[:900] + done.stderr + name,
    )
    if workload is not None:
        evidence.check(
            f"{label}: workload output is in the private log on the state partition, not on the console",
            "700 root /.palimpsest/state/log" in done.stdout
            and "600 root /.palimpsest/state/log/workload.log" in done.stdout
            and workload in done.stdout.split("---", 1)[-1]
            and workload not in text
            and bool(machine.lines("workload-log path=/.palimpsest/state/log/workload.log")),
            done.stdout[-600:],
        )
    evidence.check(
        f"{label}: no kernel panic or Python traceback on the console",
        "Kernel panic" not in text and "Traceback" not in text,
        "",
    )


def measure(evidence: Evidence, guest: Guest, label: str) -> None:
    done = guest.run(
        "grep -E 'VmRSS|VmHWM|VmSize|RssAnon|RssFile' /proc/1/status; cat /proc/1/comm; grep -E 'MemTotal|MemAvailable' /proc/meminfo; df -k /.palimpsest/state / | tail -2"
    )
    found = re.search(r"VmRSS:\s+(\d+) kB", done.stdout)
    evidence.facts[f"{label}_pid1_status"] = done.stdout
    if found:
        evidence.facts[f"{label}_pid1_rss_kib"] = int(found[1])
    evidence.check(f"{label}: PID 1 resident memory measured in the guest", bool(found), done.stdout)


def scenario_lifecycle(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    os_id = settings["os_id"]
    if not boot_ready(evidence, machine, "boot1"):
        return
    result = hub.puts("/result")
    evidence.check(
        "boot1: Hub sealed one ready result",
        len(result) == 1 and result[0]["status"] == 204 and '"status":"ready"' in result[0]["note"],
        result,
    )
    evidence.check(
        "boot1: every layer fetched over HTTPS exactly once",
        [r["status"] for r in hub.gets()] == [200] * len(hub.layers),
        hub.gets(),
    )
    grown = machine.lines("state device")
    evidence.check(
        "boot1: state partition grown to the volume",
        bool(grown) and int(re.search(r"bytes=(\d+)", grown[0])[1]) > 3 * 1024**3,
        grown,
    )
    inspect_root(evidence, machine, guest, "boot1", os_id)
    measure(evidence, guest, "boot1")

    # Key-only: the server offers publickey and nothing else; another key is refused.
    done = guest.run(
        "true",
        options=(
            "-v",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "PreferredAuthentications=password,keyboard-interactive,none",
            "-o",
            "LogLevel=DEBUG1",
        ),
    )
    offered = re.findall(r"Authentications that can continue: (\S+)", done.stderr)
    evidence.check(
        "boot1: login without the key is refused and only publickey is offered",
        done.returncode == 255 and bool(offered) and set(offered) == {"publickey"},
        offered or done.stderr[-400:],
    )
    sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", "/tmp/other-key")
    other = subprocess.run(
        [
            *SSH,
            "-i",
            "/tmp/other-key",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={guest.known}",
            f"root@{GUEST}",
            "true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    evidence.check(
        "boot1: a key that Nova did not provide is refused",
        other.returncode == 255 and "Permission denied" in other.stderr,
        other.stderr[-300:],
    )
    done = guest.run("tty; echo $TERM", options=("-tt",))
    evidence.check(
        "boot1: an interactive session gets a terminal",
        done.returncode == 0 and "/dev/pts/" in done.stdout,
        done.stdout + done.stderr,
    )
    done = guest.run(
        "stat -c '%a %U %n' /root/.ssh /root/.ssh/authorized_keys /.palimpsest/state/ssh/host_ed25519 /.palimpsest/state /.palimpsest; wc -l < /root/.ssh/authorized_keys"
    )
    evidence.check(
        "boot1: key files have private modes",
        "700 root /root/.ssh" in done.stdout
        and "600 root /root/.ssh/authorized_keys" in done.stdout
        and "600 root /.palimpsest/state/ssh/host_ed25519" in done.stdout,
        done.stdout,
    )

    # A running workload can create a new zombie between any two instructions. Track one
    # deliberately orphaned process through adoption and exit instead of sampling that race.
    done = guest.run(ORPHAN)
    evidence.check(
        "boot1: PID 1 adopts and reaps a tracked orphan within the deadline",
        done.returncode == 0 and "adopted orphan reaped" in done.stdout,
        done.stdout + done.stderr,
    )

    # Restart policy: kill the command; PID 1 restarts it and tells the Hub.
    done = guest.run(
        "p=$(cat /srv/app/pid); kill -9 $p; echo killed $p; sleep 20; n=$(cat /srv/app/pid); echo now $n; kill -0 $n && echo alive; grep -c . /srv/app/boots"
    )
    restarted = hub.puts("/restart-status")
    states = [json.loads(r["note"])["state"] for r in restarted if r["status"] == 204]
    evidence.check(
        "boot1: killed command is restarted under unless-stopped",
        "alive" in done.stdout and done.stdout.split()[1] != done.stdout.split()[3],
        done.stdout,
    )
    evidence.check(
        "boot1: Hub received restart-status backoff then running with exit -9",
        states[:2] == ["backoff", "running"] and json.loads(restarted[0]["note"])["last_exit_code"] == -9,
        restarted,
    )
    evidence.check("boot1: the sealed result was not reopened by the restart", len(hub.puts("/result")) == 1, "")

    guest.run("echo kept-across-reboot > /root/persist; echo kept > /srv/app/persist; sync")
    # What a user does to a retained root: add a key of their own, and install a resolver that
    # replaces /etc/resolv.conf with a link to a file under /run (as systemd-resolved does).
    changed = guest.run(
        f"echo '{USER_KEY}' >> /root/.ssh/authorized_keys && "
        "ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf && readlink /etc/resolv.conf; sync"
    )
    evidence.check(
        "boot1: user added a key and linked /etc/resolv.conf away",
        changed.returncode == 0 and "stub-resolv.conf" in changed.stdout,
        changed.stdout + changed.stderr,
    )
    key_before = guest.run("sha256sum < /.palimpsest/state/ssh/host_ed25519").stdout.split()[:1]
    size_before = guest.run("df -k /.palimpsest/state | tail -1").stdout.split()[1:2]
    # ACPI power button, as Nova stop does.
    pressed = time.time()
    machine.qmp("system_powerdown")
    off = machine.exited(180)
    evidence.facts["boot1_seconds_power_button_to_off"] = round(time.time() - pressed, 1)
    evidence.check(
        "boot1: ACPI power button powers the guest off", off and machine.process.returncode == 0, machine.text()[-700:]
    )
    evidence.check(
        "boot1: console shows the press, the shutdown and a read-only state before power-off",
        bool(machine.lines("power-button pressed=1"))
        and bool(machine.lines("shutdown"))
        and bool(machine.lines("state readonly=1")),
        machine.lines("power-button") + machine.lines("shutdown") + machine.lines("state readonly"),
    )
    machine.kill()

    # Reboot on the same disk: retained layers, upper, host key; no download, no growth, no report.
    gets, results = len(hub.gets()), len(hub.puts("/result"))
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
    evidence.check(
        "boot2: reboot resumes with retained state",
        bool(found) and "resume=1" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 120)
    text = machine.text()
    evidence.check(
        "boot2: layers re-verified from the disk, not downloaded",
        len(hub.gets()) == gets
        and len(machine.lines("layer")) == len(hub.layers)
        and all("source=retained verified=1" in line for line in machine.lines("layer")),
        machine.lines("layer"),
    )
    evidence.check(
        "boot2: no growth and no second result",
        not machine.lines("state device") and len(hub.puts("/result")) == results and not machine.lines("result"),
        "",
    )
    evidence.check(
        "boot2: ext4 state was closed cleanly (no journal recovery)",
        "recovery complete" not in text and "EXT4-fs (" in text,
        re.findall(r".*EXT4-fs.*", text)[-3:],
    )
    fingerprint = guest.pin(machine)
    evidence.check(
        "boot2: same SSH host key as before the reboot",
        fingerprint == evidence.facts.get("boot1_host_key"),
        fingerprint,
    )
    done = guest.run("cat /root/persist /srv/app/persist /from-ssh; grep -c . /srv/app/boots; ls /.palimpsest/state")
    evidence.check(
        "boot2: files written before the reboot are still there (upper retained)",
        "kept-across-reboot" in done.stdout and "kept\n" in done.stdout and "written-over-ssh" in done.stdout,
        done.stdout,
    )
    key_after = guest.run("sha256sum < /.palimpsest/state/ssh/host_ed25519").stdout.split()[:1]
    size_after = guest.run("df -k /.palimpsest/state | tail -1").stdout.split()[1:2]
    evidence.check(
        "boot2: host key file and state size unchanged",
        bool(key_before) and key_after == key_before and bool(size_before) and size_after == size_before,
        f"{size_before} {size_after}",
    )
    # An acknowledged reboot reads only meta_data.json; this case has a restart policy, so it still
    # resolves the Hub's name for the restart-status report.
    inspect_root(evidence, machine, guest, "boot2", os_id, metadata=("meta_data.json",))
    measure(evidence, guest, "boot2")
    done = guest.run(
        "test ! -L /etc/resolv.conf && test -f /etc/resolv.conf && cat /etc/resolv.conf; "
        "cat /root/.ssh/authorized_keys; ls /run/systemd 2>&1 | head -2"
    )
    evidence.check(
        "boot2: the linked /etc/resolv.conf was replaced by a file, nothing was written through the link",
        f"nameserver {GATEWAY}" in done.stdout
        and "No such file" in done.stdout
        and not machine.lines("failed")
        and not machine.lines("identity-files"),
        done.stdout + done.stderr,
    )
    key = (case / "ssh/id_ed25519.pub").read_text().split()[1]
    evidence.check(
        "boot2: the key the user added is still authorized next to the Nova key",
        USER_KEY in done.stdout and key in done.stdout and done.stdout.count("ssh-ed25519 ") == 2,
        done.stdout[:600],
    )

    # A hard reset (no shutdown at all), then a third boot: the journal recovers and the state holds.
    guest.run("echo before-reset > /root/before-reset; sync")
    machine.kill()
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
    machine.wait(r"^palimpsest-init: ssh available=\d", 120)
    guest.pin(machine)
    done = guest.run("cat /root/before-reset /root/persist; cat /etc/os-release | grep ^ID=")
    evidence.facts["boot3_ext4_lines"] = re.findall(r".*EXT4-fs.*", machine.text())[-4:]
    evidence.check(
        "boot3: after a hard power cut the instance resumes with its state",
        bool(found)
        and "resume=1" in found[0]
        and "before-reset" in done.stdout
        and "kept-across-reboot" in done.stdout,
        (found[0] if found else "") + done.stdout + machine.text()[-400:],
    )
    machine.qmp("system_powerdown")
    evidence.check("boot3: power button powers off again", machine.exited(180), machine.text()[-300:])
    machine.kill()


def scenario_ready_only(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    if not boot_ready(evidence, machine, "boot1"):
        return
    inspect_root(evidence, machine, guest, "boot1", settings["os_id"])
    measure(evidence, guest, "boot1")
    done = guest.run(settings.get("probe", "true"))
    evidence.check(
        "boot1: image-specific probe over SSH",
        done.returncode == 0 and settings.get("probe_expect", "") in done.stdout,
        done.stdout[-600:] + done.stderr[-300:],
    )
    if settings["os_id"] == "ubuntu":
        setup = guest.run(r"""set -eu
cd /root/.ssh
cp -p authorized_keys authorized_keys.saved
cat > forced-probe <<'PROBE'
#!/bin/bash
set -eu
mv -f /root/.ssh/authorized_keys.saved /root/.ssh/authorized_keys
[[ $SSH_ORIGINAL_COMMAND == not-the-forced-command ]]
[[ ! -v LD_LIBRARY_PATH && ! -v LD_PRELOAD ]]
[[ $(readlink /proc/$$/exe) == /usr/bin/bash ]]
grep ' /usr/lib/.*libc.so.6' /proc/$$/maps
! grep -q '/.palimpsest/carrier' /proc/$$/maps || exit 1
printf 'image-forced-command-ok\n'
PROBE
chmod 700 forced-probe
sed 's|^|command="/bin/bash /root/.ssh/forced-probe" |' authorized_keys.saved > authorized_keys""")
        forced = guest.run("not-the-forced-command") if setup.returncode == 0 else setup
        evidence.check(
            "boot1: forced command runs with image bash and libc, without carrier loader environment",
            forced.returncode == 0 and "image-forced-command-ok" in forced.stdout,
            forced.stdout + forced.stderr,
        )
    machine.qmp("system_powerdown")
    evidence.check(
        "boot1: ACPI power button powers the guest off",
        machine.exited(180) and bool(machine.lines("state readonly=1")),
        machine.text()[-500:],
    )
    machine.kill()


def scenario_failure(evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict) -> None:
    """A first boot that must fail closed: console reason, error result if the Hub is reachable, hold."""
    machine.boot()
    found = machine.wait(READY + "|" + FAILED, 900)
    expected = settings["expect_code"]
    evidence.check(
        "boot1: fails closed with the expected console reason",
        bool(found) and found[0].endswith("code=" + expected) and f"stage={settings['expect_stage']}" in found[0],
        found[0] if found else machine.text()[-800:],
    )
    time.sleep(25)
    text = machine.text()
    evidence.check(
        "boot1: no workload, no SSH, no ready" + ("" if settings.get("after_switch") else ", no root switch"),
        (settings.get("after_switch") or not machine.lines("root"))
        and not machine.lines("command-start")
        and not machine.lines("ssh available=1")
        and "status=ready" not in text,
        "",
    )
    evidence.check(
        "boot1: PID 1 holds instead of exiting (QEMU still running, no panic)",
        machine.process.poll() is None and "Kernel panic" not in text and "Traceback" not in text,
        text[-300:],
    )
    # What a case says the console must and must not show before the failure (GPU carrier cases).
    for needle in settings.get("expect_console", []):
        evidence.check(f"boot1: the console shows {needle!r}", needle in text, text[-1200:])
    for pattern in settings.get("expect_console_pattern", []):
        evidence.check(f"boot1: the console matches {pattern!r}", bool(re.search(pattern, text)), text[-1200:])
    for needle in settings.get("forbid_console", []):
        evidence.check(f"boot1: the console does not show {needle!r}", needle not in text, text[-1200:])
    results = hub.puts("/result")
    if settings.get("expect_retry"):
        # Review R2: an unresolved name and an unreachable Hub are retried until the capability
        # expires; the failure comes at the expiry, not at the first attempt.
        retries = [line for line in machine.lines("retry") if "stage=" + settings["expect_retry"] in line]
        failed_at = evidence.directory.joinpath(f"console-boot{machine.boots}.log").stat().st_mtime
        evidence.facts["boot1_failed_seconds_before_expiry"] = round(hub.spec["expires_at"] - failed_at, 1)
        evidence.check(
            "boot1: the failure was retried with backoff and became final only at the bootstrap expiry",
            len(retries) >= 3 and -30 <= hub.spec["expires_at"] - failed_at <= 60,
            f"{retries} expiry-failure={round(hub.spec['expires_at'] - failed_at, 1)}s",
        )
    if settings.get("expect_report"):
        evidence.check(
            "boot1: Hub received exactly one error result naming the stage",
            len([r for r in results if r["status"] == 204]) == 1
            and '"status":"error"' in results[-1]["note"]
            and expected in results[-1]["note"],
            results,
        )
    else:
        evidence.check(
            "boot1: nothing reached the Hub", not evidence.records("hub.jsonl"), evidence.records("hub.jsonl")
        )
    refused = subprocess.run(
        [
            *SSH,
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=8",
            "-i",
            guest.key,
            f"root@{GUEST}",
            "true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    evidence.check("boot1: no SSH server on a held guest", refused.returncode == 255, refused.stderr[-200:])
    machine.kill()
    # The same volume again (Nova hard reboot): never a second attempt that could contradict the result.
    hub.corrupt = None
    before = len(hub.gets())
    machine.boot()
    found = machine.wait(READY + "|" + FAILED, 900)
    again = settings["expect_again"]
    evidence.check(
        "boot2: the next boot of that volume is " + again,
        bool(found) and (found[0].endswith("code=" + again) if again != "ready" else "status=ready" in found[0]),
        found[0] if found else machine.text()[-800:],
    )
    if again != "ready":
        evidence.check("boot2: no layer was fetched again", len(hub.gets()) == before, "")
        # A held PID 1 still obeys the power button, so a Nova stop does not run into its timeout.
        time.sleep(3)
        pressed = time.time()
        machine.qmp("system_powerdown")
        off = machine.exited(60)
        evidence.facts["boot2_seconds_power_button_to_off_while_held"] = round(time.time() - pressed, 1)
        evidence.check(
            "boot2: the held guest powers off when the power button is pressed",
            off and bool(machine.lines("power-button pressed=1 held=1")),
            machine.text()[-400:],
        )
    machine.kill()


def scenario_lost_report(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """A pending ready result is replayed across either an outage or a boot boundary."""
    machine.boot()
    found = machine.wait(r"^palimpsest-init: result status=ready code=- delivered=0|" + FAILED, 900)
    evidence.check(
        "boot1: ready decided but not acknowledged",
        bool(found) and "delivered=0" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 60)
    guest.pin(machine)
    done = guest.run("cat /.palimpsest/state/result.json; echo; ls /.palimpsest/state")
    evidence.check(
        "boot1: pending result is on the state partition without the capability",
        '"state":"pending"' in done.stdout and hub.spec["capability"] not in done.stdout and "boot.json" in done.stdout,
        done.stdout[:600],
    )
    mode = settings["mode"]
    if mode == "same-boot":
        found = machine.wait(r"^palimpsest-init: result status=ready code=- delivered=1 replayed=1", 240)
        evidence.check(
            "boot1: the identical result is replayed while serving and acknowledged",
            bool(found),
            machine.lines("result"),
        )
    else:
        machine.kill()  # Power loss with the result still pending.
        hub.drop_result_ack = False
        if settings.get("wait_for_expiry"):
            # Review N6: the Hub holds the result; the guest's next attempt comes after the expiry.
            remaining = hub.spec["expires_at"] + 3 - time.time()
            evidence.check("boot1: the result was decided and stored before the capability expired", remaining > 0)
            time.sleep(max(0.0, remaining))
            evidence.facts["boot2_started_seconds_after_expiry"] = round(time.time() - hub.spec["expires_at"], 1)
        before = len(hub.gets())
        machine.boot()
        found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
        evidence.check(
            "boot2: reboot with a pending result serves without deciding again",
            bool(found) and "resume=1" in found[0],
            found[0] if found else machine.text()[-600:],
        )
        machine.wait(r"^palimpsest-init: ssh available=\d", 120)
        guest.pin(machine)
        evidence.check(
            "boot2: sealed result replay required no download or second decision",
            before == len(hub.gets()) and not machine.lines("result status=ready"),
        )
    done = guest.run("cat /.palimpsest/state/result.json")
    evidence.check(
        "the result is acknowledged on the state partition", '"state":"acknowledged"' in done.stdout, done.stdout[:300]
    )
    puts = hub.puts("/result")
    acknowledged = [r["note"] for r in puts if r["status"] == 204]
    prior = [r["note"] for r in puts if r["status"] == (0 if mode == "reboot" else 503)]
    prefix = "sealed " if mode == "reboot" else "stand-in outage: "
    replay_prefix = "identical replay " if mode == "reboot" else "sealed "
    if settings.get("wait_for_expiry"):
        replay_prefix = "identical replay after expiry "
        evidence.check(
            "boot2: after the expiry the guest serves; nothing failed and nothing was stopped",
            not machine.lines("failed") and bool(machine.lines("command-start resume=1")),
            machine.lines("failed"),
        )
    # While serving, the first attempt is one request and later ones follow with a growing delay;
    # the power cut of the reboot case comes soon after the first.
    evidence.check(
        "the Hub acknowledged the byte-identical pending result",
        len(acknowledged) == 1
        and len(prior) >= (1 if mode == "reboot" else 3)
        and prior[0].startswith(prefix)
        and acknowledged[0] == replay_prefix + prior[0][len(prefix) :],
        puts,
    )
    machine.qmp("system_powerdown")
    evidence.check("power button powers off", machine.exited(180), machine.text()[-300:])
    machine.kill()


def scenario_no_ssh(evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict) -> None:
    """An image whose root account has no usable shell: the workload runs, SSH is not offered."""
    if not boot_ready(evidence, machine, "boot1"):
        return
    machine.wait(r"^palimpsest-init: ssh available=\d", 60)
    evidence.check(
        "boot1: console says why there is no SSH",
        bool(machine.lines("ssh available=0 reason=" + settings["expect_reason"])),
        machine.lines("ssh"),
    )
    refused = subprocess.run(
        [
            *SSH,
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=8",
            "-i",
            guest.key,
            f"root@{GUEST}",
            "true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    evidence.check(
        "boot1: nothing listens on port 22",
        refused.returncode == 255 and "refused" in refused.stderr.lower(),
        refused.stderr[-200:],
    )
    machine.qmp("system_powerdown")
    evidence.check("boot1: power button powers off", machine.exited(180), machine.text()[-300:])
    machine.kill()


def scenario_early_exit(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    machine.boot()
    found = machine.wait(r"^palimpsest-init: result status=\S+ code=\S+ delivered=1|" + FAILED, 180)
    reports = hub.puts("/result")
    expected = {"status": "error", "exit_code": 23, "error_code": "guest_execution_failed"}
    payloads = [json.loads(r["note"].removeprefix("sealed ")) for r in reports if r["status"] == 204]
    evidence.check(
        "boot1: workload exits during a successful probe; only exit 23 is reported, never ready",
        bool(found)
        and "status=error" in found[0]
        and len(reports) == len(payloads) == 1
        and all(payloads[0].get(k) == v for k, v in expected.items()),
        reports,
    )
    guest.pin(machine)
    probe = guest.run("test -f /run/probe-succeeded && ! kill -0 $(cat /run/early-pid) 2>/dev/null")
    evidence.check(
        "boot1: successful probe ran after workload exit; PID 1 still serves",
        probe.returncode == 0,
        probe.stdout + probe.stderr,
    )
    machine.qmp("system_powerdown")
    evidence.check("boot1: held guest powers off", machine.exited(180) and bool(machine.lines("state readonly=1")))


def scenario_slow_network(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """Review N1: DHCP that answers late and metadata that says 503 at first must not hold the guest."""
    machine.boot()
    found = machine.wait(r"^palimpsest-init: dhcp interface=\S+ bounded=1", 300)
    evidence.check("boot1: PID 1 started DHCP with a bounded wait (first boot)", bool(found), machine.text()[-300:])
    time.sleep(settings["dhcp_delay_seconds"])  # Longer than one udhcpc run without an offer.
    machine.dhcp.start()
    found = machine.wait(READY + "|" + FAILED, 900)
    evidence.check(
        "boot1: guest reported ready after the network came late",
        bool(found) and "status=ready" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    retries = machine.lines("retry")
    evidence.check(
        "boot1: DHCP was retried after a run without a lease",
        any("stage=network_dhcp" in line for line in retries) and f"DHCPACK(br0) {GUEST}" in machine.lease_log(),
        retries,
    )
    refused, served = machine.metadata_paths(503), machine.metadata_paths()
    evidence.check(
        "boot1: metadata answered 503 several times, was retried, then served both documents",
        len(refused) >= 3
        and any("stage=metadata" in line and "code=metadata_status" in line for line in retries)
        and {path.rsplit("/", 1)[1] for path in served} == {"user_data", "meta_data.json"},
        f"503={len(refused)} 200={served} {retries}",
    )
    evidence.check("boot1: nothing failed and nothing was held", not machine.lines("failed"), machine.lines("failed"))
    machine.wait(r"^palimpsest-init: ssh available=\d", 60)
    guest.pin(machine)
    done = guest.run("cat /etc/resolv.conf; cat /srv/app/heartbeat")
    evidence.check(
        "boot1: SSH works and the resolver came from the late lease",
        done.returncode == 0 and f"nameserver {GATEWAY}" in done.stdout,
        done.stdout + done.stderr,
    )
    machine.qmp("system_powerdown")
    evidence.check("boot1: power button powers off", machine.exited(180), machine.text()[-300:])
    machine.kill()


def scenario_silent_hub(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """Review N5: a Hub that accepts requests and never answers must not stop what PID 1 does."""
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=0|" + FAILED, 900)
    evidence.check(
        "boot1: workload started",
        bool(found) and "command-start" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    until = time.time() + 120
    while time.time() < until and not [r for r in hub.puts("/result") if r["status"] == -1]:
        time.sleep(1)
    held = [r for r in hub.puts("/result") if r["status"] == -1]
    evidence.check("boot1: the Hub holds the ready result without answering", bool(held), hub.puts("/result"))
    arrived = time.time()
    machine.wait(r"^palimpsest-init: ssh available=\d", 60)
    guest.pin(machine)
    # Everything below happens while at least one Hub call of PID 1 is hanging.
    done = guest.run(ORPHAN)
    evidence.check(
        "boot1: PID 1 adopts and reaps a tracked orphan while the Hub call hangs",
        done.returncode == 0 and "adopted orphan reaped" in done.stdout,
        done.stdout + done.stderr,
    )
    done = guest.run(
        "p=$(cat /srv/app/pid); kill -9 $p; echo killed $p; sleep 12; n=$(cat /srv/app/pid); echo now $n; kill -0 $n && echo alive"
    )
    words = done.stdout.split()
    evidence.check(
        "boot1: the killed command is restarted within 12 s while the Hub is silent",
        "alive" in words and len(words) >= 4 and words[1] != words[3],
        done.stdout + done.stderr,
    )
    evidence.check(
        "boot1: the restart-status report is held by the Hub too",
        any(r["status"] == -1 for r in hub.puts("/restart-status")),
        hub.puts("/restart-status"),
    )
    found = machine.wait(r"^palimpsest-init: hub-call timeout=1 seconds=30", max(5.0, arrived + 75 - time.time()))
    # PID 1 prints the timeout when it kills the call and the result line one loop step later,
    # after it collected the call: the console can be read between the two lines. Both are still
    # required, the second after the first and within ten seconds.
    undelivered = machine.wait(r"^palimpsest-init: result status=ready code=- delivered=0", 10) if found else None
    evidence.check(
        "boot1: the hanging call is ended at its 30 s deadline and the result stays undelivered",
        bool(found) and bool(undelivered) and undelivered.start() > found.start(),
        machine.lines("hub-call") + machine.lines("result"),
    )
    done = guest.run(
        # The workload rewrites the file every two seconds (`date > file`): a read can meet it empty.
        'beat() { for n in 1 2 3 4 5 6 7 8 9 10; do v=$(cat /srv/app/heartbeat); [ -n "$v" ] && break; sleep 0.2; done; echo $v; }; '
        "a=$(beat); sleep 5; b=$(beat); echo $a $b; "
        "grep -c 'workload: pid' /.palimpsest/state/log/workload.log; cat /.palimpsest/state/result.json"
    )
    words = done.stdout.split()
    evidence.check(
        "boot1: the workload keeps running, its output keeps reaching the log, the result is pending",
        len(words) >= 3 and words[0] != words[1] and int(words[2]) >= 2 and '"state":"pending"' in done.stdout,
        done.stdout[:400] + done.stderr,
    )
    evidence.check(
        "boot1: no request was answered so far",
        all(r["status"] == -1 for r in hub.puts("/result") + hub.puts("/restart-status")),
        "",
    )
    pressed = time.time()
    machine.qmp("system_powerdown")
    off = machine.exited(25)
    took = round(time.time() - pressed, 1)
    evidence.facts["boot1_seconds_power_button_to_off_with_silent_hub"] = took
    evidence.check(
        "boot1: the power button powers the guest off within 25 s although Hub calls hang",
        off
        and bool(machine.lines("power-button pressed=1"))
        and bool(machine.lines("shutdown"))
        and bool(machine.lines("state readonly=1")),
        f"{took}s " + machine.text()[-400:],
    )
    machine.kill()
    # The Hub answers again: the pending result of the first boot is delivered, byte for byte.
    hub.stall_puts = False
    hub.release.set()
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
    evidence.check(
        "boot2: resumes with the pending result", bool(found) and "resume=1" in found[0], machine.text()[-400:]
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 120)
    guest.pin(machine)
    done = guest.run("cat /.palimpsest/state/result.json")
    delivered = [r["note"] for r in hub.puts("/result") if r["status"] == 204]
    evidence.check(
        "boot2: the identical result is acknowledged once the Hub answers",
        '"state":"acknowledged"' in done.stdout and delivered == ["sealed " + held[0]["note"]],
        done.stdout[:300] + str(delivered)[:300],
    )
    machine.qmp("system_powerdown")
    evidence.check("boot2: power button powers off", machine.exited(180), machine.text()[-300:])
    machine.kill()


def scenario_dev_stdout(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """Review N3: a workload that writes to /dev/stdout and /dev/stderr, as root's image or as a user."""
    if not boot_ready(evidence, machine, "boot1"):
        return
    machine.wait(r"^palimpsest-init: ssh available=\d", 60)
    fingerprint = guest.pin(machine)
    evidence.check("boot1: SSH is available", bool(fingerprint) and bool(machine.lines("ssh available=1")))
    done = guest.run(settings["probe"])
    evidence.check(
        "boot1: image-specific probe over SSH",
        done.returncode == 0 and settings["probe_expect"] in done.stdout,
        done.stdout[-400:] + done.stderr[-300:],
    )
    done = guest.run(
        "ls -l /dev/fd /dev/stdin /dev/stdout /dev/stderr; echo ---; cat /.palimpsest/state/log/workload.log | tail -c 8000"
    )
    links, _, log = done.stdout.partition("---")
    evidence.check(
        "boot1: /dev has fd, stdin, stdout and stderr links into /proc/self/fd",
        all(f"/dev/{name} -> /proc/self/fd" in links for name in ("fd", "stdin", "stdout", "stderr")),
        links,
    )
    missing = [text for text in settings["expect_log"] if text not in log]
    evidence.check(
        "boot1: what the workload wrote through /dev/stdout and /dev/stderr is in the workload log",
        not missing,
        f"missing={missing} log={log[-1500:]}",
    )
    text = machine.text()
    evidence.check(
        "boot1: none of it is on the console, and nothing failed",
        not [item for item in settings["expect_log"] if item in text] and not machine.lines("failed"),
        "",
    )
    result = [r for r in hub.puts("/result") if r["status"] == 204]
    evidence.check(
        "boot1: Hub sealed one ready result", len(result) == 1 and '"status":"ready"' in result[0]["note"], result
    )
    machine.qmp("system_powerdown")
    evidence.check(
        "boot1: ACPI power button powers the guest off",
        machine.exited(180) and bool(machine.lines("state readonly=1")),
        machine.text()[-300:],
    )
    machine.kill()


def power_off(evidence: Evidence, machine: Machine, label: str, seconds: float = 180) -> None:
    machine.qmp("system_powerdown")
    evidence.check(
        f"{label}: power button powers off with the disk closed",
        machine.exited(seconds) and bool(machine.lines("state readonly=1")),
        machine.text()[-300:],
    )
    machine.kill()


def scenario_dns_outage(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """Review R2: on a reboot the name service fails at first. The instance must serve, not hold.

    `pending`: the first boot's result is still pending (its reply was dropped and the power cut);
    otherwise it is acknowledged and only restart reports still need the Hub.
    """
    pending = bool(settings.get("pending"))
    hub.drop_result_ack = pending
    machine.boot()
    first = r"^palimpsest-init: result status=ready code=- delivered=" + ("0" if pending else "1")
    found = machine.wait(first + "|" + FAILED, 900)
    evidence.check(
        "boot1: ready, " + ("decided but not acknowledged" if pending else "acknowledged"),
        bool(found) and "status=ready" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    evidence.check(
        "boot1: the Hub's name was resolved through the DHCP name server",
        "query[A] hub.palimpsest.test" in machine.lease_log(),
    )
    if pending:
        machine.kill()  # Power loss with the result still pending.
        hub.drop_result_ack = False
    else:
        power_off(evidence, machine, "boot1")
    # The reboot gets its lease, and no name service: nothing listens on port 53.
    machine.dhcp.kill()
    machine.dhcp.start(dns=False)
    puts_before = len(hub.puts(""))
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
    evidence.check(
        "boot2: the workload is started although the Hub's name does not resolve",
        bool(found) and "resume=1" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    evidence.check(
        "boot2: the console says the lookup failed and was deferred; nothing failed",
        len(machine.lines("origin resolved=0 deferred=1")) == 1 and not machine.lines("failed"),
        machine.lines("origin") + machine.lines("failed"),
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 120)
    guest.pin(machine)
    done = guest.run("cat /srv/app/pid; cat /.palimpsest/state/result.json")
    state = "pending" if pending else "acknowledged"
    evidence.check(
        f"boot2: SSH works, the workload runs and the result is still {state}",
        done.returncode == 0 and f'"state":"{state}"' in done.stdout,
        done.stdout[:300] + done.stderr[-200:],
    )
    if not pending:
        # A restart while the name is unresolved: the report cannot be sent, the restart happens.
        done = guest.run(
            "p=$(cat /srv/app/pid); kill -9 $p; echo killed $p; sleep 12; n=$(cat /srv/app/pid); echo now $n; kill -0 $n && echo alive"
        )
        words = done.stdout.split()
        evidence.check(
            "boot2: the killed command is restarted while the Hub's name is unresolved",
            "alive" in words and len(words) >= 4 and words[1] != words[3],
            done.stdout + done.stderr,
        )
    else:
        time.sleep(10)  # At least one replay attempt of the supervisor without a name service.
    evidence.check(
        "boot2: no request reached the Hub and no name was answered while the name service was down",
        len(hub.puts("")) == puts_before and "reply hub.palimpsest.test" not in machine.lease_log(),
        hub.puts("")[puts_before:],
    )
    # The name service returns. The calls that still need the Hub look the name up themselves.
    machine.dhcp.kill()
    machine.dhcp.start()
    restored = len(machine.lease_log())
    if pending:
        found = machine.wait(r"^palimpsest-init: result status=ready code=- delivered=1 replayed=1", 180)
        done = guest.run("cat /.palimpsest/state/result.json")
        acknowledged = [r["note"] for r in hub.puts("/result") if r["status"] == 204]
        dropped = [r["note"] for r in hub.puts("/result") if r["status"] == 0]
        evidence.check(
            "boot2: once the name resolves the pending result is replayed, acknowledged and recorded",
            bool(found)
            and '"state":"acknowledged"' in done.stdout
            and len(acknowledged) == 1
            and bool(dropped)
            and acknowledged[0] == "identical replay " + dropped[0].removeprefix("sealed "),
            machine.lines("result") + [done.stdout[:200]],
        )
    else:
        done = guest.run(
            "p=$(cat /srv/app/pid); kill -9 $p; echo killed $p; sleep 20; n=$(cat /srv/app/pid); echo now $n; kill -0 $n && echo alive"
        )
        until = time.time() + 90
        while time.time() < until and len(hub.puts("/restart-status")) == puts_before:
            time.sleep(1)
        reports = [r for r in hub.puts("")[puts_before:] if r["path"].endswith("/restart-status")]
        evidence.check(
            "boot2: once the name resolves a restart report reaches the Hub",
            "alive" in done.stdout.split() and bool(reports) and all(r["status"] == 204 for r in reports),
            done.stdout + str(reports)[:400],
        )
    evidence.check(
        "boot2: that lookup went to the DHCP name server after the root switch",
        "query[A] hub.palimpsest.test" in machine.lease_log()[restored:],
        "",
    )
    evidence.check("boot2: nothing failed", not machine.lines("failed"), machine.lines("failed"))
    power_off(evidence, machine, "boot2")


FILL = r"""set -u
a=$(df -k / | awk 'NR==2 {print $4}')
[ "$a" -gt 4096 ] && fallocate -l $((a - 2048))k /fill-large
dd if=/dev/zero of=/fill-rest bs=64k 2>/dev/null
sync
df -k / | awk 'NR==2 {print "available-kb=" $4}'
if echo probe > /.palimpsest/state/probe 2>/dev/null && [ -s /.palimpsest/state/probe ]; then echo state-writable; else echo state-full; fi
rm -f /.palimpsest/state/probe"""


def scenario_full_disk(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """Review R1: the Hub acknowledges while `result.json` cannot be rewritten; then a reboot like that."""
    machine.boot()
    found = machine.wait(r"^palimpsest-init: result status=ready code=- delivered=0|" + FAILED, 900)
    evidence.check(
        "boot1: ready decided, the Hub is in an outage (503)",
        bool(found) and "delivered=0" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 60)
    guest.pin(machine)
    pid = guest.run("cat /srv/app/pid").stdout.strip()
    done = guest.run(FILL, timeout=600)
    evidence.check(
        "boot1: the boot volume is full; the state partition cannot be written",
        "available-kb=0" in done.stdout and "state-full" in done.stdout,
        done.stdout[-300:] + done.stderr[-300:],
    )
    hub.refuse_results = 0  # The Hub answers again: the next replay is acknowledged.
    found = machine.wait(r"^palimpsest-init: result status=ready code=- delivered=1 replayed=1", 240)
    evidence.check(
        "boot1: the Hub acknowledged and PID 1 says so",
        bool(found) and len([r for r in hub.puts("/result") if r["status"] == 204]) == 1,
        machine.lines("result"),
    )
    time.sleep(8)
    done = guest.run(f"kill -0 {pid} && cat /srv/app/pid && echo same-command; cat /.palimpsest/state/result.json")
    evidence.check(
        "boot1: the ledger write failed, is reported once, and the same command is still supervised",
        len(machine.lines("result-state recorded=0")) == 1
        and "same-command" in done.stdout
        and done.stdout.split()[0] == pid
        and '"state":"pending"' in done.stdout
        and not machine.lines("failed")
        and not machine.lines("command-stopped"),
        machine.lines("result-state") + machine.lines("failed") + [done.stdout[:300]],
    )
    sent = len([r for r in hub.puts("/result") if r["status"] == 204])
    time.sleep(10)
    evidence.check(
        "boot1: the Hub is not asked again; only the local write is repeated",
        len([r for r in hub.puts("/result") if r["status"] == 204]) == sent == 1,
        hub.puts("/result")[-3:],
    )
    power_off(evidence, machine, "boot1")
    # The same full volume boots again: the ledger still says pending.
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
    evidence.check(
        "boot2: a full volume still boots and starts the verified workload",
        bool(found) and "resume=1" in found[0],
        found[0] if found else machine.text()[-600:],
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 120)
    acknowledged = [r["note"] for r in hub.puts("/result") if r["status"] == 204]
    evidence.check(
        "boot2: the pending result was replayed, the Hub acknowledged the identical bytes, the write failed again",
        len(acknowledged) == 2
        and acknowledged[1] == "identical replay " + acknowledged[0].removeprefix("sealed ")
        and bool(machine.lines("result-state recorded=0"))
        and not machine.lines("failed"),
        machine.lines("result-state") + machine.lines("failed") + acknowledged[1:],
    )
    guest.pin(machine)
    done = guest.run(
        "df -k / | awk 'NR==2 {print \"available-kb=\" $4}'; cat /.palimpsest/state/result.json; echo; "
        "pidof sleep > /dev/null && echo workload-running"
    )
    evidence.check(
        "boot2: SSH works on the full volume with the keys of the last boot; the ledger is still pending",
        done.returncode == 0
        and "available-kb=0" in done.stdout
        and '"state":"pending"' in done.stdout
        and "workload-running" in done.stdout
        and bool(machine.lines("ssh available=1")),
        done.stdout[:300] + done.stderr[-200:] + str(machine.lines("ssh")),
    )
    done = guest.run("rm -f /fill-large /fill-rest; sync; df -k / | awk 'NR==2 {print \"available-kb=\" $4}'")
    found = machine.wait(r"^palimpsest-init: result-state recorded=1", 150)
    done = guest.run("cat /.palimpsest/state/result.json")
    evidence.check(
        "boot2: after space was freed the acknowledgement is recorded without asking the Hub again",
        bool(found)
        and '"state":"acknowledged"' in done.stdout
        and len([r for r in hub.puts("/result") if r["status"] == 204]) == 2,
        machine.lines("result-state") + [done.stdout[:200]],
    )
    power_off(evidence, machine, "boot2")


def scenario_power_during_outage(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """Review R3: a reboot waits for metadata without a bound; the power button must end that wait."""
    if not boot_ready(evidence, machine, "boot1"):
        return
    power_off(evidence, machine, "boot1")
    machine.metadata["outage"] = True
    machine.boot()
    found = machine.wait(r"^palimpsest-init: retry stage=metadata attempt=4 |" + FAILED, 600)
    evidence.check(
        "boot2: metadata answers 503 and the reboot keeps retrying without a bound",
        bool(found)
        and "attempt=4" in found[0]
        and any(" bounded=0" in line for line in machine.lines("dhcp"))
        and len(machine.metadata_paths(503)) >= 4
        and not machine.metadata_paths(),
        machine.lines("retry") + machine.lines("dhcp"),
    )
    evidence.check(
        "boot2: nothing failed and nothing was started",
        not machine.lines("failed") and not machine.lines("command-start"),
    )
    pressed = time.time()
    machine.qmp("system_powerdown")
    off = machine.exited(40)
    took = round(time.time() - pressed, 1)
    evidence.facts["boot2_seconds_power_button_to_off_during_metadata_outage"] = took
    evidence.check(
        "boot2: the power button powers the guest off within 40 s during the outage",
        off
        and bool(machine.lines("power-button pressed=1 stage=metadata"))
        and bool(machine.lines("state readonly=1")),
        f"{took}s " + machine.text()[-400:],
    )
    machine.kill()
    # Metadata is back: the instance resumes as after any clean stop.
    machine.metadata["outage"] = False
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
    evidence.check(
        "boot3: the instance resumes once metadata answers",
        bool(found) and "resume=1" in found[0] and not machine.lines("failed"),
        found[0] if found else machine.text()[-600:],
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 120)
    guest.pin(machine)
    done = guest.run("cat /srv/app/boots | wc -l; cat /.palimpsest/state/result.json")
    evidence.check(
        "boot3: the retained root is intact (two workload starts recorded, result acknowledged)",
        done.returncode == 0 and done.stdout.split()[0] == "2" and '"state":"acknowledged"' in done.stdout,
        done.stdout[:300] + done.stderr[-200:],
    )
    power_off(evidence, machine, "boot3")


def refused(done: subprocess.CompletedProcess) -> bool:
    """The server was reached and did not accept the key: not a timeout, not a refused connection."""
    return done.returncode == 255 and "Permission denied" in done.stderr and not done.stdout


def scenario_key_rotation(
    evidence: Evidence, case: Path, hub: Hub, machine: Machine, guest: Guest, settings: dict
) -> None:
    """Review S1: Nova lists another key at a reboot. `full`: and the boot volume is full then.

    Three keys: the Nova key of the first boot (`ssh`), the Nova key from the second boot on
    (`ssh-next`), and a key the user adds to authorized_keys themselves (`ssh-user`).
    """
    full = bool(settings.get("full"))
    following, own = guest.identity(case, "ssh-next"), guest.identity(case, "ssh-user")
    line = {name: " ".join((case / name / "id_ed25519.pub").read_text().split()[:2]) for name in ("ssh", "ssh-next")}
    added = " ".join((case / "ssh-user/id_ed25519.pub").read_text().split()[:2]) + " added@by-the-user"
    keys = "cat /root/.ssh/authorized_keys; echo ---; cat /.palimpsest/state/ssh/nova_keys"

    def files(done: subprocess.CompletedProcess) -> tuple[list[str], list[str]]:
        file, _, record = done.stdout.partition("---\n")
        header, *lines = record.splitlines() or [""]
        # The record is bound to root's home; without that line it does not count as a record.
        return file.splitlines(), lines if header == "home=/root" else ["unbound record", header, *lines]

    if not boot_ready(evidence, machine, "boot1"):
        return
    machine.wait(r"^palimpsest-init: ssh available=\d", 60)
    fingerprint = guest.pin(machine)
    done = guest.run(f"echo '{added}' >> /root/.ssh/authorized_keys && {keys}")
    evidence.check(
        "boot1: the Nova key logs in; the user adds a key; the record names the Nova key only",
        done.returncode == 0 and files(done) == ([line["ssh"], added], [line["ssh"]]),
        done.stdout + done.stderr[-200:],
    )
    evidence.check(
        "boot1: the key Nova will list later is refused, the key the user added is accepted",
        refused(guest.run("echo in", key=following)) and guest.run("echo in", key=own).stdout == "in\n",
        evidence.records("ssh.jsonl")[-2:],
    )
    if full:
        done = guest.run(FILL, timeout=600)
        evidence.check(
            "boot1: the boot volume is full; the state partition cannot be written",
            "available-kb=0" in done.stdout and "state-full" in done.stdout,
            done.stdout[-300:] + done.stderr[-300:],
        )
    power_off(evidence, machine, "boot1")
    # Nova now lists the other key, and no longer the first.
    shutil.copyfile(case / "meta_data.next.json", case / "meta_data.json.new")
    os.replace(case / "meta_data.json.new", case / "meta_data.json")
    machine.boot()
    found = machine.wait(r"^palimpsest-init: command-start resume=1|" + FAILED, 900)
    evidence.check(
        "boot2: the instance resumes and starts the workload",
        bool(found) and "resume=1" in found[0] and not machine.lines("failed"),
        found[0] if found else machine.text()[-600:],
    )
    machine.wait(r"^palimpsest-init: ssh available=\d", 120)
    evidence.check(
        "boot2: the host key is the one of the first boot",
        guest.pin(machine) == fingerprint and fingerprint is not None,
        machine.lines("ssh-host-key"),
    )
    if not full:
        evidence.check(
            "boot2: SSH is available and the key change needed no warning",
            bool(machine.lines("ssh available=1")) and not machine.lines("ssh-keys"),
            machine.lines("ssh"),
        )
        evidence.check(
            "boot2: the withdrawn Nova key is refused",
            refused(guest.run("echo in")),
            evidence.records("ssh.jsonl")[-1:],
        )
        done = guest.run(
            keys + "; echo ---; wc -l < /srv/app/boots; kill -0 $(cat /srv/app/pid) && echo alive", key=following
        )
        evidence.check(
            "boot2: the new Nova key is accepted; authorized_keys is the new key and the user's line; the record is the new key",
            done.returncode == 0
            and files(done)[0] == [line["ssh-next"], added]
            and files(done)[1][:1] == [line["ssh-next"]],
            done.stdout + done.stderr[-200:],
        )
        evidence.check(
            "boot2: the workload of the retained root runs (second start)",
            done.stdout.split("---\n")[-1].split() == ["2", "alive"],
            done.stdout[-80:],
        )
        evidence.check(
            "boot2: the key the user added is still accepted",
            guest.run("echo in", key=own).stdout == "in\n",
            evidence.records("ssh.jsonl")[-1:],
        )
        evidence.check("boot2: nothing failed", not machine.lines("failed"), machine.lines("failed"))
        power_off(evidence, machine, "boot2")
        return
    # A full volume: neither the record nor a new authorized_keys can be written. The line of the
    # withdrawn key is overwritten where it is; the new key cannot be added before space is freed.
    evidence.check(
        "boot2: the console says the withdrawn key was removed without a new file, and SSH is available",
        machine.lines("ssh-keys") == ["palimpsest-init: ssh-keys updated=0 revoked=removed"]
        and bool(machine.lines("ssh available=1"))
        and not machine.lines("failed"),
        machine.lines("ssh") + machine.lines("failed"),
    )
    evidence.check(
        "boot2: the withdrawn Nova key is refused on the full volume",
        refused(guest.run("echo in")),
        evidence.records("ssh.jsonl")[-1:],
    )
    evidence.check(
        "boot2: the new Nova key is not installed while the record cannot be written (refused)",
        refused(guest.run("echo in", key=following)),
        evidence.records("ssh.jsonl")[-1:],
    )
    done = guest.run(
        "df -k / | awk 'NR==2 {print \"available-kb=\" $4}'; pidof sleep > /dev/null && echo workload-running; "
        "kill -0 $(cat /srv/app/pid) && echo command-alive; wc -l < /srv/app/boots; " + keys,
        key=own,
    )
    head = done.stdout.split("ssh-", 1)[0].split("#", 1)[0].split()
    evidence.check(
        "boot2: the key the user added logs in; the volume is full and the workload runs (second start)",
        done.returncode == 0 and head == ["available-kb=0", "workload-running", "command-alive", "2"],
        done.stdout[:200] + done.stderr[-200:],
    )
    evidence.check(
        "boot2: the withdrawn line is overwritten in place, the user's line is intact, the record still names the old key",
        files(done)[0][-2:] == ["#" * len(line["ssh"]), added] and files(done)[1] == [line["ssh"]],
        done.stdout[-700:],
    )
    done = guest.run("rm -f /fill-large /fill-rest; sync; df -k / | awk 'NR==2 {print \"available-kb=\" $4}'", key=own)
    evidence.check(
        "boot2: space is freed over SSH with the user's key",
        done.returncode == 0 and "available-kb=0" not in done.stdout and "available-kb=" in done.stdout,
        done.stdout + done.stderr[-200:],
    )
    power_off(evidence, machine, "boot2")
    machine.boot()
    found = machine.wait(r"^palimpsest-init: ssh available=\d|" + FAILED, 900)
    evidence.check(
        "boot3: with space again the key change completes without a warning",
        bool(found) and "available=1" in found[0] and not machine.lines("ssh-keys") and not machine.lines("failed"),
        machine.lines("ssh") + machine.lines("failed"),
    )
    guest.pin(machine)
    evidence.check(
        "boot3: the withdrawn Nova key is still refused",
        refused(guest.run("echo in")),
        evidence.records("ssh.jsonl")[-1:],
    )
    done = guest.run(keys, key=following)
    evidence.check(
        "boot3: the new Nova key is accepted; authorized_keys is the new key and the user's line; the record is the new key",
        done.returncode == 0 and files(done) == ([line["ssh-next"], added], [line["ssh-next"]]),
        done.stdout + done.stderr[-200:],
    )
    evidence.check(
        "boot3: the key the user added is still accepted",
        guest.run("echo in", key=own).stdout == "in\n",
        evidence.records("ssh.jsonl")[-1:],
    )
    power_off(evidence, machine, "boot3")


SCENARIOS = {
    "lifecycle": scenario_lifecycle,
    "ready-only": scenario_ready_only,
    "failure": scenario_failure,
    "lost-report": scenario_lost_report,
    "no-ssh": scenario_no_ssh,
    "early-exit": scenario_early_exit,
    "slow-network": scenario_slow_network,
    "silent-hub": scenario_silent_hub,
    "dev-stdout": scenario_dev_stdout,
    "dns-outage": scenario_dns_outage,
    "full-disk": scenario_full_disk,
    "power-during-outage": scenario_power_during_outage,
    "key-rotation": scenario_key_rotation,
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument("--carrier", type=Path, required=True)
    args = parser.parse_args()
    settings = json.loads((args.case / "case.json").read_text())
    evidence = Evidence(args.case)
    disk = Path("/work/disk.raw")
    disk.parent.mkdir(exist_ok=True)
    shutil.copyfile(args.carrier / "disk.raw", disk)
    evidence.facts["carrier_disk_sha256"] = hashlib.file_digest(disk.open("rb"), "sha256").hexdigest()
    evidence.facts["carrier_disk_bytes"] = disk.stat().st_size
    os.truncate(disk, settings.get("volume_gib", 4) * 1024**3)  # The Nova boot volume is larger than the image.
    evidence.facts["volume_bytes"] = disk.stat().st_size
    evidence.facts["qemu"] = sh("qemu-system-x86_64", "--version").stdout.splitlines()[0]
    evidence.facts["accelerator"] = "tcg (full emulation on " + os.uname().machine + "; no KVM)"
    evidence.facts["kvm_device_present"] = os.path.exists("/dev/kvm")
    evidence.facts["hostname"] = (
        json.loads((args.case / "meta_data.json").read_text())["hostname"].split(".")[0].lower()
    )
    names = {"hub.palimpsest.test": GATEWAY, **settings.get("names", {})}
    dnsmasq = Dhcp(network(evidence, names))
    if not settings.get("dhcp_delay_seconds"):
        dnsmasq.start()
    metadata = serve_metadata(evidence, args.case, settings.get("metadata_503_seconds", 0))
    hub = Hub(evidence, args.case, settings)
    hub.start()
    machine = Machine(evidence, disk, settings.get("bus", "virtio-blk"), settings.get("memory_mib", 1024))
    machine.dhcp = dnsmasq
    machine.metadata = metadata
    guest = Guest(evidence, args.case)
    try:
        SCENARIOS[settings["scenario"]](evidence, args.case, hub, machine, guest, settings)
    except Exception as error:  # A harness defect is a failed check, with the console tail.
        evidence.check(
            "harness completed the scenario", False, f"{type(error).__name__}: {error} :: {machine.text()[-800:]}"
        )
    finally:
        machine.kill()
        dnsmasq.kill()
    passed = evidence.save()
    print("SCENARIO", settings["scenario"], "PASSED" if passed else "FAILED", flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
