"""Offline contract tests for scripts/qualify_oci_root_openstack.py (no Hub, no cloud, no SSH)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "qualify_oci_root_openstack", ROOT / "scripts" / "qualify_oci_root_openstack.py"
)
assert SPEC is not None and SPEC.loader is not None
qualify = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = qualify
SPEC.loader.exec_module(qualify)

CONFIG = {
    "carrier_image_id": "carrier",
    "base_image_id": "base",
    "flavors": {"small": "flavor-small", "large": "flavor-large"},
    "network_id": "net",
    "security_group_ids": ["sg"],
    "key_name": "ocr-test1234",
}


class Refused(Exception):
    pass


class FakeHub:
    """Rows are served in order; the last one repeats. Mutations are recorded, never replayed by the fake."""

    def __init__(self, rows, create_failures=()):
        self.rows, self.calls, self.create_failures = list(rows), [], list(create_failures)

    def create_instance(self, spec):
        self.calls.append(("create", spec["request_id"]))
        if self.create_failures:
            raise self.create_failures.pop(0)
        return {"id": "inst-1"}

    def get_instance(self, ident):
        return self.rows.pop(0) if len(self.rows) > 1 else self.rows[0]

    def advance_instance(self, ident, **kwargs):
        self.calls.append(("advance", kwargs["operation"], kwargs["request_id"], kwargs["boot_volume_id"]))

    def delete_instance(self, ident):
        self.calls.append(("delete", ident))


def records(tmp_path):
    return qualify.Records(tmp_path, "ocr-test1234")


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def spec(tmp_path, mode="oci-root"):
    return qualify.instance_spec(CONFIG, records(tmp_path), "a1", mode, "job-1", boot_gib=10, writable_gib=4)


def test_spec_selects_carrier_only_for_oci_root_and_leaves_the_chroot_request_as_before(tmp_path):
    root, chroot = spec(tmp_path), spec(tmp_path, "oci-chroot")
    assert root["image_id"] == "carrier" and root["runtime_mode"] == "oci-root" and root["name"] == "ocr-test1234-a1"
    assert chroot["image_id"] == "base" and "runtime_mode" not in chroot
    assert root["flavor_id"] == "flavor-small"
    with pytest.raises(ValueError):
        qualify.instance_spec(CONFIG, records(tmp_path), "a1", "docker", "job-1", boot_gib=1, writable_gib=1)


def test_launch_advances_exactly_once_and_ledgers_every_id_before_ready(tmp_path):
    rec, request = records(tmp_path), spec(tmp_path)
    volume = {
        "status": "booting",
        "provider_phase": "volume_ready",
        "boot_volume_id": "vol-1",
        "server_create_attempted": False,
    }
    hub = FakeHub(
        [
            {"status": "booting", "provider_phase": "volume_pending"},
            volume,
            volume,  # the Hub has not moved yet: no second advance
            {
                "status": "booting",
                "provider_phase": "server_attempted",
                "boot_volume_id": "vol-1",
                "server_id": "srv-1",
            },
            {"status": "ready", "provider_phase": "server_attempted", "boot_volume_id": "vol-1", "server_id": "srv-1"},
        ]
    )
    record = qualify.launch(hub, rec, "a1", "oci-root", request, sleep=lambda _: None)
    assert record["state"] == "ready" and record["server_id"] == "srv-1" and record["boot_volume_id"] == "vol-1"
    assert hub.calls == [
        ("create", request["request_id"]),
        ("advance", "create-server", request["request_id"], "vol-1"),
    ]
    assert [(row["kind"], row["id"]) for row in rec.owned()] == [
        ("hub_instance", "inst-1"),
        ("volume", "vol-1"),
        ("server", "srv-1"),
    ]
    window = lines(tmp_path / "windows.jsonl")
    assert [(row["event"], row["id"], row["mode"]) for row in window] == [("start", "srv-1", "oci-root")]
    assert rec.load("a1")["marks"]["ready/server_attempted"] >= 0
    with pytest.raises(SystemExit):  # a label is one instance; a second launch would lose the first record
        qualify.launch(hub, rec, "a1", "oci-root", request, sleep=lambda _: None)


def test_launch_resends_only_the_refusal_that_precedes_the_handler(tmp_path):
    rec, request = records(tmp_path), spec(tmp_path)
    early = Refused('POST /instances failed (HTTP 503): {"detail":"Keystone token validation is unavailable"}')
    hub = FakeHub([{"status": "ready", "provider_phase": "x"}], create_failures=[early])
    assert qualify.launch(hub, rec, "a1", "oci-root", request, sleep=lambda _: None)["state"] == "ready"
    assert hub.calls == [("create", request["request_id"])] * 2  # the same request id both times

    other = records(tmp_path / "second")
    hub = FakeHub(
        [{"status": "ready"}], create_failures=[Refused("POST /instances failed (HTTP 422): carrier not pinned")]
    )
    record = qualify.launch(hub, other, "a1", "oci-root", request, sleep=lambda _: None)
    assert record["state"] == "refused" and "422" in record["error"] and len(hub.calls) == 1
    assert other.owned() == []  # nothing was created, nothing may be cleaned up


def test_send_does_not_repeat_an_unknown_failure():
    calls = []

    def timeout():
        calls.append(1)
        raise TimeoutError("read timed out")

    with pytest.raises(TimeoutError):
        qualify.send(timeout, sleep=lambda _: None)
    assert len(calls) == 1


def test_launch_stops_on_volume_ready_that_already_has_a_server(tmp_path):
    hub = FakeHub(
        [
            {
                "status": "booting",
                "provider_phase": "volume_ready",
                "boot_volume_id": "vol-1",
                "server_create_attempted": True,
            }
        ]
    )
    with pytest.raises(SystemExit, match="exact unattempted binding"):
        qualify.launch(hub, records(tmp_path), "a1", "oci-root", spec(tmp_path), sleep=lambda _: None)
    assert [call[0] for call in hub.calls] == ["create"]


def test_launch_timeout_is_recorded_not_reported_as_ready(tmp_path):
    ticks = iter(range(0, 10_000, 100))
    hub = FakeHub([{"status": "booting", "provider_phase": "server_attempted", "server_id": "srv-1"}])
    record = qualify.launch(
        hub,
        records(tmp_path),
        "a1",
        "oci-root",
        spec(tmp_path),
        timeout=250,
        clock=lambda: next(ticks),
        sleep=lambda _: None,
    )
    assert record["timeout"] is True and record["state"] == "booting"


def test_delete_sends_once_advances_the_volume_once_and_closes_the_window(tmp_path):
    rec, request = records(tmp_path), spec(tmp_path)
    rec.save(
        {
            "label": "a1",
            "mode": "oci-root",
            "spec": request,
            "instance_id": "inst-1",
            "server_id": "srv-1",
            "boot_volume_id": "vol-1",
        }
    )
    volume = {"status": "deleting", "provider_phase": "delete_volume_ready", "boot_volume_id": "vol-1"}
    hub = FakeHub(
        [
            {"status": "ready"},
            {"status": "deleting", "provider_phase": "server_deleting"},
            volume,
            volume,
            {"status": "deleted"},
        ]
    )
    qualify.delete(hub, rec, "a1", sleep=lambda _: None)
    assert hub.calls == [("delete", "inst-1"), ("advance", "delete-volume", request["request_id"], "vol-1")]
    assert [(row["event"], row["id"]) for row in lines(tmp_path / "windows.jsonl")] == [("end", "srv-1")]

    hub = FakeHub([{"status": "deleted"}])  # already deleted: no second delete
    qualify.delete(hub, rec, "a1", sleep=lambda _: None)
    assert hub.calls == []


def test_absence_needs_every_query_to_exit_zero_with_no_row():
    record = {"spec": {"name": "ocr-test1234-a1"}, "server_id": "srv-1", "boot_volume_id": "vol-1"}
    other_volumes = json.dumps([{"ID": "someone-else", "Name": "x", "Status": "in-use"}])
    empty = {"exit": 0, "stdout": "[]"}
    absent, result = qualify.absence_verdict(
        record, {"server": empty, "volume": {"exit": 0, "stdout": other_volumes}, "port": {"exit": 0, "stdout": ""}}
    )
    assert absent and result["volume"]["rows"] == []

    still = json.dumps([{"ID": "vol-1", "Name": "boot", "Status": "deleting"}])
    assert not qualify.absence_verdict(
        record, {"server": empty, "volume": {"exit": 0, "stdout": still}, "port": empty}
    )[0]
    failed = {"exit": 1, "stdout": ""}  # a query that failed proves nothing, even though it printed no row
    absent, result = qualify.absence_verdict(
        record, {"server": empty, "volume": {"exit": 0, "stdout": other_volumes}, "port": failed}
    )
    assert not absent and result["port"]["rows"] is None
    assert not qualify.absence_verdict(record, {"server": empty, "port": empty})[0]  # a missing query
    cut = {"exit": 0, "stdout": other_volumes[:20]}  # truncated output is not an empty list
    assert not qualify.absence_verdict(record, {"server": empty, "volume": cut, "port": empty})[0]
    unknown = dict(record, boot_volume_id=None)
    assert not qualify.absence_verdict(
        unknown, {"server": empty, "volume": {"exit": 0, "stdout": other_volumes}, "port": empty}
    )[0]


def test_absence_queries_match_the_exact_name_and_device():
    queries = qualify.absence_queries({"spec": {"name": "ocr-test1234-a.1"}, "server_id": "srv-1"})
    assert queries["server"][:4] == ["server", "list", "--name", r"^ocr\-test1234\-a\.1$"]
    assert queries["port"][:4] == ["port", "list", "--device-id", "srv-1"]


def test_host_keys_from_both_console_formats():
    first, second = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFirst", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISecond"
    console = f"[ 3.1] palimpsest-init: ssh-host-key fingerprint=SHA256:aa key={first}\nboot\n[ 2.9] palimpsest-init: ssh-host-key fingerprint=SHA256:aa key={first}\n"
    assert qualify.host_keys_from_console(console, "oci-root") == [first]
    assert qualify.distinct_carrier_host_keys(console) == [first]
    changed = console + f"palimpsest-init: ssh-host-key fingerprint=SHA256:bb key={second}\n"
    assert (
        qualify.host_keys_from_console(changed, "oci-root") == [second]
        and len(qualify.distinct_carrier_host_keys(changed)) == 2
    )
    cloud_init = f"-----BEGIN SSH HOST KEY KEYS-----\necdsa-sha2-nistp256 AAAAE2VjZHNh root@h\n{first} root@h\n-----END SSH HOST KEY KEYS-----\n"
    assert qualify.host_keys_from_console(cloud_init, "oci-chroot") == ["ecdsa-sha2-nistp256 AAAAE2VjZHNh", first]
    assert (
        qualify.host_keys_from_console("no keys here", "oci-root")
        == []
        == qualify.host_keys_from_console(console, "oci-chroot")
    )


def test_records_refuse_foreign_names_and_unmeasured_verdicts(tmp_path):
    rec = records(tmp_path)
    with pytest.raises(ValueError):
        rec.ledger("server", "id-1", "bs-someone-elses-vm")
    with pytest.raises(TypeError):
        rec.check("A1", "probably")
    with pytest.raises(ValueError):
        rec.window("pause", "server", "id", "ocr-test1234-a1")
    assert rec.check("A1", False, why="measured") is False
    assert json.loads((tmp_path / "checks/A1.json").read_text())["pass"] is False
    with pytest.raises(ValueError):
        qualify.Records(tmp_path, "Bad Run")


def test_ssh_always_pins_the_host_key_and_refuses_passwords(tmp_path):
    argv = qualify.ssh_argv("192.0.2.10", tmp_path / "known", tmp_path / "key", "true", jump="bastion")
    assert (
        "-oStrictHostKeyChecking=yes" in argv
        and "-oPasswordAuthentication=no" in argv
        and argv[-2:] == ["root@192.0.2.10", "true"]
    )
    assert "-oProxyCommand=ssh -oBatchMode=yes -W %h:%p bastion" in argv
    assert not any(
        "ProxyCommand" in item for item in qualify.ssh_argv("192.0.2.10", tmp_path / "known", tmp_path / "key", "true")
    )
    with pytest.raises(ValueError):
        qualify.ssh_argv("192.0.2.10", tmp_path / "known", tmp_path / "key", "true", jump="x; rm -rf /")
