#!/usr/bin/env python3
"""Timer-driven single-server Nova build-worker resizing. Stdlib only."""

from __future__ import annotations

import argparse
import base64
import fcntl
import fnmatch
import json
import os
import re
import ssl
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

GIB = 1024**3
PROFILES = {"small": (6 * GIB, 4 * GIB, "disk"), "large": (46 * GIB, 38 * GIB, "ram")}


class Unsafe(RuntimeError):
    """A transition requires operator disposition."""


class Deferred(RuntimeError):
    """An external command failed or could not be observed."""


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
            sync_directory(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def write_json(path, value):
    atomic(path, (json.dumps(value, sort_keys=True) + "\n").encode())


def free(inv, used):
    total, reserved, ratio = (inv[k] for k in ("total", "reserved", "allocation_ratio"))
    if min(total, reserved, used) < 0 or reserved > total or not 0 < ratio < float("inf"):
        raise Unsafe("invalid Placement inventory")
    return int((total - reserved) * ratio) - used


def fits(inv, used, count):
    return inv["min_unit"] <= count <= inv["max_unit"] and count % inv["step_size"] == 0 and free(inv, used) >= count


def properties(value):
    if isinstance(value, dict):
        return value
    match = re.fullmatch(r"([A-Za-z0-9_.:-]+)='([A-Za-z0-9_.-]+)'", value or "")
    return {match[1]: match[2]} if match else {}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Operator:
    def __init__(self, config):
        self.c = config

    def cli(self, argv, timeout=45, output=False):
        result = subprocess.run(argv, capture_output=True, check=False, timeout=timeout)
        if result.returncode:
            raise Deferred("operator command failed")
        if output:
            if len(result.stdout) > 4 * 1024**2:
                raise Unsafe("oversized operator response")
            return json.loads(result.stdout)
        return None

    def cloud(self, *args, output=True):
        return self.cli([*self.c["openstack"], *args, *(["-f", "json"] if output else [])], output=output)

    def guest(self, action, mode):
        return self.cli([*self.c["guest_command"], action, mode], timeout=self.c.get("guest_timeout", 240), output=True)

    def reconfigure(self):
        self.cli(self.c["reconfigure_command"], timeout=self.c.get("reconfigure_timeout", 900))

    def kolla_running(self):
        listing = subprocess.check_output(["ps", "-eo", "args="], timeout=5, text=True)
        return any(
            re.search(r"(?:^|[ /])(?:kolla-ansible|ansible-playbook)(?:\s|$)", line) for line in listing.splitlines()
        )

    def demand(self):
        origin = self.c["hub_origin"]
        parsed = urllib.parse.urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or "@" in parsed.netloc
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise Unsafe("Hub origin must be a bare HTTPS origin")
        context = ssl.create_default_context(cafile=self.c.get("hub_ca_file"))
        key = Path(self.c["worker_key_file"]).read_text().strip()
        req = urllib.request.Request(
            origin.rstrip("/") + "/v1/image-worker/demand", headers={"X-Palimpsest-Build-Worker-Key": key}
        )
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), NoRedirect())
        with opener.open(req, timeout=5) as response:
            data = response.read(4097)
        if len(data) > 4096:
            raise Unsafe("oversized Hub demand")
        value = json.loads(data)
        if any(type(value.get(k)) is not int or value[k] < 0 for k in ("queued_small", "queued_large", "running")):
            raise Unsafe("invalid Hub demand")
        age = value["latest_finished_large_seconds"]
        if age is not None and (type(age) is not int or age < 0):
            raise Unsafe("invalid last large job age")
        return value

    def server(self):
        value = self.cloud("server", "show", self.c["server_id"])
        if value["id"] != self.c["server_id"]:
            raise Unsafe("unexpected server id")
        flavor = value["flavor"]
        if not isinstance(flavor, dict):
            # OSC versions render the flavor as 'name (uuid)'.
            match = re.fullmatch(r".+ \(([^()]+)\)", flavor)
            flavor = {"id": match[1]} if match else {}
        ident = flavor.get("id") or flavor.get("original_name")
        modes = [name for name, spec in self.c["flavors"].items() if ident in (spec["id"], spec["name"])]
        if len(modes) != 1:
            raise Unsafe("server does not have a configured build flavor")
        status = value["status"]
        if status in ("ACTIVE", "VERIFY_RESIZE") and value.get("OS-EXT-STS:task_state") not in (None, "", "None"):
            status = "TRANSITIONING"
        return status, value.get("OS-EXT-SRV-ATTR:host"), modes[0]

    def check_boot_volume(self):
        volume = self.cloud("volume", "show", self.c["boot_volume_id"])
        attached = volume["attachments"]
        if (
            volume["id"] != self.c["boot_volume_id"]
            or str(volume["bootable"]).lower() != "true"
            or volume["status"] != "in-use"
            or not isinstance(attached, list)
            or len(attached) != 1
            or attached[0]["server_id"] != self.c["server_id"]
        ):
            raise Unsafe("worker does not have its configured persistent boot volume")

    def flavor(self, mode):
        spec = self.c["flavors"][mode]
        value = self.cloud("flavor", "show", spec["id"])
        if (value["id"], value["name"]) != (spec["id"], spec["name"]):
            raise Unsafe("unexpected build flavor")
        expected = f"aggregate_instance_extra_specs:{self.c['aggregate_key']}"
        if properties(value["properties"]) != {expected: self.c["aggregate_value"]}:
            raise Unsafe("unexpected build flavor properties")
        if mode == "large" and str(value["os-flavor-access:is_public"]).lower() != "false":
            raise Unsafe("large flavor must be private")
        ram, vcpu = int(value["ram"]), int(value["vcpus"])
        if ram != (49152 if mode == "large" else 8192) or vcpu <= 0:
            raise Unsafe("unexpected build flavor RAM or vCPU")
        return {"MEMORY_MB": ram, "VCPU": vcpu}

    def aggregate(self):
        value = self.cloud("aggregate", "show", str(self.c["aggregate_id"]))
        if str(value["id"]) != str(self.c["aggregate_id"]) or value.get("availability_zone") not in (None, "", "None"):
            raise Unsafe("aggregate identity or availability zone is unsafe")
        if properties(value["properties"]) != {self.c["aggregate_key"]: self.c["aggregate_value"]}:
            raise Unsafe("unexpected aggregate properties")
        hosts = value["hosts"]
        if not isinstance(hosts, list) or not all(isinstance(h, str) and h in self.c["providers"] for h in hosts):
            raise Unsafe("unexpected aggregate membership")
        return set(hosts)

    def resources(self, provider):
        inventory = {r["resource_class"]: r for r in self.cloud("resource", "provider", "inventory", "list", provider)}
        raw = self.cloud("resource", "provider", "usage", "show", provider)
        usage = raw.get("usages", raw) if isinstance(raw, dict) else {r["resource_class"]: r["usage"] for r in raw}
        if not isinstance(usage, dict) or any(type(n) is not int or n < 0 for n in usage.values()):
            raise Unsafe("invalid Placement usage")
        return inventory, usage

    def choose_host(self, current, requirements):
        matches = []
        for host in sorted(self.c["providers"], key=lambda h: (h != current, h)):
            provider = self.c["providers"][host]
            inventory, usage = self.resources(provider)
            if not all(
                cls in inventory and fits(inventory[cls], usage.get(cls, 0), n) for cls, n in requirements.items()
            ):
                continue
            if host == current:
                return host
            tree = {r["uuid"] for r in self.cloud("resource", "provider", "list", "--in-tree", provider)}
            if provider not in tree:
                raise Unsafe("Placement response omitted configured root provider")
            gpu = False
            for child in sorted(tree):
                inv, used = (inventory, usage) if child == provider else self.resources(child)
                for cls, item in inv.items():
                    if any(fnmatch.fnmatchcase(cls, pat) for pat in self.c["gpu_resource_classes"]):
                        gpu |= free(item, used.get(cls, 0)) >= item["min_unit"]
            if not gpu or self.c.get("allow_free_gpu_hosts") is True:
                matches.append((gpu, host))
        return min(matches)[1] if matches else None

    def set_members(self, desired):
        actual = self.aggregate()
        for action, hosts in (("remove", actual - desired), ("add", desired - actual)):
            for host in sorted(hosts):
                self.cloud("aggregate", action, "host", str(self.c["aggregate_id"]), host, output=False)
        if self.aggregate() != desired:
            raise Unsafe("dedicated aggregate did not converge")

    def resize(self, mode):
        self.cloud("server", "resize", "--flavor", self.c["flavors"][mode]["id"], self.c["server_id"], output=False)

    def settle(self, action):
        self.cloud("server", "resize", f"--{action}", self.c["server_id"], output=False)


