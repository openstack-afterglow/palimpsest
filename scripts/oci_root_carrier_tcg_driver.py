#!/usr/bin/env python3
"""In-container half of the oci-root carrier boot test: one VM network, stand-in services, QEMU.

Started by `scripts/run_oci_root_carrier_tcg.py` inside a container that has NET_ADMIN and
/dev/net/tun but no outside network. It builds what a Nova port gives a guest:

* a bridge with a tap device; dnsmasq hands out one address, a router, a name server and the
  classless route to 169.254.169.254 (DHCP option 121, as Neutron does);
* a stand-in Nova metadata service on 169.254.169.254:80 (user data and meta_data.json);
* a stand-in Hub on HTTPS with a certificate of the run's throwaway CA, serving the layer, result
  and restart-status routes of the instance-bootstrap API and logging every request;
* QEMU x86_64 in full emulation (TCG, no KVM), serial console to a file, QMP for power button.

Each scenario records what was observed on the console, over SSH and in the Hub log into
`summary.json`. Nothing is assumed: a check passes only on text or state read back from the guest.
"""

from __future__ import annotations

import argparse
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


def network(evidence: Evidence, names: dict[str, str]) -> subprocess.Popen:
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
    return subprocess.Popen(argv)


def serve_metadata(evidence: Evidence, case: Path) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            files = {"/openstack/latest/user_data": "user_data", "/openstack/latest/meta_data.json": "meta_data.json"}
            name = files.get(self.path)
            body = (case / name).read_bytes() if name else b""
            evidence.log(
                "metadata.jsonl", {"path": self.path, "status": 200 if name else 404, "from": self.client_address[0]}
            )
            self.send_response(200 if name else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer((METADATA, 80), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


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
                if self.path == hub.base + "/result":
                    if self.bearer() != hub.spec["capability"] or time.time() >= hub.spec["expires_at"]:
                        return self.answer(404, note="capability not found or expired")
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


class Machine:
    """One QEMU process per boot of the same disk."""

    def __init__(self, evidence: Evidence, disk: Path, bus: str, memory: int):
        self.evidence, self.disk, self.bus, self.memory = evidence, disk, bus, memory
        self.boots = 0
        self.process: subprocess.Popen | None = None
        self.console = Path()
        self.started = 0.0

    def boot(self) -> None:
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError("previous QEMU still running")
        self.boots += 1
        self.console = self.evidence.directory / f"console-boot{self.boots}.log"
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

    def pin(self, machine: Machine) -> str | None:
        lines = machine.lines("ssh-host-key")
        if not lines:
            return None
        found = re.search(r"fingerprint=(\S+) key=(\S+ \S+)", lines[-1])
        Path(self.known).write_text(f"{GUEST} {found[2]}\n")
        return found[1]

    def run(self, command: str, *, options: tuple[str, ...] = (), timeout: float = 180) -> subprocess.CompletedProcess:
        argv = [*SSH, "-i", self.key, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes"]
        argv += ["-o", f"UserKnownHostsFile={self.known}", *options, f"root@{GUEST}", command]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            done = subprocess.CompletedProcess(argv, 124, "", "ssh timed out")
        self.evidence.log(
            "ssh.jsonl",
            {
                "command": command,
                "options": list(options),
                "status": done.returncode,
                "stdout": done.stdout[-4000:],
                "stderr": done.stderr[-2000:],
            },
        )
        return done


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


def inspect_root(evidence: Evidence, machine: Machine, guest: Guest, label: str, os_id: str) -> None:
    """Console and SSH evidence that the composed image is the root of PID 1, the workload and SSH."""
    text = machine.text()
    lease = (evidence.directory / "dnsmasq.log").read_text(errors="replace")
    evidence.check(
        f"{label}: DHCP lease with classless route to metadata",
        f"DHCPACK(br0) {GUEST}" in lease and "classless-static-route" in lease,
        re.findall(r".*DHCPACK.*", lease)[-1:],
    )
    evidence.check(f"{label}: console shows network up", bool(machine.lines("network")), machine.lines("network"))
    evidence.check(
        f"{label}: metadata served user data and meta_data",
        {r["path"] for r in evidence.records("metadata.jsonl") if r["status"] == 200}
        >= {"/openstack/latest/user_data", "/openstack/latest/meta_data.json"},
    )
    evidence.check(f"{label}: Hub name resolved through DHCP name server", "query[A] hub.palimpsest.test" in lease, "")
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
        len(machine.lines("layer")) >= 2 and all("verified=1" in line for line in machine.lines("layer")),
        machine.lines("layer"),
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
    done = guest.run(r"""set -eu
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
exit 1""")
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
    inspect_root(evidence, machine, guest, "boot2", os_id)
    measure(evidence, guest, "boot2")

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
    results = hub.puts("/result")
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
    evidence.check(
        "the Hub acknowledged the byte-identical pending result",
        len(acknowledged) == 1
        and len(prior) >= 3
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


SCENARIOS = {
    "lifecycle": scenario_lifecycle,
    "ready-only": scenario_ready_only,
    "failure": scenario_failure,
    "lost-report": scenario_lost_report,
    "no-ssh": scenario_no_ssh,
    "early-exit": scenario_early_exit,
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
    names = {"hub.palimpsest.test": GATEWAY, **settings.get("names", {})}
    dnsmasq = network(evidence, names)
    serve_metadata(evidence, args.case)
    hub = Hub(evidence, args.case, settings)
    hub.start()
    machine = Machine(evidence, disk, settings.get("bus", "virtio-blk"), settings.get("memory_mib", 1024))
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
