#!/usr/bin/env python3
"""Prepare and run the native worker TLS rotation for a Kolla deployment.

``prepare`` is safe to run unattended (a daily systemd timer). It reads the
active preparation and selected grant and reports their validity. A leaf's
seven days start when it is minted, so the next credential generation (new CA
and worker leaf, same worker SSH key) is minted on the deployment host only
once the active leaf has at most ``--mint-hours`` (120) left and no unused
prepared generation with at least ``--min-prepared-hours`` (120) of its own
remains; an older unused generation is discarded. The status file holds the
exact ``window`` command. It never touches the controllers, the database or
the worker, and exits 2 when the active leaf or CA has less than
``--alert-hours`` (96) left or the selected grant (which ends about 49 hours
before the leaf) has less than 24 hours left, so with daily runs the unit
fails at least a day before native runs stop.

``auto`` is the scheduled unattended rotation (systemd timer, hourly 18:00 to
21:00 UTC). Once the selected grant has at most ``--window-hours`` (48) left it
mints a fresh generation and runs ``window``. It defers to the next scheduled
run, changing nothing, while another ``kolla-ansible`` runs or a native run
holds the environment. If a window fails, it writes ``window-failed`` in the
status directory and every later run alerts instead of retrying until a person
removes that file. Otherwise it reports like ``prepare`` and alerts on the same
thresholds.

``window`` is the offline rotation (``auto`` or an operator). It stops the Hub API
on every controller for a few minutes and needs a drained environment. Steps:
suspend the selected grant, disable native and reconfigure, stop the build
worker, stop the API and write the paired backup and barrier, drain probe,
``preparation-evidence``, ``rotate-worker-tls``, ``rotate-preparation``,
stage the new credential generation, enable native, reconfigure the
controllers and the build worker, and register and select a grant that fits
the new leaf. If a step fails, the Hub is brought back with native disabled
and the command exits non-zero.

Run as the Kolla deployment user (passwordless ``sudo`` on the deployment host
and the controllers). Paths default to the DMS Lab layout; override them in a
JSON file passed with ``--config``.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import gzip
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

HOUR = 3600


@dataclasses.dataclass
class Config:
    environment_id: str = "873d0554-4ae9-4309-b31f-c23e3108eeca"
    profile: str = "cpu-native"
    controllers: tuple[str, ...] = ("dms-controller1", "dms-controller2", "dms-controller3")
    controller_addresses: tuple[str, ...] = ("172.30.0.11", "172.30.0.12", "172.30.0.13")
    db_host: str = "172.30.0.13"
    build_worker: str = "palimpsest-hub-build-worker-034"
    build_worker_address: str = "ubuntu@172.30.103.130"
    build_worker_ssh_key: str = "/etc/kolla/palimpsest-build-worker/id_ed25519"
    build_worker_known_hosts: str = "/etc/kolla/palimpsest-build-worker/known_hosts"
    kolla_dir: str = "/etc/kolla"
    kolla_venv: str = "/etc/kolla/.venv"
    inventory: str = "/etc/kolla/multinode"
    native_globals: str = "/etc/kolla/globals.d/zz-palimpsest-native.yml"
    native_stage_vars: str = "/etc/kolla/palimpsest-native/native-stage.yml"
    release_globals: str = "/etc/kolla/globals.d/zz-palimpsest-release-035.yml"
    passwords: str = "/etc/kolla/passwords.yml"
    native_action_playbook: str = "plm-native-action.yml"
    secrets_profile_dir: str = "/etc/palimpsest-native-secrets/profiles/cpu-native"
    # deployment host (root-owned private state)
    state_root: str = "/root/plm-rot"
    custody_dir: str = "/root/palimpsest-native-custody"
    archive_dir: str = "/root/palimpsest-native-archive"
    worker_ssh_key: str = "/root/palimpsest-native-archive/native-cpu-02/worker.key"
    db_connection: str = "/root/palimpsest-native-enroll/connection.json"
    clouds_yaml: str = "/root/plm-rot/clouds/clouds.yaml"
    worker_cloud: str = "plm-native-worker"
    # controller1 private inputs for the one-off admin container
    c1_schema_dir: str = "/root/palimpsest-native-schema"
    c1_rotation_dir: str = "/root/plm-rot-c1"
    c1_drain_dir: str = "/root/plm-rot-drain"
    c1_barrier_dir: str = "/root/palimpsest-native-barrier"
    c1_qualification_dir: str = "/root/palimpsest-native-qualification"
    ordinary_user: str = "palimpsest_kolla"
    hub_ready_url: str = "https://palimpsest.dmslab.re.kr/v1/ready"
    status_dir: str = "/var/lib/palimpsest-native-tls"
    log_dir: str = "/var/log/palimpsest-native-tls"

    @classmethod
    def load(cls, path: str | None) -> Config:
        if not path:
            return cls()
        data = json.loads(Path(path).read_text())
        fields = {f.name for f in dataclasses.fields(cls)}
        unknown = set(data) - fields
        if unknown:
            raise SystemExit(f"unknown config keys: {sorted(unknown)}")
        for key in ("controllers", "controller_addresses"):
            if key in data:
                data[key] = tuple(data[key])
        return cls(**data)


class StepError(RuntimeError):
    pass


# ---------------------------------------------------------------- pure helpers


def next_generation(today: dt.date, existing: set[str]) -> tuple[str, str]:
    """Credential and preparation generation names for a new rotation, unique per day."""
    for suffix in [""] + [chr(c) for c in range(ord("b"), ord("z") + 1)]:
        cred, prep = f"g{today:%Y%m%d}{suffix}", f"p{today:%Y%m%d}{suffix}"
        if cred not in existing and prep not in existing:
            return cred, prep
    raise StepError("no free generation name for today")


def fit_grant(base: dict, generation: str, leaf_not_after: int, grant_id: str, margin: int = HOUR) -> dict:
    """Copy the selected grant to a new preparation generation with an expiry inside the leaf validity.

    The Hub requires max(expires + 48 h, cleanup_expires) < leaf notAfter. The
    cleanup window keeps the base grant's length; the expiry is rounded down to
    the hour after a safety margin.
    """
    cleanup_window = int(base["cleanup_expires_unix"]) - int(base["expires_unix"])
    if cleanup_window <= 0:
        raise StepError("base grant has no cleanup window")
    expires = (leaf_not_after - max(48 * HOUR, cleanup_window) - margin) // HOUR * HOUR
    if expires <= int(time.time()) + HOUR:
        raise StepError("the new leaf leaves no room for a run grant")
    grant = {k: v for k, v in base.items() if k != "recovery"}
    grant.update(
        grant_id=grant_id,
        preparation_generation=generation,
        expires_unix=expires,
        cleanup_expires_unix=expires + cleanup_window,
    )
    assert max(grant["expires_unix"] + 48 * HOUR, grant["cleanup_expires_unix"]) < leaf_not_after
    return grant


def next_grant_id(current: str) -> str:
    match = re.fullmatch(r"(.*-)(\d+)", current)
    if not match:
        raise StepError(f"cannot derive the next grant id from {current}")
    return f"{match.group(1)}{int(match.group(2)) + 1:0{len(match.group(2))}d}"


def derive_profile(base: dict, preparation: str, credentials: str) -> dict:
    return {**base, "preparation_generation": preparation, "credentials_generation": credentials}


def canonical_json(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def switch_generation_vars(text: str, profile: str, old: tuple[str, str], new: tuple[str, str]) -> str:
    """Point the credential map and the profile's two generation fields at the new generation."""
    (old_cred, old_prep), (new_cred, new_prep) = old, new
    replacements = [
        (rf"(?m)^  {re.escape(profile)}: {re.escape(old_cred)}$", f"  {profile}: {new_cred}"),
        (rf"(?m)^    preparation_generation: {re.escape(old_prep)}$", f"    preparation_generation: {new_prep}"),
        (rf"(?m)^    credentials_generation: {re.escape(old_cred)}$", f"    credentials_generation: {new_cred}"),
    ]
    for pattern, replacement in replacements:
        text, count = re.subn(pattern, replacement, text)
        if count != 1:
            raise StepError(f"expected one match for {pattern}, found {count}")
    return text


