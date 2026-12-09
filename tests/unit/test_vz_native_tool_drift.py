from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from palimpsest_local import runtime_dispatch
from palimpsest_local import vz_native_runtime as native
from palimpsest_local.runtime_types import (
    DispatchKey,
    ExistingRunRecord,
    RuntimeBackend,
    RuntimeKind,
    RuntimeOperation,
    RuntimePreflightError,
)

TOOLS = ("limactl", "qemu_img", "ssh", "ssh_keygen")


def _os_owned(monkeypatch, tool_paths):
    """Report the tools as root-owned, as OS-managed /usr/bin tools are; tests cannot chown."""
    real = native._file

    def file(path, *args, **kwargs):
        raw, digest, stamp = real(path, *args, **kwargs)
        if str(path) in tool_paths:
            stamp = list(stamp)
            stamp[2] = 0
        return raw, digest, stamp

    monkeypatch.setattr(native, "_file", file)


def _host(tmp_path, monkeypatch, *, root_owned=True):
    home = tmp_path / "pinned-home"
    home.mkdir(mode=0o700)
    paths = {}
    for name in TOOLS:
        tool = tmp_path / name
        tool.write_bytes(b"#!/bin/sh\nexit 0\n# " + name.encode() + b"\n")
        tool.chmod(0o755)
        paths[name] = tool
    if root_owned:
        _os_owned(monkeypatch, {str(path) for path in paths.values()})
    pins, stamps = {}, {}
    for name, tool in paths.items():
        _raw, digest, stamp = native._file(tool, executable=True, capture=False)
        pins[name] = {"path": str(tool), "sha256": digest}
        stamps[name] = list(stamp)
    value = {"lima_home": str(home), "expires_unix": None, **pins}
    config_path = tmp_path / "host.json"
    config_path.write_bytes(native._json(value))
    config_path.chmod(0o600)
    _raw, digest, stamp = native._file(config_path, private=True, limit=native._MAX_JSON)
    info = home.stat()
    vz_native = {
        "host_config_path": str(config_path),
        "host_config_digest": digest,
        "host_authority": {
            "config_stamp": list(stamp),
            "home_identity": [info.st_dev, info.st_ino],
            "tools": {name: str(tool) for name, tool in paths.items()},
            "tool_stamps": stamps,
        },
    }
    return vz_native, paths


def _move_times(path):
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 86_400_000_000_000))


def test_ordinary_authority_refuses_in_place_os_tool_timestamp_drift(tmp_path, monkeypatch):
    vz_native, paths = _host(tmp_path, monkeypatch)
    native._bound_host_config(vz_native)
    _move_times(paths["ssh"])
    with pytest.raises(native.VZNativeHold, match="tool identity changed"):
        native._bound_host_config(vz_native)


def test_removal_authority_accepts_only_timestamp_drift_of_identical_os_tool(tmp_path, monkeypatch):
    vz_native, paths = _host(tmp_path, monkeypatch)
    _move_times(paths["ssh"])
    native._bound_host_config(vz_native, tool_time_drift=True).verify(allow_expired=True)


@pytest.mark.parametrize("change", ["content", "replaced", "mode", "user-owned"])
def test_removal_authority_still_refuses_changed_tool_identity_content_or_owner(tmp_path, monkeypatch, change):
    vz_native, paths = _host(tmp_path, monkeypatch, root_owned=change != "user-owned")
    tool = paths["ssh"]
    if change == "content":
        tool.write_bytes(tool.read_bytes().replace(b"exit 0", b"exit 1"))
    elif change == "replaced":
        replacement = tmp_path / "ssh.new"
        replacement.write_bytes(tool.read_bytes())
        replacement.chmod(0o755)
        os.replace(replacement, tool)
    elif change == "mode":
        tool.chmod(0o750)
    _move_times(tool)
    with pytest.raises(native.VZNativeHold, match="tool identity changed"):
        native._bound_host_config(vz_native, tool_time_drift=True)


@pytest.mark.parametrize(
    ("operation", "hold", "status", "allowed"),
    [
        (RuntimeOperation.RM, "retained-authority-changed", "failed", True),
        (RuntimeOperation.RM, None, "stopped", False),
        (RuntimeOperation.RM, "retained-authority-changed", "removed", False),
        (RuntimeOperation.START, "retained-authority-changed", "failed", False),
        (RuntimeOperation.STOP, "retained-authority-changed", "failed", False),
        (RuntimeOperation.RECONCILE, "retained-authority-changed", "failed", False),
    ],
)
def test_public_preflight_relaxes_only_held_run_removal(tmp_path, monkeypatch, operation, hold, status, allowed):
    vz_native, paths = _host(tmp_path, monkeypatch)
    vz_native["hold"] = hold
    record = ExistingRunRecord(
        "held",
        "00000000-0000-0000-0000-000000000001",
        2,
        DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ),
    )
    ledger = {"status": status, "vz_native": vz_native}

    @contextmanager
    def locked(_roots, name, *, expected=None, observation_budget=None):
        assert name == record.name and expected == record
        yield SimpleNamespace(record=record, mutable_state=lambda: ledger)

    def pinned_lima(config, **_kwargs):
        config.verify(allow_expired=True)  # the provider probe itself is out of scope here
        return config

    monkeypatch.setattr(native, "locked_existing_run", locked)
    monkeypatch.setattr(native, "preflight_pinned_lima", pinned_lima)
    _move_times(paths["ssh"])
    host = runtime_dispatch.platforms.HostPlatform("Darwin", "aarch64")
    if allowed:
        report = runtime_dispatch.preflight_existing_record(record, operation, roots=object(), host=host, now_ns=1)
        assert report.successful
    else:
        with pytest.raises((RuntimePreflightError, native.VZNativeHold)):
            runtime_dispatch.preflight_existing_record(record, operation, roots=object(), host=host, now_ns=1)
