"""C6 official-image compatibility runner (sequential, no replacement, no replay).

Runs on the isolated nested-KVM host. For each digest-pinned image in
pinned.json it acquires an oci-archive with skopeo (digest preserved), performs
the static dependency check, runs the unchanged default process through the
public `palimpsest run`, optionally executes a pre-registered probe, removes the
run, and appends one terminal `image_result` row. An image that fails is never
retried or swapped for another. Anything that cannot be cleaned up stops the
whole campaign.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import c6_static  # noqa: E402

TAIL = 2000
MEMORY_MIB = "2048"
VCPUS = "1"
PROBE_UNAVAILABLE = 77
# A run killed before its monitor journal exists cannot be stopped or removed by
# the public CLI (observed 2026-12-18: rm fails on missing monitor-private). So the
# foreground client is never signalled while the run is still being prepared.
PREPARE_GRACE_S = 900
MAX_ORPHANS = 10  # remnants are files on the isolated host's data disk, not cloud resources


class CampaignStop(Exception):
    pass


def tail(data):
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    return data[-TAIL:]


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Ledger:
    def __init__(self, path, run_id):
        self.path, self.run_id = Path(path), run_id

    def rows(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines() if line]

    def write(self, event, **fields):
        row = {"event": event, "run": self.run_id, "time_ns": time.time_ns(), **fields}
        with self.path.open("a") as stream:
            print(json.dumps(row, sort_keys=True), file=stream, flush=True)
            os.fsync(stream.fileno())
        return row


class Campaign:
    def __init__(self, work, ledger, pins, probes, *, palimpsest, skopeo, state_home, observe, run_id):
        self.work, self.pins, self.probes = Path(work), pins, probes
        self.palimpsest, self.skopeo = palimpsest, skopeo
        self.state_home, self.observe = Path(state_home), observe
        self.ledger = Ledger(ledger, run_id)
        self.run_id = run_id
        self.orphans = 0

    # -- process helpers -------------------------------------------------
    def cli(self, *args, timeout=120):
        env = {**os.environ, "PALIMPSEST_STATE_HOME": str(self.state_home)}
        try:
            done = subprocess.run([self.palimpsest, *args], capture_output=True, timeout=timeout, env=env, check=False)
        except subprocess.TimeoutExpired:
            return None
        return done

    def console(self, name):
        path = self.state_home / "state" / "runs" / name / "io" / "console.log"
        if not path.exists():
            path = self.state_home / "runs" / name / "io" / "console.log"
        return path.read_bytes()[-65536:] if path.exists() else b""

    def run_dir(self, name):
        return next((self.state_home / base / "runs" / name for base in ("state", ".")
                     if (self.state_home / base / "runs" / name).exists()), None)

    def run_dir_present(self, name):
        return self.run_dir(name) is not None

    def monitor_started(self, name):
        run = self.run_dir(name)
        return run is not None and (run / "monitor-private").is_dir()

    def activated(self, name):
        # Console output only appears once the guest kernel runs, i.e. after activation.
        return self.monitor_started(name) and bool(self.console(name))

    # -- stages ----------------------------------------------------------
    def acquire(self, entry):
        name, digest = entry["name"], entry["amd64_digest"]
        archive = self.work / f"{name}.oci.tar"
        started = time.monotonic()
        try:
            done = subprocess.run(
                [self.skopeo, "--override-os", "linux", "--override-arch", "amd64", "copy", "--preserve-digests",
                 f"docker://docker.io/library/{name}@{digest}", f"oci-archive:{archive}"],
                capture_output=True, timeout=900, check=False,
            )
        except subprocess.TimeoutExpired:
            return None, {"status": "acquire_failed", "reason": "timeout"}
        if done.returncode:
            archive.unlink(missing_ok=True)
            return None, {"status": "acquire_failed", "reason": tail(done.stderr)}
        try:
            with tarfile.open(archive) as tar:
                index = json.load(tar.extractfile("index.json"))
            digests = [item["digest"] for item in index["manifests"]]
        except (OSError, KeyError, ValueError, tarfile.TarError):
            archive.unlink(missing_ok=True)
            return None, {"status": "acquire_failed", "reason": "archive unreadable"}
        if digests != [digest]:
            archive.unlink(missing_ok=True)
            return None, {"status": "acquire_failed", "reason": f"manifest digest mismatch {digests}"}
        return archive, {"status": "acquired", "bytes": archive.stat().st_size, "archive_sha256": sha256_file(archive),
                         "seconds": round(time.monotonic() - started, 3)}

    def launch_foreground(self, archive, digest, vm):
        env = {**os.environ, "PALIMPSEST_STATE_HOME": str(self.state_home)}
        started = time.monotonic()
        process = subprocess.Popen(
            [self.palimpsest, "run", str(archive), "--manifest", digest, "--name", vm, "--memory", MEMORY_MIB, "--vcpus", VCPUS],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=env,
        )
        try:
            out, err = process.communicate(timeout=self.observe)
            seconds = round(time.monotonic() - started, 3)
            console = self.console(vm)
            if process.returncode == 0:
                state = "exited_0"
            elif console:
                state = "exited_nonzero"
            else:
                state = "launch_rejected"
            return {"state": state, "returncode": process.returncode, "seconds": seconds,
                    "stdout": tail(out), "stderr": tail(err), "console": tail(console)}
        except subprocess.TimeoutExpired:
            # Only interrupt the client once the guest is active (monitor journal and
            # console output exist). Earlier, a signal strands a pre-activation run
            # that stop/rm cannot remove (observed 2026-12-18, postgres, twice).
            waited = 0.0
            while process.poll() is None and not self.activated(vm) and waited < PREPARE_GRACE_S:
                time.sleep(2)
                waited += 2
            done = None
            if process.poll() is None and waited and self.activated(vm):
                # Late activation (slow host): observe the workload for a full window from
                # activation, so boot latency is not reported as a long-running workload
                # (observed 2026-12-18: hello-world activated after ~210 s, then was killed).
                try:
                    done = process.communicate(timeout=self.observe)
                except subprocess.TimeoutExpired:
                    pass
            if done is not None or process.poll() is not None:
                out, err = done if done is not None else process.communicate()
                console = self.console(vm)
                state = "exited_0" if process.returncode == 0 else ("exited_nonzero" if console else "launch_rejected")
                return {"state": state, "returncode": process.returncode, "seconds": round(time.monotonic() - started, 3),
                        "prepare_wait_s": waited, "stdout": tail(out), "stderr": tail(err), "console": tail(console)}
            if not self.monitor_started(vm):
                # Leave the client running: stranding it would be worse than a stop.
                raise CampaignStop(f"{vm} still preparing after {self.observe + PREPARE_GRACE_S}s; client left running")
            os.killpg(process.pid, signal.SIGTERM)
            try:
                out, err = process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                out, err = process.communicate()
            return {"state": f"running_at_{self.observe}s", "returncode": None, "seconds": round(time.monotonic() - started, 3),
                    "prepare_wait_s": waited, "stdout": tail(out), "stderr": tail(err), "console": tail(self.console(vm))}

    def launch_probed(self, archive, digest, vm, probe):
        started = time.monotonic()
        done = self.cli("run", str(archive), "--manifest", digest, "--name", vm, "--memory", str(probe["memory_mib"]),
                        "--vcpus", VCPUS, "-d", timeout=self.observe + 60)
        if done is None or done.returncode:
            return {"state": "launch_rejected", "returncode": None if done is None else done.returncode,
                    "seconds": round(time.monotonic() - started, 3),
                    "stderr": tail(b"" if done is None else done.stderr), "console": tail(self.console(vm))}, {"status": "not_run"}
        marker = probe["readiness"].encode()
        deadline = time.monotonic() + self.observe
        while time.monotonic() < deadline and marker not in self.console(vm):
            time.sleep(1)
        ready = marker in self.console(vm)
        result = {"state": "ready" if ready else f"not_ready_at_{self.observe}s", "returncode": 0,
                  "seconds": round(time.monotonic() - started, 3), "console": tail(self.console(vm))}
        if not ready:
            return result, {"status": "not_run"}
        check = self.cli("exec", vm, "--", *probe["exec"], timeout=90)
        if check is None:
            return result, {"status": "probe_timeout"}
        stdout = check.stdout.decode("utf-8", "replace")
        if check.returncode == PROBE_UNAVAILABLE:
            status = "probe_unavailable"
        elif check.returncode == 0 and probe["expect"] in stdout:
            status = "probe_pass"
        else:
            status = "probe_fail"
        return result, {"status": status, "returncode": check.returncode, "stdout": tail(stdout), "stderr": tail(check.stderr)}

    def cleanup(self, vm):
        """Stop and remove one run; a workload that already exited may need a settled stop before rm."""
        attempts = []
        ok = False
        for attempt in range(3):
            stopped = self.cli("stop", vm, timeout=120)
            removed = self.cli("rm", vm, timeout=120)
            listing = self.cli("ps", timeout=60)
            attempts.append({
                "stop_rc": None if stopped is None else stopped.returncode,
                "stop_err": tail(b"" if stopped is None else stopped.stderr)[-300:],
                "rm_rc": None if removed is None else removed.returncode,
                "rm_err": tail(b"" if removed is None else removed.stderr)[-300:],
            })
            ok = (
                removed is not None and removed.returncode == 0 and listing is not None
                and vm.encode() not in listing.stdout and not self.run_dir_present(vm)
            )
            if ok:
                break
            time.sleep(10 * (attempt + 1))
        result = {"ok": ok, "rm_returncode": attempts[-1]["rm_rc"], "attempts": attempts}
        if not ok and self.run_dir_present(vm) and not self.monitor_started(vm):
            # Pre-monitor remnant: no monitor ever started, so no domain owns it.
            result["orphan_preparation"] = True
        if not ok:
            # Nothing keeps running if libvirt has no such domain (postgres 2026-12-18:
            # "OCI monitor client timed out; run-lock-timeout", rm unverified, domain absent).
            result["domain_absent"] = self.domain_absent(vm)
        return result

    def domain_absent(self, vm):
        try:
            done = subprocess.run(["virsh", "-c", "qemu:///system", "domstate", vm], capture_output=True,
                                  timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return False  # unknown is not absent
        err = done.stderr.lower()
        return done.returncode != 0 and (b"failed to get domain" in err or b"domain not found" in err)

    # -- campaign --------------------------------------------------------
    def one(self, entry, number):
        name, digest = entry["name"], entry["amd64_digest"]
        vm = f"c6-{self.run_id}-{number:03d}"
        self.ledger.write("intent", image=name, vm=vm, digest=digest, stage="acquire")
        archive, acquire = self.acquire(entry)
        self.ledger.write("acquire", image=name, **acquire)
        if archive is None:
            self.ledger.write("image_result", image=name, status="acquire_failed", detail=acquire["reason"])
            return
        try:
            try:
                static = c6_static.analyze_archive(archive)
            except (c6_static.AnalysisError, OSError, ValueError, KeyError, tarfile.TarError, EOFError) as error:
                static = {"status": "analysis_error", "detail": f"{type(error).__name__}: {error}"[:300]}
            self.ledger.write("static", image=name, **static)
            probe = self.probes.get(name)
            self.ledger.write("intent", image=name, vm=vm, stage="launch", mode="probed" if probe else "foreground")
            if probe:
                launch, check = self.launch_probed(archive, digest, vm, probe)
            else:
                launch, check = self.launch_foreground(archive, digest, vm), {"status": "probe_not_defined"}
            self.ledger.write("launch", image=name, **launch)
            clean = self.cleanup(vm)
            self.ledger.write("cleanup", image=name, vm=vm, **clean)
            if not clean["ok"]:
                # No guest ran: preparation remnants (incl. a rejected launch whose run ledger
                # stop/rm cannot read, observed 2026-12-18 ubuntu) are kept and capped.
                if (clean.get("orphan_preparation") or clean.get("domain_absent") or launch["state"] == "launch_rejected"
                        or "before activation" in launch.get("stderr", "")):
                    self.orphans += 1
                    self.ledger.write("image_result", image=name, status="orphan_preparation_retained",
                                      launch=launch["state"], orphans=self.orphans)
                    if self.orphans >= MAX_ORPHANS:
                        raise CampaignStop(f"{self.orphans} pre-monitor remnants retained; no further launches")
                    return
                self.ledger.write("image_result", image=name, status="cleanup_unverified", launch=launch["state"])
                raise CampaignStop(f"cleanup unverified for {vm}; no further launches")
            self.ledger.write("image_result", image=name, status=launch["state"], static=static["status"],
                              probe=check["status"], returncode=launch.get("returncode"))
        finally:
            archive.unlink(missing_ok=True)

    def settle_prior(self):
        """A prior crash leaves intent without a result: record, clean up, never replay."""
        rows = self.ledger.rows()
        done = {r["image"] for r in rows if r["event"] == "image_result"}
        for row in rows:
            if row["event"] == "intent" and row["image"] not in done:
                vm = row["vm"]
                clean = self.cleanup(vm)
                self.ledger.write("cleanup", image=row["image"], vm=vm, prior_attempt=True, **clean)
                self.ledger.write("image_result", image=row["image"], status="uncertain_prior_attempt")
                if not clean["ok"]:
                    raise CampaignStop(f"prior attempt {vm} could not be cleaned")
                done.add(row["image"])
        return done

    def execute(self, limit=None, only=None, stop_after=None):
        done = self.settle_prior()
        started = 0
        for number, entry in enumerate(self.pins["images"]):
            if stop_after is not None and time.time() >= stop_after and entry["name"] not in done:
                # Never silently drop an image: the window ended before it was started.
                self.ledger.write("image_result", image=entry["name"], status="not_run_window_end")
                done.add(entry["name"])
                continue
            if entry["status"] != "pinned":
                if entry["name"] not in done:
                    self.ledger.write("image_result", image=entry["name"], status=entry["status"])
                    done.add(entry["name"])
                continue
            if entry["name"] in done or (only and entry["name"] not in only):
                continue
            if limit is not None and started >= limit:
                break
            self.one(entry, number)
            started += 1


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--pinned", type=Path, required=True)
    parser.add_argument("--probes", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--state-home", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--observe", type=int, default=120)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--stop-after", type=float, help="epoch seconds; images not started by then are recorded not_run_window_end")
    parser.add_argument("--only", action="append")
    parser.add_argument("--palimpsest", default="palimpsest")
    parser.add_argument("--skopeo", default="skopeo")
    args = parser.parse_args(argv)
    os.umask(0o077)
    args.work.mkdir(mode=0o700, exist_ok=True)
    pins = json.loads(args.pinned.read_text())
    probes = json.loads(args.probes.read_text())["images"]
    campaign = Campaign(args.work, args.ledger, pins, probes, palimpsest=args.palimpsest, skopeo=args.skopeo,
                        state_home=args.state_home, observe=args.observe, run_id=args.run_id)
    try:
        campaign.execute(args.limit, set(args.only or ()), args.stop_after)
    except CampaignStop as error:
        print("STOP:", error, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
