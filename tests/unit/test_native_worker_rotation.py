from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shlex
import stat
import subprocess
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock

import pytest

from palimpsest_local import cloud_cli, native_material
from palimpsest_local import nova_native_cloud as native
from palimpsest_local.cloud_env import WORKER_SCRATCH, CloudEnvError


@pytest.fixture
def rotation_inputs(tmp_path, monkeypatch):
    marker = "a" * 32
    package = "c" * 64
    public = "ssh-ed25519 fixture-public"
    address, fixed = "192.0.2.3", "192.0.2.4"
    facts = {
        "worker_address": address,
        "worker_fixed_address": fixed,
        "worker_port_id": "port",
        "worker_host_keys": [f"{address} ssh-ed25519 {'A' * 24}"],
        "worker_floating_ip_id": "floating",
        "cloud_environment": "fixture",
        "worker_keypair": {"id": "worker-key", "public_key": public},
        "network_id": "network",
        "remote": f"{WORKER_SCRATCH}/native-{marker}/generation-{package}",
        "service_unit": f"palimpsest-native-{marker}-{package[:16]}.service",
        "package_sha256": package,
        "worker_tls_fingerprints": {"ca.pem": "1" * 64, "server.pem": "2" * 64},
    }
    previous = {
        "schema": native.PREPARATION_EVIDENCE_SCHEMA,
        "marker": marker,
        "worker_id": "worker",
        "project_id": "project",
        "user_id": "member",
        "environment_id": "environment",
        "generation": "p1",
        "credential_generation": "c1",
        "preparation_digest": "sha256:" + "0" * 64,
        "preparation": facts,
        "drained": True,
        "state": "ready",
    }
    fingerprints = {"ca.pem": "3" * 64, "server.pem": "4" * 64}
    material = {"ca.pem": b"new CA", "server.pem": b"new leaf", "server.key": b"fixture leaf key"}
    validity = {
        "ca_not_before_unix": 100,
        "ca_not_after_unix": 800000,
        "leaf_not_before_unix": 200,
        "leaf_not_after_unix": 500000,
    }
    reviewed, worker_key, output = (tmp_path / name for name in ("previous.json", "worker.key", "rotation.json"))
    reviewed.write_bytes(native._canonical(previous))
    worker_key.write_bytes(b"fixture worker key")
    original_output = native_material.write_private_at

    @contextmanager
    def private_directory(path):
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield directory
        finally:
            os.close(directory)

    monkeypatch.setattr(native_material, "private_directory", private_directory)
    monkeypatch.setattr(native_material, "private_bytes", lambda path, **_: path.read_bytes())
    monkeypatch.setattr(native_material, "worker_public_key", lambda _: public.encode() + b"\n")
    monkeypatch.setattr(native_material, "_preparer_tls", lambda _, **__: (material, fingerprints, validity))
    server = Obj(
        id="worker",
        project_id="project",
        status="ACTIVE",
        key_name="worker-key",
        metadata={
            "palimpsest_env_id": marker,
            "palimpsest_cloud_env": "fixture",
            "palimpsest_role": "worker",
        },
    )
    port = Obj(
        id="port", device_id="worker", project_id="project", network_id="network", fixed_ips=[{"ip_address": fixed}]
    )
    floating = Obj(
        id="floating", project_id="project", port_id="port", fixed_ip_address=fixed, floating_ip_address=address
    )
    compute = Obj(
        get_server=lambda worker_id: server, get_keypair=lambda key: Obj(name="worker-key", public_key=public)
    )
    network = Obj(get_port=lambda port_id: port, get_ip=lambda floating_id: floating)
    provider = Obj(current_project_id="project", current_user_id="member", compute=compute, network=network)
    monkeypatch.setattr(cloud_cli, "_connect", lambda cloud: nullcontext(provider))
    calls = []

    def ssh(argv, *, input, **kwargs):
        calls.append((argv, json.loads(input)))
        assert argv[:3] == ["ssh", "-F", "/dev/null"]
        assert "StrictHostKeyChecking=yes" in argv and "GlobalKnownHostsFile=/dev/null" in argv
        assert "IdentityAgent=none" in argv and f"ubuntu@{address}" in argv
        ssh_key = Path(argv[argv.index("-i") + 1])
        known_hosts = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("UserKnownHostsFile=")))
        assert ssh_key.read_bytes() == worker_key.read_bytes()
        assert stat.S_IMODE(ssh_key.stat().st_mode) == 0o600
        assert known_hosts.read_text().splitlines() == facts["worker_host_keys"]
        command = shlex.split(argv[-1])
        assert command[:7] == ["sudo", "-n", "/usr/bin/python3", "-I", "-S", "-B", "-c"]
        assert command[-2:] == [facts["remote"], facts["service_unit"]]
        assert not output.exists()
        assert kwargs == {"capture_output": True, "timeout": 180, "check": True}

    monkeypatch.setattr(native.subprocess, "run", ssh)
    monkeypatch.setattr(native_material, "write_private_at", original_output)
    args = dict(
        preparation_path=reviewed,
        expected_digest="sha256:" + hashlib.sha256(reviewed.read_bytes()).hexdigest(),
        worker_ssh_key=worker_key,
        worker_tls_dir=tmp_path,
        cloud="fixture",
        generation="p2",
        credential_generation="c2",
        output=output,
    )
    return Obj(
        args=args,
        calls=calls,
        fingerprints=fingerprints,
        validity=validity,
        material=material,
        previous=previous,
        port=port,
        output=output,
    )