def set_native_enabled(text: str, enabled: bool) -> str:
    want = "true" if enabled else "false"
    text, count = re.subn(
        r"(?m)^palimpsest_native_sql_enabled: (true|false)$", f"palimpsest_native_sql_enabled: {want}", text
    )
    if count != 1:
        raise StepError("palimpsest_native_sql_enabled not found exactly once")
    return text


def merge_credentials(passwords: dict, fragment: dict, profile: str, old: str, new: str) -> list[str]:
    """Add the new generation's CA, CA key and worker SSH key; carry Ceph config and issuer keyring over."""
    added = []
    for kind in ("ca_cert", "ca_key", "worker_ssh_private_key"):
        key = f"palimpsest_native_{kind}"
        if new in passwords[key][profile]:
            raise StepError(f"{key} already has {new}")
        passwords[key][profile][new] = fragment[key][profile][new]
        added.append(key)
    for kind in ("ceph_conf", "issuer_keyring"):
        key = f"palimpsest_native_{kind}"
        if new in passwords[key][profile]:
            raise StepError(f"{key} already has {new}")
        passwords[key][profile][new] = passwords[key][profile][old]
        added.append(key)
    return added


def barrier_record(
    controllers: tuple[str, ...], dump_sha256: str, purpose: str, now: int, ttl: int = 2 * HOUR
) -> bytes:
    return json.dumps(
        {
            "controllers": sorted(controllers),
            "expires_at": now + ttl,
            "issued_at": now,
            "legacy_writers_excluded": True,
            "maintenance_barrier": True,
            "no_bound_open_runs_or_effects": True,
            "paired_sql_backup_sha256": dump_sha256,
            "purpose": purpose,
        },
        separators=(",", ":"),
    ).encode()


def image_ref(release_globals: str) -> str:
    match = re.search(r"(?m)^palimpsest_api_image_ref: (\S+@sha256:[0-9a-f]{64})$", release_globals)
    if not match:
        raise StepError("palimpsest_api_image_ref with a digest not found")
    return match.group(1)


def evaluate(preparation: dict, now: int, alert_hours: int) -> dict:
    validity = preparation["preparation"]["tls_validity"]
    leaf_left = validity["leaf_not_after_unix"] - now
    ca_left = validity["ca_not_after_unix"] - now
    return {
        "generation": preparation["generation"],
        "credential_generation": preparation["credential_generation"],
        "state": preparation["state"],
        "drained": preparation["drained"],
        "leaf_not_after": iso(validity["leaf_not_after_unix"]),
        "ca_not_after": iso(validity["ca_not_after_unix"]),
        "leaf_hours_left": round(leaf_left / HOUR, 1),
        "ca_hours_left": round(ca_left / HOUR, 1),
        "alert": leaf_left < alert_hours * HOUR or ca_left < alert_hours * HOUR,
    }


def iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.UTC).isoformat()


# ---------------------------------------------------------------- side effects


