#!/usr/bin/env python3
"""Drive one Hub instance on a real OpenStack for an `oci-root` qualification and keep honest records.

    python scripts/qualify_oci_root_openstack.py --config run.json launch --label a-root1 --mode oci-root --image-job <id>
    python scripts/qualify_oci_root_openstack.py --config run.json host-keys --label a-root1
    python scripts/qualify_oci_root_openstack.py --config run.json delete --label a-root1

`run.json` names the evidence directory and the site: `evidence`, `run_id` (prefix of every resource name),
`project_id`, `hub_url`, `hub_ca_file`, `cloud`, `network_id`, `security_group_ids`, `key_name`,
`carrier_image_id`, `base_image_id`, `flavors` (name -> id), optional `openstack_cli`. Nothing about a site is
built in, and no credential is read or written here: Keystone access comes from clouds.yaml through the Hub
client and the OpenStack CLI.

Rules this script keeps, because a qualification that cleans up the wrong thing is worse than none:

* every created ID goes to `ledger.jsonl` before anything else happens with it, every VM lifetime edge to
  `windows.jsonl` (UTC), so that overlap with other experiments can be flagged afterwards;
* a mutation is sent once. The only resend is for the Hub's 503 "Keystone token validation is unavailable",
  which is answered before the handler runs, and it repeats the same body and request id;
* reads are retried;
* "absent" is a verdict over list queries that exited 0 and returned no row. A query that failed proves nothing.

This is a driver and a record keeper, not a proof: what an instance did is decided by the checks that use it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
MODES = ("oci-root", "oci-chroot")
TERMINAL = ("ready", "error", "deleted")
PRE_HANDLER_REFUSAL = "Keystone token validation is unavailable"
KEY = r"(?:ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]+"
HOSTKEY_CLOUDINIT = re.compile(r"-----BEGIN SSH HOST KEY KEYS-----\s*(.*?)-----END SSH HOST KEY KEYS-----", re.S)
HOSTKEY_CARRIER = re.compile(rf"palimpsest-init: ssh-host-key fingerprint=(\S+) key=({KEY})")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Records:
    """Append-only files of one run under its evidence directory."""

    def __init__(self, evidence: Path, run_id: str):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{3,40}", run_id):
            raise ValueError("run id must be a short lowercase resource-name prefix")
        self.evidence, self.run_id = Path(evidence), run_id
        for name in ("checks", "instances", "logs"):
            (self.evidence / name).mkdir(parents=True, exist_ok=True)

    def _append(self, name: str, row: dict) -> None:
        with (self.evidence / name).open("a") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def ledger(self, kind: str, ident: str, name: str, **extra) -> None:
        if not name.startswith(self.run_id):
            raise ValueError(f"{name!r} is not a resource of run {self.run_id}")
        self._append("ledger.jsonl", {"t": now(), "kind": kind, "id": ident, "name": name, **extra})

    def owned(self, kind: str | None = None) -> list[dict]:
        path = self.evidence / "ledger.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
        return [row for row in rows if kind is None or row["kind"] == kind]

    def window(self, event: str, kind: str, ident: str | None, name: str, **extra) -> None:
        if event not in ("start", "end"):
            raise ValueError("a window edge is start or end")
        self._append("windows.jsonl", {"t": now(), "event": event, "kind": kind, "id": ident, "name": name, **extra})

    def event(self, event: str, **fields) -> None:
        self._append("events.jsonl", {"t": now(), "event": event, **fields})

    def check(self, name: str, passed: bool, **evidence) -> bool:
        """One JSON file per check. `pass` must be a measured boolean; anything else is a caller error."""
        if type(passed) is not bool:
            raise TypeError("a check verdict is a measured boolean")
        path = self.evidence / "checks" / f"{name}.json"
        path.write_text(json.dumps({"check": name, "pass": passed, "t": now(), **evidence}, indent=1) + "\n")
        return passed

    def instance_path(self, label: str) -> Path:
        return self.evidence / "instances" / f"{label}.json"

    def load(self, label: str) -> dict:
        return json.loads(self.instance_path(label).read_text())

    def save(self, record: dict) -> None:
        self.instance_path(record["label"]).write_text(json.dumps(record, indent=1))


def patient(call, *, tries: int = 8, pause: float = 15, sleep=time.sleep):
    """Reads and authentication only."""
    for attempt in range(tries):
        try:
            return call()
        except Exception:  # noqa: BLE001 - a read may fail for any transport reason
            if attempt == tries - 1:
                raise
            sleep(pause)


def send(call, *, tries: int = 10, pause: float = 10, sleep=time.sleep, on_retry=lambda error: None):
    """Send a mutation once; repeat only a refusal that is known to precede the Hub's handler."""
    for attempt in range(tries):
        try:
            return call()
        except Exception as error:  # noqa: BLE001 - the text decides, every other failure is raised
            if PRE_HANDLER_REFUSAL not in str(error) or attempt == tries - 1:
                raise
            on_retry(error)
            sleep(pause)