def test_rotation_installs_only_reviewed_tuple_over_pinned_ssh(rotation_inputs):
    fixture = rotation_inputs
    receipt = native.rotate_worker_tls(**fixture.args)
    assert json.loads(fixture.output.read_bytes()) == receipt
    assert stat.S_IMODE(fixture.output.stat().st_mode) == 0o600
    assert receipt["worker_port_id"] == "port" and receipt["worker_fixed_address"] == "192.0.2.4"
    assert receipt["generation"] == "p2" and receipt["credential_generation"] == "c2"
    assert receipt["worker_tls_fingerprints"] == fixture.fingerprints
    assert receipt["tls_validity"] == fixture.validity
    assert len(fixture.calls) == 1
    assert fixture.calls[0][1] == {
        "material": {name: value.decode() for name, value in fixture.material.items()},
        "previous": fixture.previous["preparation"]["worker_tls_fingerprints"],
        "fingerprints": fixture.fingerprints,
        "validity": fixture.validity,
    }
    with pytest.raises(CloudEnvError, match="destination already exists"):
        native.rotate_worker_tls(**fixture.args)
    assert len(fixture.calls) == 1


@pytest.mark.parametrize(
    "refusal", ["sql-digest", "worker-ssh-key", "host-pin", "provider", "undrained", "ssh-failure"]
)
def test_rotation_never_publishes_unverified_installation(rotation_inputs, monkeypatch, refusal):
    fixture = rotation_inputs
    if refusal == "sql-digest":
        fixture.args["expected_digest"] = "wrong"
    elif refusal == "worker-ssh-key":
        monkeypatch.setattr(native_material, "worker_public_key", lambda _: b"ssh-ed25519 changed")
    elif refusal == "provider":
        fixture.port.device_id = "different-worker"
    elif refusal in {"host-pin", "undrained"}:
        if refusal == "host-pin":
            fixture.previous["preparation"]["worker_host_keys"] = ["* ssh-ed25519 " + "A" * 24]
        else:
            fixture.previous["drained"] = False
        raw = native._canonical(fixture.previous)
        fixture.args["preparation_path"].write_bytes(raw)
        fixture.args["expected_digest"] = "sha256:" + hashlib.sha256(raw).hexdigest()
    else:
        original = native.subprocess.run

        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise subprocess.CalledProcessError(255, "ssh")

        monkeypatch.setattr(native.subprocess, "run", fail)
    with pytest.raises(CloudEnvError):
        native.rotate_worker_tls(**fixture.args)
    assert len(fixture.calls) == (1 if refusal == "ssh-failure" else 0)
    assert not fixture.output.exists()