class Runner:
    def __init__(self, cfg: Config, log: Path | None):
        self.cfg = cfg
        self.log_path = log
        self.log = os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640), "a") if log else None

    def note(self, message: str) -> None:
        line = f"{dt.datetime.now(dt.UTC):%H:%M:%SZ} {message}"
        print(line, flush=True)
        if self.log:
            self.log.write(line + "\n")
            self.log.flush()

    def run(
        self,
        command: list[str],
        *,
        input: bytes | None = None,
        check: bool = True,
        timeout: int = 1800,
        cwd: str | None = None,
    ) -> str:
        out = subprocess.run(command, input=input, capture_output=True, timeout=timeout, cwd=cwd)
        if self.log:
            self.log.write(f"$ {shlex.join(command)[:400]} -> {out.returncode}\n")
        if check and out.returncode != 0:
            raise StepError(
                f"{shlex.join(command)[:200]} failed rc={out.returncode}: {out.stderr.decode(errors='replace')[-400:]}"
            )
        return out.stdout.decode(errors="replace")

    def sudo(self, *args: str, input: bytes | None = None, check: bool = True) -> str:
        return self.run(["sudo", "-n", *args], input=input, check=check)

    def read_root(self, path: str) -> str:
        return self.sudo("cat", path)

    def write_root(self, path: str, data: bytes, mode: str = "0600") -> None:
        self.sudo("install", "-m", mode, "/dev/stdin", path, input=data)

    def ssh(self, address: str, command: str, *, input: bytes | None = None, check: bool = True) -> str:
        return self.run(
            ["ssh", "-n" if input is None else "-T", "-o", "BatchMode=yes", address, command], input=input, check=check
        )

    def ssh_ok(self, address: str, command: str) -> bool:
        return (
            subprocess.run(
                ["ssh", "-n", "-o", "BatchMode=yes", address, command], capture_output=True, timeout=120
            ).returncode
            == 0
        )

    def admin(self, *args: str) -> str:
        """`palimpsest admin native ...` in a one-off API container on controller1 with the private inputs mounted."""
        cfg = self.cfg
        image = image_ref(self.read_root(cfg.release_globals))
        mounts = [
            f"{cfg.c1_schema_dir}:/native:ro",
            f"{cfg.c1_rotation_dir}:/rot:ro",
            f"{cfg.c1_drain_dir}:/drain:ro",
            f"{cfg.c1_barrier_dir}:/barrier:ro",
            f"{cfg.c1_qualification_dir}:/q:ro",
        ]
        command = ["sudo", "-n", "docker", "run", "--rm", "--user", "0:0", "--network", "host"]
        for mount in mounts:
            command += ["-v", mount]
        command += ["--entrypoint", "palimpsest", image, "admin", "native", *args]
        out = self.ssh(cfg.controller_addresses[0], shlex.join(command))
        return "\n".join(line for line in out.splitlines() if "host journal is unavailable" not in line)

    def admin_json(self, *args: str) -> dict:
        lines = [line for line in self.admin(*args).splitlines() if line.startswith("{")]
        if not lines:
            raise StepError(f"admin {args[0]} returned no JSON")
        return json.loads(lines[-1])

    def sql(self, query: str) -> list[list[str]]:
        program = (
            "import json,os,subprocess,sys,tempfile\n"
            "d=json.load(open(sys.argv[1]))\n"
            "fd,p=tempfile.mkstemp(dir='/dev/shm')\n"
            "os.write(fd,('[client]\\nuser=%s\\npassword=%s\\nssl=1\\n'%(d['user'],d['password'])).encode());os.close(fd)\n"
            "try: sys.stdout.write(subprocess.run(['mariadb','--defaults-extra-file='+p,'-h',sys.argv[2],"
            "'palimpsest_native','-N','-B','-e',sys.argv[3]],capture_output=True,text=True,check=True).stdout)\n"
            "finally: os.unlink(p)\n"
        )
        out = self.sudo("python3", "-c", program, self.cfg.db_connection, self.cfg.db_host, query)
        return [line.split("\t") for line in out.splitlines() if line]

    def kolla(self, label: str, *args: str) -> None:
        env = ["env", f"PATH={self.cfg.kolla_venv}/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"]
        self.note(f"kolla {label}")
        self.run([*env, "kolla-ansible", *args], timeout=3600)

    def reconfigure_controllers(self) -> None:
        self.kolla(
            "reconfigure controllers",
            "reconfigure",
            "-i",
            self.cfg.inventory,
            "--tags",
            "palimpsest",
            "--limit",
            ",".join(self.cfg.controllers),
            "--skip-tags",
            "haproxy",
            "-e",
            json.dumps(
                {
                    "kolla_ansible_delegate_facts_hosts": [],
                    "palimpsest_run_preconditions": False,
                    "palimpsest_source_mode": False,
                }
            ),
        )

    def reconfigure_build_worker(self) -> None:
        self.kolla(
            "reconfigure build worker",
            "reconfigure",
            "-i",
            self.cfg.inventory,
            "-p",
            f"{self.cfg.kolla_venv}/share/kolla-ansible/ansible/palimpsest-build-worker.yml",
            "--limit",
            self.cfg.build_worker,
        )

    def build_worker_ssh(self, command: str) -> str:
        cfg = self.cfg
        return self.run(
            [
                "ssh",
                "-n",
                "-o",
                "BatchMode=yes",
                "-i",
                cfg.build_worker_ssh_key,
                "-o",
                f"UserKnownHostsFile={cfg.build_worker_known_hosts}",
                cfg.build_worker_address,
                command,
            ]
        )

    def native_action(self, action: str, barrier_name: str, barrier_sha: str, extra: dict | None = None) -> None:
        cfg = self.cfg
        files = sorted(Path(cfg.kolla_dir, "globals.d").glob("*.yml"))
        args = ["-e", f"@{cfg.kolla_dir}/globals.yml", "-e", f"@{cfg.passwords}"] if action == "native_stage" else []
        for path in files:
            args += ["-e", f"@{path}"]
        args += [
            "-e",
            f"@{cfg.native_stage_vars}",
            "-e",
            f"CONFIG_DIR={cfg.kolla_dir}",
            "-e",
            f"kolla_action={action}",
            "-e",
            "palimpsest_native_sql_enabled=false",
            "-e",
            f"palimpsest_native_offline_receipt={cfg.c1_barrier_dir}/{barrier_name}",
            "-e",
            f"palimpsest_native_offline_receipt_sha256={barrier_sha}",
        ]
        for key, value in (extra or {}).items():
            args += ["-e", f"{key}={value}"]
        env = ["env", f"PATH={cfg.kolla_venv}/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"]
        self.note(f"native action {action}")
        # Kolla's ansible.cfg and role path resolve from its playbook directory.
        playbooks = f"{cfg.kolla_venv}/share/kolla-ansible/ansible"
        self.run(
            [*env, "ansible-playbook", "-i", cfg.inventory, *args, cfg.native_action_playbook],
            timeout=1800,
            cwd=playbooks,
        )


def existing_generations(runner: Runner) -> set[str]:
    cfg = runner.cfg
    names = runner.sudo(
        "sh",
        "-c",
        f"ls {shlex.quote(cfg.state_root)}/custody {shlex.quote(cfg.state_root)}/profiles 2>/dev/null || true",
    )
    found = set(re.findall(r"(?:passwords-native-|profile-)([gp][0-9a-z-]+?)(?:\.json)", names))
    rows = runner.sql(
        f"select generation, credential_generation from palimpsest_native_preparations where environment_id='{runner.cfg.environment_id}'"
    )
    for row in rows:
        found.update(row)
    return found


