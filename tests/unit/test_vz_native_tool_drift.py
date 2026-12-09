from __future__ import annotations

import os

import pytest

from palimpsest_local import vz_native_runtime as native


def _pinned_config(tmp_path, *, tool_time_drift):
    home = tmp_path / "pinned-home"
    home.mkdir(mode=0o700)
    tool = tmp_path / "ssh"
    tool.write_bytes(b"#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    _raw, tool_digest, tool_stamp = native._file(tool, executable=True, capture=False)
    value = {"lima_home": str(home), "expires_unix": None, "ssh": {"path": str(tool), "sha256": tool_digest}}
    config_path = tmp_path / "host.json"
    config_path.write_bytes(native._json(value))
    config_path.chmod(0o600)
    _raw, digest, stamp = native._file(config_path, private=True, limit=native._MAX_JSON)
    info = home.stat()
    config = native.VZHostConfig(
        config_path,
        digest,
        tuple(stamp),
        value,
        {"ssh": tool},
        {"ssh": tuple(tool_stamp)},
        (info.st_dev, info.st_ino),
        tool_time_drift,
    )
    return config, tool


def _move_times(path):
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 86_400_000_000_000))


def test_ordinary_authority_refuses_in_place_os_tool_timestamp_drift(tmp_path):
    config, tool = _pinned_config(tmp_path, tool_time_drift=False)
    config.verify()
    _move_times(tool)
    with pytest.raises(native.VZNativeHold, match="tool identity changed"):
        config.verify()


def test_destruction_authority_accepts_only_timestamp_drift_of_identical_tool(tmp_path):
    config, tool = _pinned_config(tmp_path, tool_time_drift=True)
    _move_times(tool)
    config.verify()


@pytest.mark.parametrize("change", ["content", "replaced", "mode"])
def test_destruction_authority_still_refuses_changed_tool_identity_or_content(tmp_path, change):
    config, tool = _pinned_config(tmp_path, tool_time_drift=True)
    if change == "content":
        tool.write_bytes(b"#!/bin/sh\nexit 1\n")
    elif change == "replaced":
        replacement = tmp_path / "ssh.new"
        replacement.write_bytes(tool.read_bytes())
        replacement.chmod(0o755)
        os.replace(replacement, tool)
    else:
        tool.chmod(0o750)
    _move_times(tool)
    with pytest.raises(native.VZNativeHold, match="tool identity changed"):
        config.verify()