@pytest.mark.parametrize("wrong_leaf", [False, True])
def test_worker_checks_service_stop_install_then_served_tls(tmp_path, monkeypatch, wrong_leaf):
    import socket
    import ssl
    import sys
    import time

    remote, unit = str(tmp_path), "fixture.service"
    material = {"ca.pem": "new CA", "server.pem": "new leaf", "server.key": "new key"}
    old = {"ca.pem": "old CA", "server.pem": "old leaf", "server.key": "old key"}

    def sha(value):
        return hashlib.sha256(value.encode()).hexdigest()

    config = {
        "schema": "palimpsest.nova-bootstrap-service.v1",
        "bind": "127.0.0.1",
        "port": 9443,
        "cert_file": remote + "/server.pem",
        "key_file": remote + "/server.key",
        "client_ca_file": remote + "/ca.pem",
        "enrollments_dir": remote + "/enrollments",
        "results_dir": remote + "/results",
    }
    for name, value in old.items() | {"service.json": json.dumps(config)}.items():
        path = tmp_path / name
        path.write_text(value)
        path.chmod(0o600)
    tmp_path.chmod(0o700)
    fstat = os.fstat
    monkeypatch.setattr(
        os, "fstat", lambda fd: Obj(st_mode=fstat(fd).st_mode, st_uid=0, st_gid=0, st_nlink=fstat(fd).st_nlink)
    )
    now = int(time.time())
    start, end = now - 1, now + 300000
    inputs = {
        "material": material,
        "previous": {name: sha(old[name]) for name in ("ca.pem", "server.pem")},
        "fingerprints": {name: sha(material[name]) for name in ("ca.pem", "server.pem")},
        "validity": {
            "ca_not_before_unix": start,
            "leaf_not_before_unix": start,
            "ca_not_after_unix": end,
            "leaf_not_after_unix": end,
        },
    }
    monkeypatch.setattr(sys, "stdin", Obj(buffer=io.BytesIO(native._canonical(inputs))))
    monkeypatch.setattr(ssl, "PEM_cert_to_DER_cert", str.encode)
    monkeypatch.setattr(ssl, "cert_time_to_seconds", int)
    monkeypatch.setattr(ssl._ssl, "_test_decode_cert", lambda path: {"notBefore": start, "notAfter": end})
    commands = []

    def systemctl(argv, **kwargs):
        assert argv[0] == "systemctl" and argv[-1] == unit and kwargs["check"]
        command = argv[1]
        if command == "show":
            field = argv[3].split("=", 1)[1]
            return Obj(
                stdout={
                    "FragmentPath": f"/etc/systemd/system/{unit}",
                    "DropInPaths": "",
                    "ActiveState": "inactive",
                    "MainPID": "0",
                    "ExecStart": "{ argv[]=/usr/bin/python3 -I -m "
                    f"palimpsest_local.nova_bootstrap_service serve --config {remote}/service.json ; }}",
                }[field].encode()
            )
        if not commands:
            assert command == "stop" and (tmp_path / "server.key").read_text() == old["server.key"]
        else:
            assert all((tmp_path / name).read_text() == value for name, value in material.items())
        commands.append(command)
        return Obj(stdout=b"")

    monkeypatch.setattr(subprocess, "run", systemctl)
    connected, tls = MagicMock(), MagicMock()
    tls.__enter__.return_value = tls
    tls.getpeercert.return_value = ("wrong" if wrong_leaf else material["server.pem"]).encode()
    alert = ssl.SSLError("missing client certificate")
    alert.reason = "TLSV13_ALERT_CERTIFICATE_REQUIRED"
    tls.recv.side_effect = alert
    context = MagicMock()
    context.wrap_socket.return_value = tls
    monkeypatch.setattr(socket, "create_connection", lambda address, **_: connected)
    monkeypatch.setattr(
        ssl, "create_default_context", lambda *, cadata: context if cadata == material["ca.pem"] else None
    )
    if wrong_leaf:
        with pytest.raises(RuntimeError, match="served bootstrap leaf differs"):
            native._rotate_worker_tls_files(remote, unit)
        assert commands == ["stop", "start", "stop"]
    else:
        native._rotate_worker_tls_files(remote, unit)
        assert commands == ["stop", "start", "is-active"]
        assert context.minimum_version == ssl.TLSVersion.TLSv1_3
        context.wrap_socket.assert_called_once_with(connected, server_hostname="palimpsest-bootstrap")