def host_keys_from_console(text: str, mode: str) -> list[str]:
    """Public host keys a guest printed on its Nova console: the carrier's last line, or cloud-init's block."""
    if mode == "oci-root":
        return [match[1] for match in HOSTKEY_CARRIER.findall(text)][-1:]
    block = HOSTKEY_CLOUDINIT.search(text)
    return re.findall(KEY, block[1]) if block else []


def distinct_carrier_host_keys(text: str) -> list[str]:
    """Every different key the carrier announced over all boots on this console; one entry means unchanged."""
    return sorted({match[1] for match in HOSTKEY_CARRIER.findall(text)})


def ssh_argv(address: str, known_hosts: Path, key: Path, command: str, *, user: str = "root", jump: str | None = None):
    argv = ["ssh", "-i", str(key), "-oIdentitiesOnly=yes", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes"]
    argv += [f"-oUserKnownHostsFile={known_hosts}", "-oConnectTimeout=15", "-oPasswordAuthentication=no"]
    if jump:
        if not re.fullmatch(r"[A-Za-z0-9._@-]+", jump):
            raise ValueError("jump host must be a plain ssh host or alias")
        argv.append(f"-oProxyCommand=ssh -oBatchMode=yes -W %h:%p {jump}")
    return [*argv, f"{user}@{address}", command]


def instance_spec(config: dict, records: Records, label: str, mode: str, image_job_id: str, **options) -> dict:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    spec = {
        "request_id": str(uuid.uuid4()),
        "name": f"{records.run_id}-{label}",
        "lifecycle": "service",
        "image_id": config["carrier_image_id"] if mode == "oci-root" else config["base_image_id"],
        "flavor_id": config["flavors"][options.get("flavor", next(iter(config["flavors"])))],
        "network_id": config["network_id"],
        "security_group_ids": list(config["security_group_ids"]),
        "key_name": config["key_name"],
        "boot_gib": options["boot_gib"],
        "writable_gib": options["writable_gib"],
        "command": list(options.get("command", ())),
        "readiness_argv": list(options.get("readiness", ())),
        "image_job_id": image_job_id,
    }
    if mode == "oci-root":  # oci-chroot stays the request an older client sends
        spec["runtime_mode"] = "oci-root"
    return spec


def launch(
    hub,
    records: Records,
    label: str,
    mode: str,
    spec: dict,
    *,
    timeout: float = 1500,
    poll: float = 3,
    clock=time.monotonic,
    sleep=time.sleep,
) -> dict:
    """Create one instance and follow it to ready, error or the timeout. The record is saved at every step."""
    path = records.instance_path(label)
    if path.exists():
        raise SystemExit(f"{label}: already launched; choose a new label")
    record = {"label": label, "mode": mode, "spec": spec, "state": "attempted", "t_request": now()}
    records.save(record)
    started = clock()
    try:
        row = send(lambda: hub.create_instance(spec), sleep=sleep)
    except Exception as error:  # noqa: BLE001 - a refusal is a result of the qualification
        record.update(state="refused", error=str(error)[:600])
        records.save(record)
        records.event("launch-refused", label=label, error=record["error"])
        return record
    record.update(instance_id=row["id"], state="admitted")
    records.save(record)
    records.ledger("hub_instance", row["id"], spec["name"], mode=mode)
    advanced, marks = False, {}
    while True:
        row = patient(lambda: hub.get_instance(record["instance_id"]), sleep=sleep)
        phase = f"{row['status']}/{row.get('provider_phase')}"
        marks.setdefault(phase, round(clock() - started, 1))
        if row.get("boot_volume_id") and "boot_volume_id" not in record:
            record["boot_volume_id"] = row["boot_volume_id"]
            records.ledger("volume", row["boot_volume_id"], spec["name"] + " boot volume", via="hub")
            records.save(record)
        if row.get("server_id") and "server_id" not in record:
            record.update(server_id=row["server_id"], t_server=now(), server_at=round(clock() - started, 1))
            records.ledger("server", row["server_id"], spec["name"], via="hub")
            records.window("start", "server", row["server_id"], spec["name"], mode=mode)
            records.save(record)
        if row["status"] in TERMINAL:
            break
        if row.get("provider_phase") == "volume_ready" and not advanced:
            exact = row["status"] == "booting" and row.get("server_create_attempted") is False
            if not exact or row.get("server_id") or not row.get("boot_volume_id"):
                raise SystemExit(f"{label}: volume_ready without an exact unattempted binding")
            advanced = True
            record["volume_ready_at"] = round(clock() - started, 1)
            send(
                lambda volume=row["boot_volume_id"]: hub.advance_instance(
                    record["instance_id"],
                    operation="create-server",
                    request_id=spec["request_id"],
                    boot_volume_id=volume,
                ),
                sleep=sleep,
            )
        if clock() - started > timeout:
            record["timeout"] = True
            break
        sleep(poll)
    record.update(
        state=row["status"],
        ready_seconds=round(clock() - started, 1),
        t_ready=now(),
        marks=marks,
        error_code=row.get("error_code"),
    )
    records.save(record)
    records.event("launch-done", label=label, status=row["status"], seconds=record["ready_seconds"])
    return record


def delete(
    hub, records: Records, label: str, *, timeout: float = 900, poll: float = 4, clock=time.monotonic, sleep=time.sleep
) -> dict:
    """Delete through the Hub and follow the row to `deleted`. Absence is proven separately."""
    record = records.load(label)
    instance = record["instance_id"]
    row = patient(lambda: hub.get_instance(instance), sleep=sleep)
    started = clock()
    if row["status"] not in ("deleting", "deleted"):
        send(lambda: hub.delete_instance(instance), sleep=sleep)
    disposed = False
    while True:
        row = patient(lambda: hub.get_instance(instance), sleep=sleep)
        if row["status"] == "deleted":
            break
        if row.get("provider_phase") == "delete_volume_ready" and not disposed:
            disposed = True
            send(
                lambda volume=row["boot_volume_id"]: hub.advance_instance(
                    instance, operation="delete-volume", request_id=record["spec"]["request_id"], boot_volume_id=volume
                ),
                sleep=sleep,
            )
        if clock() - started > timeout:
            raise SystemExit(f"{label}: delete timeout in {row['status']}/{row.get('provider_phase')}")
        sleep(poll)
    record.update(delete_seconds=round(clock() - started, 1), t_deleted=now())
    records.save(record)
    if record.get("server_id"):
        records.window("end", "server", record["server_id"], record["spec"]["name"])
    return record


def absence_queries(record: dict) -> dict[str, list[str]]:
    """Independent list queries; each must exit 0 for its answer to count."""
    name = "^" + re.escape(record["spec"]["name"]) + "$"
    return {
        "server": ["server", "list", "--name", name, "-f", "json", "-c", "ID", "-c", "Name", "-c", "Status"],
        "volume": ["volume", "list", "-f", "json", "-c", "ID", "-c", "Name", "-c", "Status"],
        "port": ["port", "list", "--device-id", record.get("server_id") or "none", "-f", "json", "-c", "ID"],
    }


def absence_verdict(record: dict, answers: dict[str, dict]) -> tuple[bool, dict]:
    """answers: kind -> {"exit": int, "stdout": str}. True only if every query exited 0 and left no row."""
    result = {}
    for kind in ("server", "volume", "port"):
        answer = answers.get(kind) or {"exit": None, "stdout": ""}
        rows = None
        if answer["exit"] == 0:
            try:
                rows = json.loads(answer["stdout"]) if answer["stdout"].strip() else []
            except ValueError:
                rows = None
        if kind == "volume" and rows is not None:
            if not record.get("boot_volume_id"):
                rows = None  # without the id the full list cannot say anything about this instance
            else:
                rows = [row for row in rows if row.get("ID") == record["boot_volume_id"]]
        result[kind] = {"exit": answer["exit"], "rows": rows}
    return all(result[kind]["rows"] == [] for kind in result), result


def run_cli(binary: str, cloud: str, arguments: list[str], *, tries: int = 6, pause: float = 10) -> dict:
    """A read with the OpenStack CLI, repeated only when the endpoint timed out."""
    done = None
    for _ in range(tries):
        done = subprocess.run(
            [binary, *arguments],
            capture_output=True,
            text=True,
            timeout=180,
            env={**os.environ, "OS_CLOUD": cloud},
            check=False,
        )
        if done.returncode == 0 or "timed out" not in done.stderr + done.stdout:
            break
        time.sleep(pause)
    return {
        "argv": ["openstack", *arguments],
        "exit": done.returncode,
        "stdout": done.stdout,
        "stderr": done.stderr[-500:],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("launch")
    start.add_argument("--label", required=True)
    start.add_argument("--mode", required=True, choices=MODES)
    start.add_argument("--image-job", required=True)
    start.add_argument("--flavor")
    start.add_argument("--boot-gib", type=int, default=10)
    start.add_argument("--writable-gib", type=int, default=4)
    start.add_argument("--readiness", nargs="*", default=[])
    for name in ("delete", "absence", "host-keys"):
        commands.add_parser(name).add_argument("--label", required=True)
    arguments = parser.parse_args(argv)
    config = json.loads(arguments.config.read_text())
    records = Records(Path(config["evidence"]), config["run_id"])
    cli = config.get("openstack_cli", "openstack")
    if arguments.command == "absence":
        record = records.load(arguments.label)
        answers = {kind: run_cli(cli, config["cloud"], query) for kind, query in absence_queries(record).items()}
        absent, result = absence_verdict(record, answers)
        records.check(f"absent-{arguments.label}", absent, queries=result)
        return 0 if absent else 1
    if arguments.command == "host-keys":
        import openstack

        record = records.load(arguments.label)
        conn = patient(lambda: openstack.connect(cloud=config["cloud"]))
        text = patient(lambda: conn.compute.get_server_console_output(record["server_id"])["output"]) or ""
        print(
            json.dumps(
                {"keys": host_keys_from_console(text, record["mode"]), "distinct": distinct_carrier_host_keys(text)}
            )
        )
        return 0
    sys.path.insert(0, str(REPOSITORY / "src"))
    os.environ.setdefault("SSL_CERT_FILE", config["hub_ca_file"])
    from palimpsest_local.cli import hub_client

    hub = patient(lambda: hub_client(config["hub_url"], config["cloud"]))
    if arguments.command == "launch":
        options = {
            "boot_gib": arguments.boot_gib,
            "writable_gib": arguments.writable_gib,
            "readiness": arguments.readiness,
        }
        if arguments.flavor:
            options["flavor"] = arguments.flavor
        spec = instance_spec(config, records, arguments.label, arguments.mode, arguments.image_job, **options)
        record = launch(hub, records, arguments.label, arguments.mode, spec)
        print(
            json.dumps(
                {key: record.get(key) for key in ("state", "ready_seconds", "instance_id", "server_id", "error")}
            )
        )
        return 0 if record["state"] == "ready" else 1
    record = delete(hub, records, arguments.label)
    print(json.dumps({"deleted": True, "seconds": record["delete_seconds"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