class Scaler:
    def __init__(self, config, operator, clock=time.time):
        self.c, self.op, self.clock = config, operator, clock
        self.path, self.failure, self.settings = (
            Path(config[k]) for k in ("state_file", "failure_file", "globals_file")
        )
        self.enabled = config.get("enabled") is True
        self.s = json.loads(self.path.read_bytes()) if self.path.exists() else {}

    def save(self, **keys):
        self.s.update(keys)
        write_json(self.path, self.s)

    def stage(self, phase, **keys):
        self.save(phase=phase, deadline=self.clock() + self.c.get("transition_timeout", 600), **keys)

    def done(self, failed=False, backoff=False):
        failures = self.s.get("failures", 0) + 1 if failed else 0
        self.s = {}
        self.save(
            failures=failures,
            quiet_since=self.clock(),
            retry_at=self.clock() + (self.c.get("retry_seconds", 120) if failed or backoff else 0),
        )
        if failures >= self.c.get("max_failures", 3):
            write_json(self.failure, {"reason": "repeated resize failures"})

    def run(self):
        if self.failure.exists():
            return "latched: inspect and clear the failure file"
        if self.op.kolla_running():
            return "deferred: Kolla/Ansible running"
        if phase := self.s.get("phase"):
            return self.advance(phase) if self.enabled else f"dry-run: pending {phase}"
        status, current, mode = self.op.server()
        if status != "ACTIVE" or current not in self.c["providers"]:
            return "deferred: server not ACTIVE on a configured host"
        demand = self.op.demand()
        now = self.clock()
        quiet = self.s.get("quiet_since", now)
        if demand["queued_large"] or quiet > now:
            quiet = now
        if (finished := demand.get("latest_finished_large_seconds")) is not None:
            quiet = max(quiet, now - finished)
        if self.enabled and self.s.get("quiet_since") != quiet:
            self.save(quiet_since=quiet)
        if demand["running"]:
            return "deferred: job running"
        if now < self.s.get("retry_at", 0):
            return "deferred: backoff"
        if mode == "small" and demand["queued_large"]:
            target = "large"
        elif mode == "large" and not demand["queued_large"] and now - quiet >= self.c.get("shrink_after_seconds", 1800):
            target = "small"
        else:
            return f"keep {mode}"
        self.op.check_boot_volume()
        self.op.flavor(mode)
        requirements = self.op.flavor(target)
        members = self.op.aggregate()
        host = self.op.choose_host(current, requirements)
        if host is None:
            if self.enabled:
                self.save(retry_at=now + self.c.get("retry_seconds", 120))
            return "deferred: no eligible host fits; leaving worker running and jobs queued"
        if not self.enabled:
            return f"dry-run: resize {mode} to {target} on {host}"
        if not self.settings.is_file():
            raise Unsafe("initialize the generated globals file before enabling scaling")
        prior = base64.b64encode(self.settings.read_bytes()).decode()
        self.stage("drain", source=mode, origin=current, target=target, host=host, prior=prior, members=sorted(members))
        return self.advance("drain")

    def still_wanted(self, source, demand):
        if source == "small":
            return demand["queued_large"] > 0
        finished = demand.get("latest_finished_large_seconds")
        return not demand["queued_large"] and (finished is None or finished >= self.c.get("shrink_after_seconds", 1800))

    def advance(self, phase):
        s, op = self.s, self.op
        src, dst = s["source"], s["target"]
        origin, host = s["origin"], s["host"]
        expired = self.clock() >= s["deadline"]
        source, target, pending = ("ACTIVE", origin, src), ("ACTIVE", host, dst), ("VERIFY_RESIZE", host, dst)
        observed = op.server()
        status, _, mode = observed
        if phase == "drain":
            if observed != source:
                raise Unsafe("server changed before drain")
            demand = op.demand()
            if demand["running"]:
                return "deferred: job running before drain"
            if not self.still_wanted(src, demand):
                # A previous drain effect may have completed before an interruption.
                op.guest("cancel-drain", src)
                self.done()
                return "deferred: demand changed before resize"
            receipt = op.guest("drain", src)
            if receipt.get("busy"):
                return "deferred: worker journal busy"
            if receipt.get("running") is not False or receipt.get("phase") != "idle":
                raise Unsafe("worker did not stop in idle phase")
            self.stage("steer", cursor=[receipt["channel"], receipt["sequence"]])
        elif phase == "steer":
            demand = op.demand()
            if observed != source or demand["running"]:
                raise Unsafe("server changed or job running after drain")
            if not self.still_wanted(src, demand):
                op.set_members(set(s["members"]))
                op.guest("cancel-drain", src)
                self.done()
                return "deferred: demand changed before resize"
            # Capacity is advisory, but don't stop the worker indefinitely for a
            # placement decision that became stale during drain.
            if op.choose_host(origin, op.flavor(dst)) != host:
                op.set_members(set(s["members"]))
                op.guest("cancel-drain", src)
                self.done(backoff=True)
                return "deferred: placement changed; worker running and jobs queued"
            op.set_members({host})
            self.stage("resize")  # An ambiguous resize submission is never resent.
            op.resize(dst)
        elif phase == "resize":
            if status == "VERIFY_RESIZE":
                self.stage("prepare" if observed == pending else "revert")
            elif status == "ERROR" or (status == "ACTIVE" and observed != source):
                raise Unsafe("Nova resize reached ERROR or unexpected ACTIVE")
            elif expired:
                if observed != source:
                    raise Unsafe("resize did not reach a recoverable state")
                self.stage("restore")
        elif phase in ("prepare", "configure", "verify"):
            if observed == source:
                self.stage("restore")
                return "resize reverted before confirmation; restoring worker"
            if observed != pending:
                if status == "TRANSITIONING" and not expired:
                    return "deferred: Nova transition in progress"
                raise Unsafe("resize destination changed before confirmation")
            try:
                if phase == "prepare":
                    op.guest("prepare", dst)
                    self.stage("configure")
                elif phase == "configure":
                    self.write_profile(dst)
                    op.reconfigure()
                    self.stage("verify")
                elif self.verified(op.guest("status", dst), dst):
                    self.stage("confirm")
                elif expired:
                    self.stage("revert")
            except (OSError, Deferred, subprocess.TimeoutExpired):
                if phase == "configure" or expired:
                    self.stage("revert")
        elif phase == "confirm":
            if observed == target:
                self.stage("release")
            elif observed == pending:
                if op.demand()["running"]:
                    raise Unsafe("job started before confirmation")
                if expired:
                    self.stage("revert")
                else:
                    # A reboot between phases can invalidate the earlier receipt.
                    try:
                        ready = self.verified(op.guest("status", dst), dst)
                    except (OSError, Deferred, subprocess.TimeoutExpired):
                        ready = False
                    if ready:
                        op.settle("confirm")
            elif observed == source:
                self.stage("restore")
            elif status == "ERROR" or expired:
                raise Unsafe("confirmation has unknown outcome")
        elif phase == "revert":
            if observed == source:
                self.stage("restore")
            elif status == "VERIFY_RESIZE":
                if op.demand()["running"]:
                    raise Unsafe("job started before revert")
                receipt = op.guest("rollback-stop", mode)
                if receipt.get("busy") or receipt.get("running") is not False:
                    if expired:
                        raise Unsafe("worker did not become idle for rollback")
                    return "deferred: worker journal busy before revert"
                op.settle("revert")
            elif status == "ERROR" or expired:
                raise Unsafe("revert has unknown outcome")
        elif phase == "restore":
            if observed != source:
                raise Unsafe("source did not return before restoring settings")
            op.guest("prepare", src)
            atomic(self.settings, base64.b64decode(s["prior"], validate=True))
            op.reconfigure()
            self.stage("restore-release")
        elif phase in ("restore-release", "release"):
            restore = phase == "restore-release"
            if observed != (source if restore else target):
                raise Unsafe("server changed before release")
            profile = src if restore else dst
            receipt = op.guest("status", profile)
            if (
                self.verified(receipt, profile)
                # Crash after release: the worker may already have claimed.
                or (receipt.get("held") is False and self.profile_matches(receipt, profile))
            ):
                op.set_members(set(s["members"]))
                op.guest("release", profile)
                self.done(failed=restore)
            elif expired:
                raise Unsafe("worker did not verify before release")
        else:
            raise Unsafe("unknown scaler phase")
        return f"resize state: {self.s.get('phase', 'complete')}"

    def profile_matches(self, receipt, mode):
        memory, scratch, storage = PROFILES[mode]
        channel, sequence = self.s["cursor"]
        return (
            receipt.get("running") is True
            and receipt.get("channel") == channel
            and type(receipt.get("sequence")) is int
            and receipt["sequence"] > sequence
            and receipt.get("memory_bytes") == memory
            and receipt.get("scratch_bytes") == scratch
            and receipt.get("storage") == storage
            and receipt.get("capacity") == mode
        )

    def verified(self, receipt, mode):
        return receipt.get("held") is True and receipt.get("phase") == "idle" and self.profile_matches(receipt, mode)

    def write_profile(self, mode):
        memory, scratch, storage = PROFILES[mode]
        values = {
            "palimpsest_build_worker_managed_storage": storage,
            "palimpsest_build_worker_capacity": mode,
            "palimpsest_build_worker_memory": f"{memory // GIB}g",
            "palimpsest_image_scratch_bytes": scratch,
        }
        atomic(
            self.settings,
            (
                "# Generated by build_autoscale.py\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in values.items())
            ).encode(),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    config = json.loads(parser.parse_args().config.read_bytes())
    enabled = config.get("enabled") is True
    flags = os.O_CREAT | os.O_RDWR if enabled else os.O_RDONLY
    try:
        lock = os.open(config["lock_file"], flags | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        if enabled:
            raise
        lock = None
    try:
        if lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("deferred: scaler already running")
                return
        scaler = Scaler(config, Operator(config))
        try:
            print(scaler.run(), flush=True)
        except Unsafe as exc:
            if enabled:
                write_json(scaler.failure, {"reason": str(exc)})
            print(f"scaler stopped: {exc}", flush=True)
        except (OSError, KeyError, ValueError, Deferred, subprocess.SubprocessError) as exc:
            if enabled:
                failures = scaler.s.get("transient_failures", 0) + 1
                scaler.save(transient_failures=failures)
                if failures >= config.get("max_failures", 3):
                    write_json(scaler.failure, {"reason": "repeated operator failures"})
            print(f"scaler deferred: {type(exc).__name__}", flush=True)
        else:
            if enabled and scaler.s.get("transient_failures"):
                scaler.save(transient_failures=0)
    finally:
        if lock is not None:
            os.close(lock)


if __name__ == "__main__":
    main()