def test_rotation_cli_and_material_reuse_dispatch(monkeypatch, tmp_path):
    parser = argparse.ArgumentParser()
    native_material.add_parser(parser.add_subparsers(required=True))
    output, key, tls_dir = (tmp_path / value for value in ("receipt", "worker-key", "tls"))
    generated = []
    monkeypatch.setattr(native_material, "generate", lambda *args, **kwargs: generated.append((args, kwargs)))
    material = parser.parse_args(
        [
            "native",
            "material",
            "--profile",
            "a",
            "--generation",
            "c2",
            "--journal-key-id",
            "id",
            "--output",
            str(output),
            "--reuse-worker-ssh-key",
            str(key),
        ]
    )
    assert native_material.dispatch(material) == 0
    assert generated == [(("a", "c2", "id", output), {"preparer": None, "reuse_worker_ssh_key": key})]
    called = []
    monkeypatch.setattr(native, "rotate_worker_tls", lambda **kwargs: called.append(kwargs))
    barrier_calls = []
    monkeypatch.setattr(native_material, "require_offline_barrier", lambda *args: barrier_calls.append(args))
    worker = parser.parse_args(
        [
            "native",
            "rotate-worker-tls",
            "--barrier-file",
            "barrier",
            "--barrier-sha256",
            "b" * 64,
            "--probe-file",
            "probe",
            "--preparation-file",
            "p",
            "--preparation-sha256",
            "pin",
            "--worker-ssh-key",
            str(key),
            "--worker-tls-dir",
            str(tls_dir),
            "--worker-cloud",
            "c",
            "--generation",
            "p2",
            "--credential-generation",
            "c2",
            "--output",
            str(output),
        ]
    )
    assert native_material.dispatch(worker) == 0
    assert barrier_calls == [(Path("barrier"), Path("probe"), "b" * 64)]
    assert called == [
        {
            "preparation_path": Path("p"),
            "expected_digest": "pin",
            "worker_ssh_key": key,
            "worker_tls_dir": tls_dir,
            "cloud": "c",
            "generation": "p2",
            "credential_generation": "c2",
            "output": output,
        }
    ]


@pytest.fixture
def private_proof_dir():
    import tempfile

    with tempfile.TemporaryDirectory(prefix=".native-barrier-", dir=Path(__file__).resolve().parents[2]) as path:
        directory = Path(path)
        directory.chmod(0o700)
        yield directory


def _proofs(directory, *, barrier=None, probe=None):
    import time

    now = int(time.time())
    controllers = ["ctl-a", "ctl-b", "ctl-c"]
    barrier_value = {
        "controllers": controllers,
        "expires_at": now + 600,
        "legacy_writers_excluded": True,
        "maintenance_barrier": True,
    } | (barrier or {})
    raw = json.dumps(barrier_value).encode()
    digest = hashlib.sha256(raw).hexdigest()
    probe_value = {
        "schema": "palimpsest.native-drain-probe.v1",
        "barrier_sha256": digest,
        "controllers": controllers,
        "observed_unix": now,
        "api_stopped": True,
        "native_disabled": True,
    } | (probe or {})
    barrier_path, probe_path = directory / "barrier.json", directory / "probe.json"
    for path, data in ((barrier_path, raw), (probe_path, json.dumps(probe_value).encode())):
        path.write_bytes(data)
        path.chmod(0o600)
    return barrier_path, probe_path, digest