def preparer_dir(cfg: Config, credential_generation: str) -> str:
    return f"/root/plm-rot-preparer-{credential_generation}"


def fragment_path(cfg: Config, credential_generation: str) -> str:
    return f"{cfg.state_root}/custody/passwords-native-{credential_generation}.json"


# ---------------------------------------------------------------- prepare


def plan_prepare(
    active_cred: str, active_leaf_left: int, prepared: dict | None, now: int, mint_hours: int, min_prepared_hours: int
) -> tuple[str, str | None]:
    """Decide what the daily ``prepare`` run does: ("reuse" | "mint" | "wait", generation to discard).

    A leaf starts its (at most seven day) validity when it is minted, not when the
    window installs it, so material is minted only when it is needed: when the
    active leaf has at most ``mint_hours`` left. A prepared generation that became
    active is used, not prepared; an unused one is kept while its own leaf still
    has ``min_prepared_hours`` left, otherwise it is discarded.
    """
    unused = prepared is not None and prepared["credential_generation"] != active_cred
    if unused and prepared["leaf_not_after_unix"] - now >= min_prepared_hours * HOUR:
        return "reuse", None
    discard = prepared["credential_generation"] if unused else None
    return ("mint" if active_leaf_left <= mint_hours * HOUR else "wait"), discard


def openssl_date(text: str) -> int:
    """Epoch of an `openssl x509 -enddate` value such as 'Dec  21 09:41:18 2026 GMT'."""
    value = " ".join(text.split())
    return int(dt.datetime.strptime(value, "%b %d %H:%M:%S %Y GMT").replace(tzinfo=dt.UTC).timestamp())


def plan_auto(grant_left: int, window_hours: int, failed: bool, kolla_running: bool, environment_ready: bool) -> str:
    """Decide what the scheduled ``auto`` run does: "failed" | "wait" | "defer" | "rotate"."""
    if failed:
        return "failed"  # an earlier unattended window failed; a person must review before the next one
    if grant_left > window_hours * HOUR:
        return "wait"
    if kolla_running or not environment_ready:
        return "defer"  # nothing changed; the next scheduled run retries
    return "rotate"


def _kolla_running(runner: Runner) -> bool:
    cfg = runner.cfg
    pattern = f"^{cfg.kolla_venv}/bin/python3 {cfg.kolla_venv}/bin/kolla-ansible"
    return bool(runner.run(["pgrep", "-f", pattern], check=False).strip())


def _read_active(runner: Runner, now: int, alert_hours: int) -> tuple[dict, dict]:
    """Active preparation evidence and a status summary including the selected grant."""
    cfg = runner.cfg
    evidence = runner.admin_json(
        "preparation-evidence", cfg.environment_id, "--connection-file", "/native/admin-connection.json"
    )
    active = evaluate(evidence, now, alert_hours)
    [[grant_id, grant_expires, state, operation]] = runner.sql(
        "select g.grant_id, g.expires_us div 1000000, e.state, coalesce(e.operation_id,'') from"
        " palimpsest_native_environments e join palimpsest_native_grants g"
        f" on g.environment_id=e.environment_id and g.grant_id=e.grant_id where e.environment_id='{cfg.environment_id}'"
    )
    active.update(
        grant_id=grant_id,
        grant_expires=iso(int(grant_expires)),
        grant_expires_unix=int(grant_expires),
        leaf_not_after_unix=evidence["preparation"]["tls_validity"]["leaf_not_after_unix"],
        environment_ready=state == "ready" and not operation,
    )
    active["alert"] = active["alert"] or int(grant_expires) - now < 24 * HOUR
    return evidence, active


def _load_prepared(runner: Runner, active_cred: str) -> dict | None:
    """The last prepared generation from the status file, if its material still exists."""
    status_path = Path(runner.cfg.status_dir) / "status.json"
    if not _exists(runner, status_path):
        return None
    prepared = json.loads(runner.read_root(str(status_path))).get("prepared")
    if not prepared:
        return None
    if "leaf_not_after_unix" not in prepared:  # status written before 2026-12-14
        prepared = {**prepared, "leaf_not_after_unix": openssl_date(prepared["leaf_not_after"])}
    if prepared["credential_generation"] != active_cred and not _exists(
        runner, Path(fragment_path(runner.cfg, prepared["credential_generation"]))
    ):
        return None
    return prepared


def _discard(runner: Runner, generation: str) -> None:
    runner.note(f"discarding unused prepared generation {generation}")
    runner.sudo("rm", "-rf", "--", preparer_dir(runner.cfg, generation), fragment_path(runner.cfg, generation))


def _mint(runner: Runner, now: int) -> dict:
    cfg = runner.cfg
    cred, prep = next_generation(dt.datetime.fromtimestamp(now, dt.UTC).date(), existing_generations(runner))
    directory = preparer_dir(cfg, cred)
    runner.sudo("install", "-d", "-m", "0700", directory)
    runner.note(f"minting {cred}")
    runner.sudo(
        f"{cfg.kolla_venv}/bin/palimpsest",
        "admin",
        "native",
        "material",
        "--profile",
        cfg.profile,
        "--generation",
        cred,
        "--journal-key-id",
        f"unused{cred}",
        "--output",
        fragment_path(cfg, cred),
        "--preparer-dir",
        directory,
        "--reuse-worker-ssh-key",
        cfg.worker_ssh_key,
    )
    runner.sudo("openssl", "verify", "-CAfile", f"{directory}/ca.pem", f"{directory}/server.pem")
    runner.sudo("cmp", f"{directory}/worker-ssh.key", cfg.worker_ssh_key)
    ends = {
        name: openssl_date(
            runner.sudo("openssl", "x509", "-in", f"{directory}/{name}.pem", "-noout", "-enddate")
            .strip()
            .split("=", 1)[1]
        )
        for name in ("ca", "server")
    }
    return {
        "credential_generation": cred,
        "preparation_generation": prep,
        "minted_unix": now,
        "ca_not_after": iso(ends["ca"]),
        "leaf_not_after": iso(ends["server"]),
        "leaf_not_after_unix": ends["server"],
    }


