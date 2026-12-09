from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from palimpsest_local import vz_native_runtime as native

PRINT_UMASK = "import os; value = os.umask(0); print(format(value, '04o'))"


def _config(tool: Path):
    return SimpleNamespace(
        verify=lambda **_kwargs: None,
        value={"expires_unix": None},
        environment=lambda: {"PATH": "/usr/bin:/bin"},
        tools={"limactl": tool},
    )


@pytest.fixture
def restrictive_caller(tmp_path, monkeypatch):
    custody = tmp_path / "custody"
    custody.mkdir(mode=0o700)
    tool = tmp_path / "limactl"
    tool.write_text(f"#!{sys.executable}\n{PRINT_UMASK}\n")
    tool.chmod(0o755)
    monkeypatch.setattr(native, "_require_native_custody_owner", lambda: None)
    previous = os.umask(0o077)
    try:
        yield _config(tool), custody
    finally:
        os.umask(previous)


def test_lima_runs_under_conventional_umask_despite_restrictive_caller(restrictive_caller):
    config, custody = restrictive_caller
    # The caller (for example a credential-handling harness) keeps 077; Lima must still write
    # authored boot inputs such as kernel.cmdline as 0644.
    assert native._lima(config, ["--version"], custody).decode().strip() == "0022"
    assert os.umask(0o077) == 0o077


def test_other_bounded_actors_keep_the_caller_umask(restrictive_caller):
    config, custody = restrictive_caller
    code, stdout, _ = native._bounded(config, [sys.executable, "-c", PRINT_UMASK], custody=custody, operation="probe")
    assert code == 0 and stdout.decode().strip() == "0077"