def test_worker_rotation_requires_current_hub_barrier_proof(private_proof_dir):
    barrier, probe, digest = _proofs(private_proof_dir)
    assert native_material.require_offline_barrier(barrier, probe, digest) == ("ctl-a", "ctl-b", "ctl-c")
    for kwargs in (
        {"probe": {"schema": "other"}},
        {"probe": {"api_stopped": False}},
        {"probe": {"native_disabled": False}},
        {"probe": {"observed_unix": 1}},
        {"barrier": {"expires_at": 1}},
        {"barrier": {"controllers": ["ctl-b", "ctl-a", "ctl-c"]}},
        {"barrier": {"controllers": ["ctl-a", "ctl-b"]}},
        {"probe": {"controllers": ["ctl-a", "ctl-b", "ctl-d"]}},
        {"barrier": {"maintenance_barrier": False}},
        {"probe": {"barrier_sha256": "0" * 64}},
    ):
        bad_barrier, bad_probe, bad_digest = _proofs(private_proof_dir, **kwargs)
        with pytest.raises(CloudEnvError, match="three stopped API controllers"):
            native_material.require_offline_barrier(bad_barrier, bad_probe, bad_digest)
    with pytest.raises(CloudEnvError, match="three stopped API controllers"):
        native_material.require_offline_barrier(barrier, probe, "0" * 64)