def _write_status(runner: Runner, report: dict) -> None:
    cfg = runner.cfg
    if "prepared" in report:
        p = report["prepared"]
        report["window_command"] = (
            f"{cfg.kolla_venv}/bin/python {Path(__file__).resolve()} window "
            f"--credential-generation {p['credential_generation']} --preparation-generation {p['preparation_generation']}"
        )
    report["kolla_running"] = _kolla_running(runner)
    runner.sudo("install", "-d", "-m", "0755", cfg.status_dir)
    runner.write_root(
        str(Path(cfg.status_dir) / "status.json"), (json.dumps(report, indent=1) + "\n").encode(), mode="0644"
    )
    print(json.dumps(report, indent=1))


def _alert(active: dict) -> int:
    if not active["alert"]:
        return 0
    print(
        f"ALERT: active worker leaf expires {active['leaf_not_after']} (grant {active['grant_id']} expires"
        f" {active['grant_expires']}); run the window",
        file=sys.stderr,
    )
    return 2


def prepare(runner: Runner, args: argparse.Namespace) -> int:
    now = int(time.time())
    evidence, active = _read_active(runner, now, args.alert_hours)
    report = {"checked_at": iso(now), "active": active}
    prepared = _load_prepared(runner, evidence["credential_generation"])
    action, discard = plan_prepare(
        evidence["credential_generation"],
        active["leaf_not_after_unix"] - now,
        prepared,
        now,
        args.mint_hours,
        args.min_prepared_hours,
    )
    if discard:
        _discard(runner, discard)
    if action == "reuse":
        report["prepared"] = prepared
        runner.note(f"prepared generation {prepared['credential_generation']} is ready")
    elif action == "wait":
        report["next_mint_after"] = iso(active["leaf_not_after_unix"] - args.mint_hours * HOUR)
        runner.note(f"active leaf has {active['leaf_hours_left']} h left; next mint after {report['next_mint_after']}")
    else:
        report["prepared"] = _mint(runner, now)
    _write_status(runner, report)
    return _alert(active)


def auto(runner: Runner, args: argparse.Namespace) -> int:
    """Scheduled unattended rotation: rotate once the selected grant is close to expiry."""
    cfg = runner.cfg
    marker = Path(cfg.status_dir) / "window-failed"
    now = int(time.time())
    evidence, active = _read_active(runner, now, args.alert_hours)
    active_cred = evidence["credential_generation"]
    report = {
        "checked_at": iso(now),
        "active": active,
        "window_after": iso(active["grant_expires_unix"] - args.window_hours * HOUR),
    }
    prepared = _load_prepared(runner, active_cred)
    if prepared and prepared["credential_generation"] != active_cred:
        report["prepared"] = prepared
    failed = _exists(runner, marker)
    decision = plan_auto(
        active["grant_expires_unix"] - now,
        args.window_hours,
        failed,
        _kolla_running(runner),
        active["environment_ready"],
    )
    report["decision"] = decision
    runner.note(f"auto: {decision} (grant {active['grant_id']} expires {active['grant_expires']})")
    if decision == "failed":
        report["failure"] = runner.read_root(str(marker)).strip()
        _write_status(runner, report)
        print(f"ALERT: an unattended window failed; review, then remove {marker}", file=sys.stderr)
        return 2
    if decision != "rotate":
        _write_status(runner, report)
        return _alert(active)
    # Mint right before the window so the new leaf starts its seven days now.
    fresh = (
        prepared is not None
        and prepared["credential_generation"] != active_cred
        and prepared["leaf_not_after_unix"] - now >= args.fresh_hours * HOUR
    )
    if not fresh:
        if prepared and prepared["credential_generation"] != active_cred:
            _discard(runner, prepared["credential_generation"])
        prepared = _mint(runner, now)
        report["prepared"] = prepared
        _write_status(runner, report)
    window_args = argparse.Namespace(
        credential_generation=prepared["credential_generation"],
        preparation_generation=prepared["preparation_generation"],
        dry_run=False,
    )
    try:
        rc = window(runner, window_args)
    except StepError as exc:  # preflight refusal: nothing changed
        runner.note(f"auto: window preflight refused: {exc}; the next scheduled run retries")
        report["decision"] = "defer"
        _write_status(runner, report)
        return _alert(active)
    if rc != 0:
        detail = f"{iso(int(time.time()))} window for {prepared['credential_generation']} failed; log {runner.log_path}"
        runner.write_root(str(marker), (detail + "\n").encode(), mode="0644")
        report.update(decision="failed", failure=detail)
        _write_status(runner, report)
        return 1
    now = int(time.time())
    _, active = _read_active(runner, now, args.alert_hours)
    _write_status(
        runner,
        {
            "checked_at": iso(now),
            "active": active,
            "decision": "rotated",
            "window_after": iso(active["grant_expires_unix"] - args.window_hours * HOUR),
        },
    )
    return 0


def _exists(runner: Runner, path: Path) -> bool:
    return subprocess.run(["sudo", "-n", "test", "-e", str(path)], capture_output=True).returncode == 0


# ---------------------------------------------------------------- window