@pytest.fixture
def package_inputs(rotation_inputs, monkeypatch):
    fixture = rotation_inputs
    marker = fixture.previous["marker"]
    old_package, new_package = "c" * 64, "e" * 64
    runtime = hashlib.sha256(Path(native.__file__).with_name("nova_ceph_boot.py").read_bytes()).hexdigest()
    fixture.previous["preparation"] |= {
        "remote": f"{WORKER_SCRATCH}/native-{marker}",
        "service_unit": f"palimpsest-native-{marker}.service",
        "source_package_sha256": old_package,
        "runtime_sha256": runtime,
    }
    raw = native._canonical(fixture.previous)
    fixture.args["preparation_path"].write_bytes(raw)
    args = {
        key: fixture.args[key] for key in ("preparation_path", "worker_ssh_key", "cloud", "generation", "output")
    } | {"expected_digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "package_sha256": new_package}
    monkeypatch.setattr(native, "package_archive", lambda: (b"reviewed archive", new_package))
    calls = []
    response = {"status": "activated", "installed_sha256": new_package, "import_origin": "/site/__init__.py"}

    def ssh(argv, *, input, **kwargs):
        calls.append((shlex.split(argv[-1]), input))
        assert "StrictHostKeyChecking=yes" in argv and "GlobalKnownHostsFile=/dev/null" in argv
        assert not fixture.output.exists()
        assert kwargs == {"capture_output": True, "timeout": 180, "check": True}
        return Obj(stdout=json.dumps(response).encode())

    monkeypatch.setattr(native.subprocess, "run", ssh)
    return Obj(
        args=args,
        calls=calls,
        response=response,
        previous=fixture.previous,
        output=fixture.output,
        old=old_package,
        new=new_package,
    )


def test_package_rotation_installs_reviewed_package_and_keeps_tls(package_inputs):
    fixture = package_inputs
    evidence = native.rotate_worker_package(**fixture.args)
    assert json.loads(fixture.output.read_bytes()) == evidence
    pins = fixture.previous["preparation"]
    assert evidence == {
        "schema": native.PACKAGE_ROTATION_SCHEMA,
        "environment_id": "environment",
        "worker_id": "worker",
        "worker_fixed_address": "192.0.2.4",
        "worker_port_id": "port",
        "previous_generation": "p1",
        "previous_preparation_digest": "sha256:" + "0" * 64,
        "generation": "p2",
        "credential_generation": "c1",
        "previous_package_sha256": fixture.old,
        "package_sha256": fixture.new,
        "worker_tls_fingerprints": pins["worker_tls_fingerprints"],
        "installed_unix": evidence["installed_unix"],
    }
    [(command, payload)] = fixture.calls
    assert command[:7] == ["sudo", "-n", "/usr/bin/python3", "-I", "-S", "-B", "-c"]
    assert command[-5:] == [
        pins["remote"],
        pins["service_unit"],
        fixture.old,
        fixture.new,
        native._canonical(pins["worker_tls_fingerprints"]).decode(),
    ]
    assert payload == b"reviewed archive"


@pytest.mark.parametrize(
    "refusal", ["local-package", "unchanged", "runtime", "generation-layout", "package-pins", "unconfirmed"]
)
def test_package_rotation_refuses_unreviewed_or_unconfirmed_installs(package_inputs, monkeypatch, refusal):
    fixture = package_inputs
    pins = fixture.previous["preparation"]
    if refusal == "local-package":
        monkeypatch.setattr(native, "package_archive", lambda: (b"other", "f" * 64))
    elif refusal == "unchanged":
        fixture.args["package_sha256"] = fixture.old
        monkeypatch.setattr(native, "package_archive", lambda: (b"old", fixture.old))
    elif refusal == "unconfirmed":
        fixture.response["installed_sha256"] = "f" * 64
    else:
        if refusal == "runtime":
            pins["runtime_sha256"] = "0" * 64
        elif refusal == "package-pins":
            pins["source_package_sha256"] = "f" * 64
        else:
            pins["remote"] += f"/generation-{fixture.old}"
            pins["service_unit"] = f"palimpsest-native-{fixture.previous['marker']}-{fixture.old[:16]}.service"
        raw = native._canonical(fixture.previous)
        fixture.args["preparation_path"].write_bytes(raw)
        fixture.args["expected_digest"] = "sha256:" + hashlib.sha256(raw).hexdigest()
    with pytest.raises(CloudEnvError):
        native.rotate_worker_package(**fixture.args)
    assert len(fixture.calls) == (1 if refusal == "unconfirmed" else 0)
    assert not fixture.output.exists()


@pytest.mark.parametrize("failure", [None, "predecessor", "after-intent", "served-leaf"])
def test_worker_package_swap_restarts_only_after_verified_activation(tmp_path, monkeypatch, failure):
    import site
    import ssl
    import sys

    remote, unit = str(tmp_path / "remote"), "fixture.service"
    (tmp_path / "remote").mkdir()
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    config = {
        "schema": "palimpsest.nova-bootstrap-service.v1",
        "bind": "127.0.0.1",
        "port": 9443,
        "cert_file": remote + "/server.pem",
        "key_file": remote + "/server.key",
        "client_ca_file": remote + "/ca.pem",
        "enrollments_dir": remote + "/enrollments",
        "results_dir": remote + "/results",
    }
    for name, value in {"ca.pem": "CA", "server.pem": "leaf", "service.json": json.dumps(config)}.items():
        path = tmp_path / "remote" / name
        path.write_text(value)
        path.chmod(0o600)
    (tmp_path / "remote").chmod(0o700)
    fstat = os.fstat
    monkeypatch.setattr(
        os, "fstat", lambda fd: Obj(st_mode=fstat(fd).st_mode, st_uid=0, st_gid=0, st_nlink=fstat(fd).st_nlink)
    )
    monkeypatch.setattr(ssl, "PEM_cert_to_DER_cert", str.encode)
    monkeypatch.setattr(site, "getsitepackages", lambda: [str(site_dir)])
    monkeypatch.setattr(sys, "stdin", Obj(buffer=io.BytesIO(b"archive")))
    pins = {"ca.pem": hashlib.sha256(b"CA").hexdigest(), "server.pem": hashlib.sha256(b"leaf").hexdigest()}
    journal = tmp_path / "remote" / ("source-install-" + "e" * 64 + ".json")
    package_path = str(site_dir / "palimpsest_local")
    swaps = []

    def swap(package, root, data, old, new):
        assert (package, root, data, old, new) == (package_path, remote, b"archive", "c" * 64, "e" * 64)
        if failure == "predecessor":
            raise RuntimeError("installed predecessor source differs from its recorded canonical hash; HOLD")
        journal.write_text("{}")
        if failure == "after-intent":
            raise RuntimeError("new stage or installed predecessor drifted; HOLD")
        (site_dir / (".palimpsest_local.after-" + new + ".stage") / "predecessor").mkdir(parents=True)
        swaps.append(package)
        return {"installed_sha256": new}

    monkeypatch.setattr(native, "_preserve_and_replace_source", swap)
    probes = []

    def probe(ca, leaf):
        probes.append((ca, leaf))
        if failure == "served-leaf":
            raise RuntimeError("served bootstrap leaf differs")

    monkeypatch.setattr(native, "_probe_bootstrap_tls", probe)
    commands = []
    state = {"active": "active"}

    def run(argv, **kwargs):
        if argv[0] == "/usr/bin/python3":
            assert swaps and argv[-1] == package_path + "/__init__.py"
            commands.append("origin")
            return Obj(returncode=0)
        assert argv[0] == "systemctl" and argv[-1] == unit
        if argv[1] == "show":
            field = argv[3].split("=", 1)[1]
            return Obj(
                stdout={
                    "FragmentPath": f"/etc/systemd/system/{unit}",
                    "DropInPaths": "",
                    "ActiveState": state["active"],
                    "MainPID": "0",
                    "ExecStart": "{ argv[]=/usr/bin/python3 -I -m "
                    f"palimpsest_local.nova_bootstrap_service serve --config {remote}/service.json ; }}",
                }[field].encode()
            )
        commands.append(argv[1])
        if argv[1] == "stop":
            state["active"] = "inactive"
        return Obj(stdout=b"")

    monkeypatch.setattr(subprocess, "run", run)
    if failure is None:
        native._rotate_worker_package_files(remote, unit, "c" * 64, "e" * 64, json.dumps(pins))
        assert commands == ["origin", "stop", "start", "is-active"]
        assert probes == [("CA", pins["server.pem"])]
    else:
        with pytest.raises(RuntimeError):
            native._rotate_worker_package_files(remote, unit, "c" * 64, "e" * 64, json.dumps(pins))
        # An unrenamed predecessor keeps serving; a started swap leaves the unit stopped for review.
        assert commands == (["origin", "stop", "start", "stop"] if failure == "served-leaf" else [])


def test_shipped_worker_scripts_define_every_module_helper_they_call():
    import types

    def names(code):
        found = set(code.co_names)
        for constant in code.co_consts:
            if isinstance(constant, types.CodeType):
                found |= names(constant)
        return found

    helpers = {
        name for name, value in vars(native).items() if name.startswith("_") and isinstance(value, types.FunctionType)
    }
    for entry, extra in (
        (native._rotate_worker_tls_files, (native._check_bootstrap_binding, native._probe_bootstrap_tls)),
        (
            native._rotate_worker_package_files,
            (native._check_bootstrap_binding, native._probe_bootstrap_tls, native._preserve_and_replace_source),
        ),
    ):
        script = native._worker_script(entry, *extra)
        definitions = script.rsplit("\n", 1)[0]
        namespace = {}
        exec(compile(definitions, "<worker>", "exec"), namespace)
        called = set().union(*(names(namespace[function.__name__].__code__) for function in (entry, *extra)))
        assert called & helpers <= namespace.keys()
        assert script.endswith(f"\n{entry.__name__}(*__import__('sys').argv[1:])")


def test_package_rotation_and_routine_upgrade_cli_dispatch(monkeypatch, tmp_path):
    parser = argparse.ArgumentParser()
    native_material.add_parser(parser.add_subparsers(required=True))
    called, barrier_calls = [], []
    monkeypatch.setattr(native, "rotate_worker_package", lambda **kwargs: called.append(kwargs))
    monkeypatch.setattr(native_material, "require_offline_barrier", lambda *args: barrier_calls.append(args))
    args = parser.parse_args(
        [
            "native",
            "rotate-worker-package",
            "--barrier-file",
            "barrier",
            "--barrier-sha256",
            "b" * 64,
            "--probe-file",
            "probe",
            "--preparation-file",
            "p",
            "--preparation-sha256",
            "pin",
            "--worker-ssh-key",
            "key",
            "--worker-cloud",
            "c",
            "--generation",
            "p3",
            "--package-sha256",
            "e" * 64,
            "--output",
            str(tmp_path / "out"),
        ]
    )
    assert native_material.dispatch(args) == 0
    assert barrier_calls == [(Path("barrier"), Path("probe"), "b" * 64)]
    assert called == [
        {
            "preparation_path": Path("p"),
            "expected_digest": "pin",
            "worker_ssh_key": Path("key"),
            "cloud": "c",
            "generation": "p3",
            "package_sha256": "e" * 64,
            "output": tmp_path / "out",
        }
    ]