def window(runner: Runner, args: argparse.Namespace) -> int:
    cfg = runner.cfg
    new_cred, new_prep = args.credential_generation, args.preparation_generation
    directory, fragment = preparer_dir(cfg, new_cred), fragment_path(cfg, new_cred)
    for path in (f"{directory}/server.pem", f"{directory}/ca.pem", fragment, cfg.clouds_yaml):
        if not _exists(runner, Path(path)):
            raise StepError(f"missing {path} (run prepare; install the scoped clouds.yaml)")
    if runner.run(
        ["pgrep", "-f", f"^{cfg.kolla_venv}/bin/python3 {cfg.kolla_venv}/bin/kolla-ansible"], check=False
    ).strip():
        if not args.dry_run:
            raise StepError("another kolla-ansible run is active")
        runner.note("warning: another kolla-ansible run is active; the window would refuse to start")
    [env_row] = runner.sql(
        f"select state, preparation_generation, grant_id, coalesce(operation_id,'') from palimpsest_native_environments where environment_id='{cfg.environment_id}'"
    )
    state, old_prep, grant_id, operation = env_row
    if state != "ready" or operation:
        raise StepError(f"environment is {state} with operation {operation or 'none'}")
    evidence = runner.admin_json(
        "preparation-evidence", cfg.environment_id, "--connection-file", "/native/admin-connection.json"
    )
    old_cred = evidence["credential_generation"]
    # `drained` is only true once the API is stopped; the window checks it after the barrier.
    if not _exists(runner, Path(f"{cfg.state_root}/profiles/profile-{old_prep}.json")):
        raise StepError(f"missing reviewed profile for {old_prep}")
    if not runner.ssh_ok(cfg.controller_addresses[0], f"sudo -n test -e {cfg.c1_schema_dir}/grant-{grant_id}.json"):
        raise StepError(f"missing grant file for {grant_id}")
    runner.note(f"rotating {old_prep}/{old_cred} -> {new_prep}/{new_cred}, grant {grant_id}")
    if args.dry_run:
        runner.note("dry run: preflight passed; nothing changed")
        return 0
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    workdir = f"{cfg.kolla_dir}/palimpsest-rotation-{new_cred}-{stamp}"
    os.makedirs(workdir, mode=0o700)
    for path in (cfg.native_globals, cfg.native_stage_vars):
        runner.sudo("cp", "-p", path, f"{workdir}/{Path(path).name}.before")
    runner.note(f"workdir {workdir}")

    native_disabled = False
    try:
        runner.note(
            json.dumps(
                runner.admin_json(
                    "grant",
                    "suspend",
                    cfg.environment_id,
                    grant_id,
                    "--connection-file",
                    "/native/admin-connection.json",
                )
            )
        )
        # Stop the build worker before any controller reconfigure: that reconfigure recreates the Hub API, and a
        # build worker whose claim is cut by it halts with retained state (WorkerHalted). _safe_stop restarts it.
        runner.note(
            runner.build_worker_ssh(
                "sudo -n docker stop -t 60 palimpsest_hub_build_worker >/dev/null && echo build-worker-stopped"
            ).strip()
        )
        _edit_root(runner, cfg.native_globals, lambda text: set_native_enabled(text, False))
        native_disabled = True
        runner.reconfigure_controllers()
        barrier_name, barrier_sha = _start_barrier(runner, workdir, f"native worker TLS rotation {new_prep}/{new_cred}")
        _probe(runner, barrier_name, barrier_sha)
        prep_file = f"{cfg.state_root}/prep/prep-{new_cred}.json"
        prep_raw = runner.admin(
            "preparation-evidence", cfg.environment_id, "--connection-file", "/native/admin-connection.json"
        )
        prep_bytes = ([line for line in prep_raw.splitlines() if line.startswith("{")][-1] + "\n").encode()
        runner.write_root(prep_file, prep_bytes)
        prep_sha = hashlib.sha256(prep_bytes).hexdigest()
        if not json.loads(prep_bytes)["drained"]:
            raise StepError("preparation evidence is not drained")
        _probe(runner, barrier_name, barrier_sha)
        rotation_file = f"{cfg.state_root}/rotation/rotation-{new_cred}.json"
        runner.sudo(
            "env",
            f"OS_CLIENT_CONFIG_FILE={cfg.clouds_yaml}",
            f"{cfg.kolla_venv}/bin/palimpsest",
            "admin",
            "native",
            "rotate-worker-tls",
            "--barrier-file",
            f"{cfg.state_root}/barrier/barrier.json",
            "--barrier-sha256",
            barrier_sha,
            "--probe-file",
            f"{cfg.state_root}/barrier/probe.json",
            "--preparation-file",
            prep_file,
            "--preparation-sha256",
            f"sha256:{prep_sha}",
            "--worker-ssh-key",
            cfg.worker_ssh_key,
            "--worker-tls-dir",
            directory,
            "--worker-cloud",
            cfg.worker_cloud,
            "--generation",
            new_prep,
            "--credential-generation",
            new_cred,
            "--output",
            rotation_file,
        )
        rotation_bytes = runner.read_root(rotation_file).encode()
        rotation = json.loads(rotation_bytes)
        rotation_sha = hashlib.sha256(rotation_bytes).hexdigest()
        runner.note(
            f"rotate-worker-tls evidence sha256:{rotation_sha} leaf {iso(rotation['tls_validity']['leaf_not_after_unix'])}"
        )
        base_profile = json.loads(runner.read_root(f"{cfg.state_root}/profiles/profile-{old_prep}.json"))
        profile_bytes = canonical_json(derive_profile(base_profile, new_prep, new_cred)) + b"\n"
        profile_file = f"{cfg.state_root}/profiles/profile-{new_prep}.json"
        runner.write_root(profile_file, profile_bytes)
        for name, data in ((f"rotation-{new_cred}.json", rotation_bytes), (f"profile-{new_prep}.json", profile_bytes)):
            runner.ssh(
                cfg.controller_addresses[0],
                f"sudo -n install -m 0600 /dev/stdin {cfg.c1_rotation_dir}/{name}",
                input=data,
            )
        _probe(runner, barrier_name, barrier_sha)
        runner.note(
            json.dumps(
                runner.admin_json(
                    "rotate-preparation",
                    "--connection-file",
                    "/native/op-connection.json",
                    "--inspector-connection-file",
                    "/native/connection.json",
                    "--ordinary-user",
                    cfg.ordinary_user,
                    "--barrier-file",
                    f"/barrier/{barrier_name}",
                    "--barrier-sha256",
                    barrier_sha,
                    "--probe-file",
                    "/drain/drain-probe.json",
                    "--receipt-id",
                    str(uuid.uuid4()),
                    "--rotation-file",
                    f"/rot/rotation-{new_cred}.json",
                    "--rotation-sha256",
                    f"sha256:{rotation_sha}",
                    "--new-profile-file",
                    f"/rot/profile-{new_prep}.json",
                )
            )
        )
        _stage_generation(runner, workdir, (old_cred, old_prep), (new_cred, new_prep))
        _probe(runner, barrier_name, barrier_sha)
        runner.native_action("native_stage", barrier_name, barrier_sha)
        _edit_root(runner, cfg.native_globals, lambda text: set_native_enabled(text, True))
        native_disabled = False
        runner.reconfigure_controllers()
        runner.reconfigure_build_worker()
        _register_grant(runner, grant_id, new_prep, rotation["tls_validity"]["leaf_not_after_unix"])
        _verify(runner, new_prep)
        runner.note("rotation complete")
        return 0
    except (StepError, subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        runner.note(f"FAILED: {exc}")
        _safe_stop(runner, native_disabled)
        return 1


def _edit_root(runner: Runner, path: str, change) -> None:
    current = runner.read_root(path)
    updated = change(current)
    if updated != current:
        runner.sudo(
            "sh",
            "-c",
            f"cat > {shlex.quote(path)}.tmp && chmod --reference={shlex.quote(path)} {shlex.quote(path)}.tmp && "
            f"chown --reference={shlex.quote(path)} {shlex.quote(path)}.tmp && mv {shlex.quote(path)}.tmp {shlex.quote(path)}",
            input=updated.encode(),
        )


def _start_barrier(runner: Runner, workdir: str, purpose: str) -> tuple[str, str]:
    cfg = runner.cfg
    runner.note("stopping Hub API and worker on every controller")
    for address in cfg.controller_addresses:
        runner.ssh(address, "sudo -n docker stop -t 30 palimpsest_hub_api palimpsest_hub_worker >/dev/null")
    users = "('palimpsest_kolla','palimpsest_native_api')"
    for address in cfg.controller_addresses:
        for (session,) in [
            row
            for row in _sql_on(runner, address, f"select ID from information_schema.PROCESSLIST where USER in {users}")
        ]:
            _sql_on(runner, address, f"KILL {int(session)}", check=False)
        [[left]] = _sql_on(
            runner, address, f"select count(*) from information_schema.PROCESSLIST where USER in {users}"
        )
        if left != "0":
            raise StepError(f"{address} still has {left} Hub database sessions")
    dump = _dump(runner)
    path = Path(workdir) / "pair.sql.gz"
    path.write_bytes(gzip.compress(dump, mtime=0))
    path.chmod(0o600)
    dump_sha = hashlib.sha256(dump).hexdigest()
    record = barrier_record(cfg.controllers, dump_sha, purpose, int(time.time()))
    name = f"rotation-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}.json"
    runner.sudo("install", "-d", "-m", "0700", f"{cfg.state_root}/barrier")
    runner.write_root(f"{cfg.state_root}/barrier/barrier.json", record)
    for address in cfg.controller_addresses:
        runner.ssh(
            address,
            f"sudo -n install -d -m 0700 {cfg.c1_barrier_dir} {cfg.c1_drain_dir} {cfg.c1_rotation_dir} && "
            f"sudo -n install -m 0600 /dev/stdin {cfg.c1_barrier_dir}/{name}",
            input=record,
        )
    sha = hashlib.sha256(record).hexdigest()
    runner.note(f"barrier {name} sha256 {sha} dump {dump_sha}")
    return name, sha


def _sql_on(runner: Runner, address: str, query: str, check: bool = True) -> list[list[str]]:
    program = (
        "import json,os,subprocess,sys,tempfile\n"
        "d=json.load(open(sys.argv[1]))\n"
        "fd,p=tempfile.mkstemp(dir='/dev/shm')\n"
        "os.write(fd,('[client]\\nuser=%s\\npassword=%s\\nssl=1\\n'%(d['user'],d['password'])).encode());os.close(fd)\n"
        "try: sys.stdout.write(subprocess.run(['mariadb','--defaults-extra-file='+p,'-h',sys.argv[2],'-N','-B','-e',sys.argv[3]],"
        "capture_output=True,text=True,check=True).stdout)\n"
        "finally: os.unlink(p)\n"
    )
    out = runner.sudo("python3", "-c", program, runner.cfg.db_connection, address, query, check=check)
    return [line.split("\t") for line in out.splitlines() if line]


def _dump(runner: Runner) -> bytes:
    program = (
        "import json,os,subprocess,sys,tempfile\n"
        "d=json.load(open(sys.argv[1]))\n"
        "fd,p=tempfile.mkstemp(dir='/dev/shm')\n"
        "os.write(fd,('[client]\\nuser=%s\\npassword=%s\\nssl=1\\n'%(d['user'],d['password'])).encode());os.close(fd)\n"
        "try: sys.stdout.buffer.write(subprocess.run(['mariadb-dump','--defaults-extra-file='+p,'-h',sys.argv[2],'--single-transaction',"
        "'--routines','--triggers','--databases','palimpsest_kolla','palimpsest_native'],capture_output=True,check=True).stdout)\n"
        "finally: os.unlink(p)\n"
    )
    out = subprocess.run(
        ["sudo", "-n", "python3", "-c", program, runner.cfg.db_connection, runner.cfg.db_host],
        capture_output=True,
        timeout=1800,
        check=True,
    )
    if b"-- Dump completed" not in out.stdout[-200:]:
        raise StepError("paired dump is incomplete")
    return out.stdout


def _probe(runner: Runner, barrier_name: str, barrier_sha: str) -> None:
    cfg = runner.cfg
    runner.native_action(
        "native_drain_probe",
        barrier_name,
        barrier_sha,
        {"palimpsest_native_drain_probe_path": f"{cfg.c1_drain_dir}/drain-probe.json"},
    )
    probe = runner.ssh(cfg.controller_addresses[0], f"sudo -n cat {cfg.c1_drain_dir}/drain-probe.json").encode()
    runner.write_root(f"{cfg.state_root}/barrier/probe.json", probe)
    data = json.loads(probe)
    if data["barrier_sha256"] != barrier_sha:
        raise StepError("drain probe is bound to another barrier")


def _stage_generation(runner: Runner, workdir: str, old: tuple[str, str], new: tuple[str, str]) -> None:
    cfg = runner.cfg
    (old_cred, _), (new_cred, _) = old, new
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    for address in cfg.controller_addresses:
        runner.ssh(
            address,
            f"sudo -n install -d -m 0700 {cfg.archive_dir} && "
            f"sudo -n mv {cfg.secrets_profile_dir}/{old_cred} {cfg.archive_dir}/staged-{cfg.profile}-{old_cred}-{stamp}",
        )
    runner.sudo("cp", "-p", cfg.passwords, f"{cfg.custody_dir}/passwords.yml.before-{new_cred}-{stamp}")
    merge = (
        "import json,os,sys,yaml\n"
        "path,frag,profile,old,new=sys.argv[1:6]\n"
        f"exec({json.dumps(_source(merge_credentials))})\n"
        "st=os.stat(path); pw=yaml.safe_load(open(path)); fr=json.load(open(frag))\n"
        "added=merge_credentials(pw,fr,profile,old,new)\n"
        "tmp=path+'.plm-tmp'; fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,st.st_mode&0o777)\n"
        "with os.fdopen(fd,'w') as h: yaml.safe_dump(pw,h,default_flow_style=False,sort_keys=True,width=4096)\n"
        "os.chown(tmp,st.st_uid,st.st_gid); os.replace(tmp,path); print('added',new,added)\n"
    )
    runner.note(
        runner.sudo(
            f"{cfg.kolla_venv}/bin/python",
            "-c",
            "class StepError(RuntimeError): pass\n" + merge,
            cfg.passwords,
            fragment_path(cfg, new_cred),
            cfg.profile,
            old_cred,
            new_cred,
        ).strip()
    )
    for path in (cfg.native_stage_vars, cfg.native_globals):
        _edit_root(runner, path, lambda text: switch_generation_vars(text, cfg.profile, old, new))


def _source(function) -> str:
    import inspect

    return inspect.getsource(function)


def _register_grant(runner: Runner, old_grant: str, new_prep: str, leaf_not_after: int) -> None:
    cfg = runner.cfg
    recovery = runner.admin_json(
        "recovery-digests", cfg.environment_id, "--connection-file", "/native/admin-connection.json"
    )
    if recovery.get("runs"):
        raise StepError("recovery digests list open runs; register the grant by hand")
    base = json.loads(
        runner.ssh(cfg.controller_addresses[0], f"sudo -n cat {cfg.c1_schema_dir}/grant-{old_grant}.json")
    )
    new_grant = next_grant_id(old_grant)
    grant = fit_grant(base, new_prep, leaf_not_after, new_grant)
    raw = canonical_json(grant) + b"\n"
    runner.ssh(
        cfg.controller_addresses[0],
        f"sudo -n sh -c 'umask 077; test ! -e {cfg.c1_schema_dir}/grant-{new_grant}.json && "
        f"cat > {cfg.c1_schema_dir}/grant-{new_grant}.json'",
        input=raw,
    )
    runner.note(f"grant {new_grant} expires {iso(grant['expires_unix'])} sha256 {hashlib.sha256(raw).hexdigest()}")
    runner.note(
        json.dumps(
            runner.admin_json(
                "grant",
                "register",
                cfg.environment_id,
                new_grant,
                "--connection-file",
                "/native/admin-connection.json",
                "--grant-file",
                f"/native/grant-{new_grant}.json",
            )
        )
    )
    runner.note(
        json.dumps(
            runner.admin_json(
                "grant", "select", cfg.environment_id, new_grant, "--connection-file", "/native/admin-connection.json"
            )
        )
    )


def _verify(runner: Runner, new_prep: str) -> None:
    cfg = runner.cfg
    [[state, prep, grant]] = runner.sql(
        f"select state, preparation_generation, grant_id from palimpsest_native_environments where environment_id='{cfg.environment_id}'"
    )
    if (state, prep) != ("ready", new_prep):
        raise StepError(f"environment is {state} at {prep}")
    for _ in range(30):
        try:
            with urllib.request.urlopen(cfg.hub_ready_url, timeout=10) as response:
                if response.status == 200:
                    runner.note(f"environment ready at {prep}, grant {grant}; Hub ready")
                    return
        except OSError:
            pass
        time.sleep(10)
    raise StepError("Hub /v1/ready did not return 200")


def _safe_stop(runner: Runner, native_disabled: bool) -> None:
    """Bring the Hub back with native disabled; leave everything else for the operator to review."""
    cfg = runner.cfg
    try:
        _edit_root(runner, cfg.native_globals, lambda text: set_native_enabled(text, False))
        runner.reconfigure_controllers()
        for address in cfg.controller_addresses:
            runner.ssh(address, "sudo -n docker start palimpsest_hub_api palimpsest_hub_worker >/dev/null")
        runner.reconfigure_build_worker()
        runner.build_worker_ssh("sudo -n docker start palimpsest_hub_build_worker >/dev/null")
        runner.note("safe stop: Hub restarted with native disabled; review the log before re-enabling")
    except (StepError, subprocess.SubprocessError, OSError) as exc:
        runner.note(f"SAFE STOP FAILED: {exc}; restore the Hub by hand")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="report validity and mint the next credential generation when needed")
    p.add_argument("--alert-hours", type=int, default=96)
    p.add_argument("--mint-hours", type=int, default=120, help="mint when the active leaf has at most this left")
    p.add_argument("--min-prepared-hours", type=int, default=120, help="discard an unused generation below this")
    a = sub.add_parser("auto", help="scheduled unattended rotation once the selected grant is close to expiry")
    a.add_argument("--alert-hours", type=int, default=96)
    a.add_argument("--window-hours", type=int, default=48, help="rotate when the selected grant has at most this left")
    a.add_argument("--fresh-hours", type=int, default=144, help="re-mint a prepared leaf with less than this left")
    w = sub.add_parser("window", help="run the offline rotation (operator)")
    w.add_argument("--credential-generation", required=True)
    w.add_argument("--preparation-generation", required=True)
    w.add_argument("--dry-run", action="store_true", help="preflight only")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        raise SystemExit("run as the Kolla deployment user, not root")
    cfg = Config.load(args.config)
    log_name = f"{args.command}-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}.log"
    subprocess.run(["sudo", "-n", "install", "-d", "-m", "0750", "-o", str(os.getuid()), cfg.log_dir], check=True)
    runner = Runner(cfg, Path(cfg.log_dir) / log_name)
    lock = open(Path(cfg.log_dir) / "rotation.lock", "w")  # noqa: SIM115 - held for the whole run
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        runner.note("another prepare/auto/window run holds the rotation lock")
        return 75
    try:
        return {"prepare": prepare, "auto": auto, "window": window}[args.command](runner, args)
    except (StepError, subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        runner.note(f"FAILED: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
