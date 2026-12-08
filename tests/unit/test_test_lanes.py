"""Selection is explicit, conservative, disjoint and never an implicit proof run."""

import ast
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts/test_lanes.py"
_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
_TEST_WORKFLOW = _WORKFLOWS / "test.yml"
_SPEC = importlib.util.spec_from_file_location("palimpsest_test_lanes", _SCRIPT)
lanes = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = lanes
_SPEC.loader.exec_module(lanes)


def test_current_manifest_is_complete_disjoint_and_has_no_special_in_portable():
    lanes.validate_manifest()
    portable = {selector for lane in lanes.PORTABLE for selector in lanes.selectors(lane)}
    special = {selector for lane in lanes.SPECIAL_FILES for selector in lanes.selectors(lane)}
    assert portable.isdisjoint(special)
    assert sum(len(lanes.selectors(lane)) for lane in lanes.LANES) == len(portable | special)
    assert lanes.LIVE_FILE not in portable
    assert lanes.LIVE_FILE + "::test_live_oci_root" not in portable
    assert lanes.LIVE_FILE + "::test_live_oci_root" in special
    assert all(not item.startswith("hub/") for item in portable)
    assert "hub" not in lanes.expand_lanes(["full"])


def test_exec_record_integration_and_native_proof_have_exact_separate_owners():
    integration = "tests/unit/test_oci_exec_record_integration.py"
    helpers = "tests/unit/test_oci_exec_record_live_helpers.py"
    live = "tests/kvm/test_oci_exec_record_cli_live.py"
    assert integration in lanes.selectors("oci-monitor")
    assert all(integration not in lanes.selectors(lane) for lane in lanes.LANES if lane != "oci-monitor")
    assert helpers in lanes.selectors("oci-monitor")
    assert all(helpers not in lanes.selectors(lane) for lane in lanes.LANES if lane != "oci-monitor")
    assert live in lanes.selectors("native-live")
    assert all(live not in lanes.selectors(lane) for lane in lanes.LANES if lane != "native-live")

    integration_change = lanes.select_changed((integration,))
    assert integration_change.lanes == ("oci-monitor",) and integration_change.suggested == ()
    live_change = lanes.select_changed((live,))
    assert live_change.lanes == () and live_change.suggested == ("native-live",)
    assert "PALIMPSEST_OCI_EXEC_RECORD_CLI_LIVE=1" in lanes.SPECIAL_NOTES["native-live"]
    assert live not in lanes.commands(("full",))[0]


def test_retained_root_public_proof_is_native_only_and_explicitly_opted_in():
    live = "tests/kvm/test_oci_retained_root_cli_live.py"
    assert live in lanes.selectors("native-live")
    assert all(live not in lanes.selectors(lane) for lane in lanes.LANES if lane != "native-live")
    selection = lanes.select_changed((live,))
    assert selection.lanes == () and selection.suggested == ("native-live",)
    assert "PALIMPSEST_OCI_RETAINED_ROOT_CLI_LIVE=1" in lanes.SPECIAL_NOTES["native-live"]


def test_docker_hub_proof_has_portable_contract_and_native_only_execution():
    contract = "tests/unit/test_oci_docker_hub_cli_live_contract.py"
    live = "tests/kvm/test_oci_docker_hub_cli_live.py"
    assert contract in lanes.selectors("host-runtime")
    assert live in lanes.selectors("native-live")
    assert all(live not in lanes.selectors(lane) for lane in lanes.LANES if lane != "native-live")
    selection = lanes.select_changed((live,))
    assert selection.lanes == () and selection.suggested == ("native-live",)
    native_note = lanes.SPECIAL_NOTES["native-live"]
    assert "PALIMPSEST_OCI_DOCKER_HUB_{HELLO,REDIS,REDIS_USER,NGINX}_LIVE=1" in native_note
    assert "REDIS_USER is the separate explicit --user redis proof" in native_note
    assert "REDIS remains the unchanged default-process compatibility proof" in native_note


def test_real_packer_component_tests_are_native_only():
    nodes = {
        f"{lanes.FS_FILE}::test_real_staged_squashfs_accepts_minimal_layer",
        f"{lanes.FS_FILE}::test_real_staged_squashfs_build_is_byte_deterministic",
        f"{lanes.FS_FILE}::test_real_squashfs_preserves_literal_backslash_as_a_linux_filename",
    }
    assert nodes <= set(lanes.selectors("native-live"))
    assert all(nodes.isdisjoint(lanes.selectors(lane)) for lane in lanes.LANES if lane != "native-live")
    assert "PALIMPSEST_OCI_PACK_LIVE=1" in lanes.SPECIAL_NOTES["native-live"]


@pytest.fixture
def tiny_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(lanes, "PORTABLE_FILES", {"small": ("tests/test_small.py",)})
    monkeypatch.setattr(lanes, "SPECIAL_FILES", {"proof": ()})
    monkeypatch.setattr(lanes, "PORTABLE", ("small",))
    monkeypatch.setattr(lanes, "LANES", ("small", "proof"))
    monkeypatch.setattr(lanes, "MIXED", {"tests/test_mixed.py": {"small": ("test_unit",), "proof": ("test_proof",)}})
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_small.py").write_text("def test_small(): pass\n")
    (tmp_path / "tests/test_mixed.py").write_text("def test_unit(): pass\ndef test_proof(): pass\n")
    lanes.validate_manifest(tmp_path)
    return tmp_path


@pytest.mark.parametrize("damage", ["new-file", "missing-file", "new-mixed", "missing-mixed", "duplicate", "class"])
def test_manifest_refuses_unclassified_or_overlapping_coverage(tiny_manifest, monkeypatch, damage):
    root = tiny_manifest
    if damage == "new-file":
        (root / "tests/test_new.py").write_text("def test_new(): pass\n")
    elif damage == "missing-file":
        (root / "tests/test_small.py").unlink()
    elif damage == "new-mixed":
        with (root / "tests/test_mixed.py").open("a") as stream:
            stream.write("def test_added(): pass\n")
    elif damage == "missing-mixed":
        (root / "tests/test_mixed.py").write_text("def test_unit(): pass\n")
    elif damage == "duplicate":
        monkeypatch.setattr(lanes, "SPECIAL_FILES", {"proof": ("tests/test_small.py",)})
    else:
        with (root / "tests/test_mixed.py").open("a") as stream:
            stream.write("class TestNew:\n    def test_new(self): pass\n")
    with pytest.raises(lanes.LaneError):
        lanes.validate_manifest(root)


def test_changed_direct_tests_select_exact_lanes_and_do_not_enable_proofs():
    selection = lanes.select_changed(("tests/unit/test_oci_monitor_ipc.py",))
    assert selection.lanes == ("oci-monitor",)
    assert selection.suggested == ()
    mixed = lanes.select_changed((lanes.LIVE_FILE,))
    assert mixed.lanes == ("qualification",)
    assert mixed.suggested == ("native-live",)
    proof = lanes.select_changed(("tests/e2e/test_local_oci_build_run.py",))
    assert proof.lanes == () and proof.suggested == ("gate2",)


@pytest.mark.parametrize(
    "path",
    [
        "src/palimpsest_local/state.py",
        "src/palimpsest_local/oci_store.py",
        "src/palimpsest_local/new_module.py",
        "src/palimpsest_local/new_namespace/oci_monitor_ipc.py",
        "conftest.py",
        "pyproject.toml",
        ".github/workflows/ci.yml",
    ],
)
def test_core_and_unknown_changes_fall_back_to_all_portable(path):
    result = lanes.select_changed((path,))
    assert result.lanes == lanes.PORTABLE
    assert "native-live" in result.suggested
    assert not set(result.lanes) & set(lanes.SPECIAL_FILES)


@pytest.mark.parametrize("module", ["oci_boot_access", "oci_monitor_ipc", "oci_root_runtime", "oci_shared_traversal"])
def test_security_boundary_dependencies_include_consumers_and_suggest_native(module):
    result = lanes.select_changed((f"src/palimpsest_local/{module}.py",))
    assert {"oci-monitor", "oci-access", "qualification"} <= set(result.lanes)
    if module in {"oci_boot_access", "oci_monitor_ipc"}:
        assert set(result.lanes) == {"oci-monitor", "oci-access", "qualification"}
    assert {"native-live", "gate2"} <= set(result.suggested)


@pytest.mark.parametrize(
    ("module", "expected", "suggested"),
    [
        ("oci_resource_status", {"host-runtime", "core-cli"}, ()),
        ("oci_worker_limits", {"host-runtime", "oci-store"}, ("native-live",)),
    ],
)
def test_resource_status_sources_select_only_exact_consumers(module, expected, suggested):
    result = lanes.select_changed((f"src/palimpsest_local/{module}.py",))
    assert set(result.lanes) == expected
    assert result.suggested == suggested


def test_root_volume_inventory_source_selects_cli_and_store_contracts_only():
    result = lanes.select_changed(("src/palimpsest_local/oci_root_volume_inventory.py",))
    assert set(result.lanes) == {"core-cli", "host-runtime", "oci-store"}
    assert result.suggested == ()


def test_oci_exec_record_source_selects_exact_consumers_and_new_native_proof():
    result = lanes.select_changed(("src/palimpsest_local/oci_exec_record.py",))
    assert result.lanes == ("core-cli", "oci-monitor")
    assert result.suggested == ("native-live",)


def test_exec_record_virsh_helper_selects_portable_regressions_and_native_consumer():
    result = lanes.select_changed(("tests/kvm/virsh_output.py",))
    assert result.lanes == ("oci-monitor",)
    assert result.suggested == ("native-live",)


def test_exec_record_session_consumer_selects_affected_lanes_and_external_proofs():
    result = lanes.select_changed(("src/palimpsest_local/oci_exec_session.py",))
    assert set(result.lanes) == {
        "core-cli",
        "host-runtime",
        "oci-guest",
        "oci-monitor",
        "oci-access",
        "qualification",
    }
    assert result.suggested == ("native-live", "gate2")


@pytest.mark.parametrize("module", ["cli", "runtime_dispatch"])
def test_shared_cli_and_dispatch_modules_keep_conservative_fallback(module):
    result = lanes.select_changed((f"src/palimpsest_local/{module}.py",))
    assert result.lanes == lanes.PORTABLE
    assert result.suggested == tuple(lane for lane in lanes.SPECIAL_FILES if lane != "hub")


@pytest.mark.parametrize(
    "module",
    ["oci_materializer", "oci_materializer_worker", "oci_packer", "oci_worker_protocol"],
)
def test_materializer_worker_sources_preserve_broad_consumers_and_suggest_external_proofs(module):
    result = lanes.select_changed((f"src/palimpsest_local/{module}.py",))

    assert set(result.lanes) == {
        "build-registry",
        "core-cli",
        "host-runtime",
        "oci-access",
        "oci-guest",
        "oci-monitor",
        "oci-store",
        "qualification",
    }
    assert result.suggested == ("native-live", "guest-kvm", "guest-binary", "filesystem", "gate1", "gate2")


def test_documentation_and_empty_changes_explain_no_tests():
    for paths in ((), ("README.md", "docs/acceptance.md")):
        selection = lanes.select_changed(paths)
        assert selection.lanes == selection.suggested == ()
        assert selection.reasons


def test_tool_and_workflow_changes_select_bounded_contracts():
    result = lanes.select_changed(
        ("scripts/test_lanes.py", ".github/workflows/test.yml", ".github/workflows/development-package.yml")
    )
    assert set(result.lanes) == {"core-cli", "qualification"}
    assert any("all-portable CI" in reason for reason in result.reasons)


def test_full_preserves_explicit_legacy_root_suite_and_original_skip_behavior(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(
        lanes.subprocess, "run", lambda command, **kwargs: calls.append(command) or SimpleNamespace(returncode=0)
    )
    monkeypatch.delenv("PALIMPSEST_OCI_ROOT_E2E", raising=False)
    assert lanes.main(["run", "full"]) == 0
    assert calls == [(sys.executable, "-m", "pytest", "-q", "tests")]
    assert "may SKIP" in capsys.readouterr().out
    with pytest.raises(lanes.LaneError):
        lanes.expand_lanes(["full", "portable"])


def test_hub_is_separate_environment_not_implicit_portable():
    result = lanes.select_changed(("hub/src/palimpsest_hub/main.py",))
    assert result.lanes == () and result.suggested == ("hub",)
    (command,) = lanes.commands(("hub",))
    assert command[:4] == (sys.executable, "-m", "pytest", "-q")
    assert command[command.index("-c") + 1] == "hub/pyproject.toml"


def test_hub_native_sql_qualification_uses_exact_files_and_instance_nodes():
    paths = {
        "hub/tests/test_native_state_sql.py",
        "hub/tests/test_native_state_admission.py",
        "hub/tests/test_native_state_cleanup.py",
        "hub/tests/test_native_state_grants.py",
        "hub/tests/test_native_state_keys.py",
        "hub/tests/test_native_state_settlement.py",
        "hub/tests/test_native_state_handoff.py",
        "hub/tests/test_native_state_binding.py",
        "hub/tests/test_native_state_rotation.py",
    }
    instances = "hub/tests/test_instances.py"
    tree = ast.parse((lanes.ROOT / instances).read_text(encoding="utf-8"))
    nodes = {
        f"{instances}::{node.name}"
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_native_")
    }
    assert nodes
    assert set(lanes.selectors("hub-native-sql")) == paths | nodes
    assert not paths.intersection(lanes.selectors("hub"))
    assert lanes.select_changed((instances,)).suggested == ("hub", "hub-native-sql")
    assert lanes.REQUIRED_ENV["hub-native-sql"] == {
        "PALIMPSEST_REQUIRE_NATIVE_SQL": "1",
        "PALIMPSEST_NATIVE_TEST_SQL_URL": None,
    }
    assert lanes.commands(("hub-native-sql",)) == (
        (
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            "hub/pyproject.toml",
            "-p",
            "scripts.test_lanes",
            "--test-lane-require-executed",
            *sorted(paths | nodes),
        ),
    )


def _git(root, *argv):
    return subprocess.run(["git", *argv], cwd=root, text=True, capture_output=True, check=True).stdout.strip()


def test_changed_discovery_includes_committed_staged_unstaged_deleted_and_untracked(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    for name in ("tracked.py", "deleted.py", "staged.py", "committed.py"):
        (tmp_path / name).write_text("before\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "baseline")
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "committed.py").write_text("committed\n")
    _git(tmp_path, "add", "committed.py")
    _git(tmp_path, "commit", "-qm", "committed change")
    (tmp_path / "staged.py").write_text("staged\n")
    _git(tmp_path, "add", "staged.py")
    (tmp_path / "tracked.py").write_text("unstaged\n")
    (tmp_path / "deleted.py").unlink()
    unusual = "spaces\n$(not-a-command).md"
    (tmp_path / unusual).write_text("untracked\n")
    assert set(lanes.changed_files(base, tmp_path)) == {
        "tracked.py",
        "deleted.py",
        "staged.py",
        "committed.py",
        unusual,
    }
    with pytest.raises(lanes.LaneError):
        lanes.changed_files("--not-a-revision;echo bad", tmp_path)


@pytest.mark.parametrize("value", ["0/2", "3/2", "1/0", "1/257", "01/2", "1", "1/2/3", "x/y"])
def test_shard_invalid_values_fail_closed(value):
    with pytest.raises(lanes.LaneError):
        lanes.parse_shard(value)


def test_node_shards_are_deterministic_disjoint_and_complete():
    nodes = [f"tests/unit/test_oci_store.py::test_large[case-{i}]" for i in range(1000)]
    groups = [{node for node in nodes if lanes.node_shard(node, 6) == i} for i in range(1, 7)]
    assert set.union(*groups) == set(nodes)
    assert sum(map(len, groups)) == len(nodes)
    assert all(groups)
    assert all(groups[i].isdisjoint(groups[j]) for i in range(6) for j in range(i))
    assert lanes.node_shard(nodes[0], 6) == lanes.node_shard(nodes[0], 6)
    assert max(map(len, groups)) < 220  # Sanity, not a runtime balance claim.


def test_portable_command_shards_nodes_without_special_selectors_or_environment_mutation(monkeypatch):
    monkeypatch.setenv("PALIMPSEST_REQUIRE_OCI_ROOT_LIBVIRT", "1")
    before = dict(os.environ)
    (command,) = lanes.commands(lanes.expand_lanes(["portable"]), "2/6")
    assert command[:4] == (sys.executable, "-m", "pytest", "-q")
    assert command[command.index("--test-lane-shard") + 1] == "2/6"
    assert lanes.LIVE_FILE + "::test_live_oci_root" not in command
    assert "tests/kvm/test_oci_guest_stage1_live.py" not in command
    assert "tests/integration/test_oci_guest_stage1_binary.py" not in command
    assert dict(os.environ) == before
    with pytest.raises(lanes.LaneError):
        lanes.commands(("native-live",), "1/2")


def _load_workflow(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _test_workflow_jobs():
    return _load_workflow(_TEST_WORKFLOW)["jobs"]


_SHARD_SETUP_STEPS = [
    {"uses": "actions/checkout@v4"},
    {"uses": "astral-sh/setup-uv@v6"},
    {"uses": "actions/setup-python@v5", "with": {"python-version": "3.12"}},
    {"run": "uv sync --frozen --extra dev"},
]
_IMPORT_SMOKE = {"run": 'uv run python -c "import palimpsest_local; import palimpsest_local.cli"'}


@pytest.mark.parametrize(
    ("job_id", "count", "runner", "extra_steps", "aggregator", "check_name"),
    [
        ("portable-linux", 6, "ubuntu-latest", [], "pure", "Pure contracts (Python 3.12)"),
        ("portable-macos", 4, "macos-15", [_IMPORT_SMOKE], "unit-macos", "Unit tests (macOS 15)"),
    ],
)
def test_ci_portable_matrix_runs_every_shard_in_one_wave(job_id, count, runner, extra_steps, aggregator, check_name):
    workflow = _load_workflow(_TEST_WORKFLOW)
    jobs = workflow["jobs"]
    job = jobs[job_id]
    # No job-level `if`/`env`/`defaults`/`continue-on-error`/`container`: each could make a
    # shard report success without running its nodes, and the aggregator reads only results.
    assert set(job) == {"name", "runs-on", "strategy", "steps"}
    assert job["runs-on"] == runner
    assert "env" not in workflow  # e.g. PYTEST_ADDOPTS=--collect-only for every shard.
    strategy = job["strategy"]
    assert set(strategy) <= {"fail-fast", "matrix", "max-parallel"}
    # Exactly the shard axis: an `exclude`/`include` would drop or add a shard silently.
    assert strategy["matrix"] == {"shard": list(range(1, count + 1))}
    assert strategy["fail-fast"] is False
    # A cap below the shard count queues a second wave onto the critical path.
    assert strategy.get("max-parallel", count) >= count
    # Exact steps: no step `if`/`shell`/`env`/`continue-on-error`, no checkout `ref`, and no
    # extra step (a `$GITHUB_ENV` write reaches the shard command). The runner is called
    # directly with the matrix value; no wrapper can drop `--shard`.
    command = f"uv run python scripts/test_lanes.py run portable --shard ${{{{ matrix.shard }}}}/{count}"
    assert job["steps"] == [*_SHARD_SETUP_STEPS, *extra_steps, {"run": command}]
    assert job["name"].endswith(f"/{count})")
    gate = jobs[aggregator]
    assert gate["name"] == check_name
    assert gate["if"] == "always()"
    assert job_id in gate["needs"]


_AGGREGATORS = {
    "pure": "Pure contracts (Python 3.12)",
    "unit-macos": "Unit tests (macOS 15)",
}

# Verdict scripts execute under bash -e; test their exit status across outcomes.
_AGGREGATOR_VERDICTS = {
    "pure": (
        ["checks", "portable-linux", "hub-native-sql"],
        {
            "CHECKS_RESULT": "${{ needs.checks.result }}",
            "PORTABLE_RESULT": "${{ needs.portable-linux.result }}",
            "HUB_NATIVE_SQL_RESULT": "${{ needs.hub-native-sql.result }}",
        },
        'test "$CHECKS_RESULT" = success && test "$PORTABLE_RESULT" = success && test "$HUB_NATIVE_SQL_RESULT" = success',
    ),
    "unit-macos": (
        ["portable-macos"],
        {"PORTABLE_RESULT": "${{ needs.portable-macos.result }}"},
        'test "$PORTABLE_RESULT" = success',
    ),
    "kvm-required": (
        ["kvm"],
        {
            "PALIMPSEST_KVM_ENABLED": "${{ vars.PALIMPSEST_KVM_ENABLED }}",
            "PALIMPSEST_KVM_RESULT": "${{ needs.kvm.result }}",
        },
        None,
    ),
}


def test_ci_test_jobs_start_without_a_gate_job_in_front():
    jobs = _test_workflow_jobs()
    assert {
        job_id: job["needs"] for job_id, job in jobs.items() if "needs" in job and job_id not in _AGGREGATOR_VERDICTS
    } == {}
    assert {job_id: jobs[job_id]["name"] for job_id in _AGGREGATORS} == _AGGREGATORS
    assert jobs["pure"]["if"] == jobs["unit-macos"]["if"] == "always()"
    assert {
        job_id for job_id, job_config in jobs.items() if "if" in job_config and job_id not in _AGGREGATOR_VERDICTS
    } == {"kvm"}


# Exact job keys keep portable jobs unconditionally runnable and native credentials scoped.
_TEST_JOB_KEYS = {
    "checks": {"name", "runs-on", "steps"},
    "portable-linux": {"name", "runs-on", "strategy", "steps"},
    "pure": {"name", "if", "needs", "runs-on", "steps"},
    "oci-fs-proof": {"name", "runs-on", "steps"},
    "local-oci-build": {"name", "runs-on", "steps"},
    "guest-stage1-binary": {"name", "runs-on", "steps"},
    "portable-macos": {"name", "runs-on", "strategy", "steps"},
    "unit-macos": {"name", "if", "needs", "runs-on", "steps"},
    "hub": {"name", "runs-on", "defaults", "steps"},
    "hub-native-sql": {"name", "runs-on", "services", "steps"},
    "kvm": {"name", "if", "runs-on", "environment", "concurrency", "timeout-minutes", "steps"},
    "kvm-required": {"name", "if", "needs", "runs-on", "steps"},
}


def test_ci_test_workflow_jobs_and_token_are_pinned():
    workflow = _load_workflow(_TEST_WORKFLOW)
    # Workflow-level tokens stay read-only; no workflow-wide environment or shell overrides.
    assert set(workflow) == {"name", True, "permissions", "jobs"}
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert {job_id: set(job) for job_id, job in jobs.items()} == _TEST_JOB_KEYS
    # hub's `defaults` is pinned by value: a `defaults.run.shell` such as `true {0}` would
    # turn every hub step green without running it.
    assert jobs["hub"]["defaults"] == {"run": {"working-directory": "hub"}}


def test_ci_hub_native_sql_uses_isolated_hosted_service_and_requires_the_registered_lane():
    job = _test_workflow_jobs()["hub-native-sql"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["services"] == {
        "mariadb": {
            "image": "mariadb:10.11",
            "env": {
                "MARIADB_ROOT_HOST": "%",
                "MARIADB_ROOT_PASSWORD": "native-sql-fixture",
            },
            "ports": ["3306/tcp"],
            "options": '--health-cmd "healthcheck.sh --connect --innodb_initialized" '
            "--health-interval 2s --health-timeout 5s --health-retries 30",
        }
    }
    assert job["steps"] == [
        {"uses": "actions/checkout@v4", "with": {"persist-credentials": False}},
        {"uses": "astral-sh/setup-uv@v6"},
        {"uses": "actions/setup-python@v5", "with": {"python-version": "3.12"}},
        {
            "name": "Qualify native SQL state and Hub routes",
            "env": {
                "PALIMPSEST_NATIVE_TEST_SQL_URL": (
                    "mysql+asyncmy://root:native-sql-fixture@127.0.0.1:${{ job.services.mariadb.ports[3306] }}"
                ),
                "PALIMPSEST_REQUIRE_NATIVE_SQL": "1",
            },
            "run": "uv run --project hub --frozen --extra dev python scripts/test_lanes.py run hub-native-sql",
        },
    ]


@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped", ""])
def test_ci_pure_verdict_rejects_unsuccessful_hub_native_sql_result(result):
    (step,) = _test_workflow_jobs()["pure"]["steps"]
    completed = subprocess.run(
        ["bash", "-ec", step["run"]],
        env={"CHECKS_RESULT": "success", "PORTABLE_RESULT": "success", "HUB_NATIVE_SQL_RESULT": result},
        check=False,
    )
    assert (completed.returncode == 0) is (result == "success")


@pytest.mark.parametrize("job_id", sorted(_AGGREGATOR_VERDICTS))
def test_ci_aggregator_verdict_accepts_only_every_dependency_succeeding(job_id):
    workflow = _load_workflow(_TEST_WORKFLOW)
    needs, env, script = _AGGREGATOR_VERDICTS[job_id]
    job = workflow["jobs"][job_id]
    assert "defaults" not in workflow
    assert "env" not in workflow
    assert set(job) == {"name", "if", "needs", "runs-on", "steps"}
    assert job["needs"] == needs
    (step,) = job["steps"]
    assert set(step) == {"name", "env", "run"}
    assert step["env"] == env
    if job_id != "kvm-required":
        assert job["if"] == "always()"
    if script is not None:
        assert step["run"] == script
    for dependency in needs:
        assert set(workflow["jobs"][dependency]) == _TEST_JOB_KEYS[dependency], dependency


def _github_condition(expression: str, values: dict[str, str], *, cancelled: bool = False) -> bool:
    """Evaluate the restricted GitHub boolean expression shape used by native jobs."""
    substituted = re.sub(
        r"\b(?:github|vars|needs)\.[\w.-]+", lambda match: repr(values.get(match.group(), "")), expression
    )
    substituted = re.sub(r"!(?!=)", " not ", substituted)
    tree = ast.parse(substituted.replace("&&", " and ").replace("||", " or ").strip(), mode="eval")
    # Without an explicit status function, GitHub implicitly requires success().
    has_status_function = any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"always", "cancelled"}
        for node in ast.walk(tree)
    )
    if not has_status_function and (
        cancelled
        or any(
            result != "success"
            for reference, result in values.items()
            if reference.startswith("needs.") and reference.endswith(".result")
        )
    ):
        return False

    def evaluate(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not evaluate(node.operand)
        if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
            results = [bool(evaluate(value)) for value in node.values]
            return all(results) if isinstance(node.op, ast.And) else any(results)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
            left, right = evaluate(node.left), evaluate(node.comparators[0])
            if isinstance(left, str) and isinstance(right, str):
                return left.casefold() == right.casefold()
            return left == right
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            if node.func.id == "always" and not node.args:
                return True
            if node.func.id == "cancelled" and not node.args:
                return cancelled
            if node.func.id == "startsWith" and len(node.args) == 2:
                return evaluate(node.args[0]).casefold().startswith(evaluate(node.args[1]).casefold())
        raise AssertionError(f"unsupported GitHub expression: {ast.dump(node)}")

    return bool(evaluate(tree.body))


@pytest.mark.parametrize(
    ("event", "ref", "repository", "enabled", "test_proof", "test_verdict", "release_proof"),
    [
        ("push", "refs/heads/main", "openstack-afterglow/palimpsest", "true", True, True, False),
        ("push", "refs/heads/dev", "openstack-afterglow/palimpsest", "true", True, True, False),
        ("push", "refs/heads/main", "openstack-afterglow/palimpsest", "false", False, True, False),
        ("pull_request", "refs/pull/5/merge", "openstack-afterglow/palimpsest", "true", False, False, False),
        ("workflow_call", "refs/heads/main", "openstack-afterglow/palimpsest", "true", False, False, False),
        ("push", "refs/heads/feature", "openstack-afterglow/palimpsest", "true", False, False, False),
        ("push", "refs/heads/main", "some-fork/palimpsest", "true", False, False, False),
        ("push", "refs/tags/v1.2", "openstack-afterglow/palimpsest", "true", False, False, True),
        ("push", "refs/tags/v1.2", "openstack-afterglow/palimpsest", "false", False, False, False),
        ("push", "refs/tags/v1.2", "some-fork/palimpsest", "true", False, False, False),
    ],
)
def test_native_jobs_use_positive_repository_event_ref_allowlist(
    event, ref, repository, enabled, test_proof, test_verdict, release_proof
):
    values = {
        "github.event_name": event,
        "github.ref": ref,
        "github.repository": repository,
        "vars.PALIMPSEST_KVM_ENABLED": enabled,
    }
    test_jobs = _test_workflow_jobs()
    release_jobs = _load_workflow(_WORKFLOWS / "release.yml")["jobs"]
    assert _github_condition(test_jobs["kvm"]["if"], values) is test_proof
    assert _github_condition(test_jobs["kvm-required"]["if"], values) is test_verdict
    assert _github_condition(release_jobs["kvm-proof"]["if"], values) is release_proof


@pytest.mark.parametrize("enabled", ["true", "false", "", "TRUE", "FALSE", "invalid", "1"])
@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped", ""])
def test_native_verdict_runs_actual_shell_and_accepts_only_enabled_success_or_disabled_skipped(enabled, result):
    job = _test_workflow_jobs()["kvm-required"]
    (step,) = job["steps"]
    values = {"vars.PALIMPSEST_KVM_ENABLED": enabled, "needs.kvm.result": result}
    environment = {}
    for key, expression in step["env"].items():
        reference = re.fullmatch(r"\$\{\{\s*([\w.-]+)\s*}}", expression)
        assert reference is not None
        environment[key] = values.get(reference.group(1), "")
    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], env=environment, check=False
    )
    assert (completed.returncode == 0) is ((enabled, result) in {("true", "success"), ("false", "skipped")})


def test_ci_test_steps_cannot_be_skipped_or_neutered():
    # A step `if` other than `always()` (e.g. `github.event_name == 'push'`), a `shell` such as
    # `true {0}`, or `continue-on-error` lets a job succeed without running that step. `always()`
    # never skips a step; it is the upload/cleanup form used by the proof jobs.
    for job_id, job in _test_workflow_jobs().items():
        for step in job["steps"]:
            assert "shell" not in step and "continue-on-error" not in step, (job_id, step)
            assert step.get("if", "always()") == "always()", (job_id, step)


# Only explicitly listed GitHub-hosted images may execute repository code.
_HOSTED_RUNNER_LABELS = {"ubuntu-latest", "ubuntu-24.04", "macos-15"}
_NON_HOSTED_ALLOWLIST: dict[str, set[str]] = {}


def _runner_target(runs_on):
    """Return ``(group, labels)`` for the string, list and mapping forms of ``runs-on``."""
    if runs_on is None:
        return None, []
    group, labels = (runs_on.get("group"), runs_on.get("labels", [])) if isinstance(runs_on, dict) else (None, runs_on)
    return group, [labels] if isinstance(labels, str) else list(labels)


def test_ci_no_job_targets_a_non_hosted_runner():
    non_hosted, callers = {}, {}
    for path in sorted(_WORKFLOWS.glob("*.y*ml")):
        for job_id, job in _load_workflow(path)["jobs"].items():
            if "uses" in job:
                callers[f"{path.name}:{job_id}"] = job["uses"]
                continue
            group, labels = _runner_target(job.get("runs-on"))
            if group is not None or not labels or not set(map(str, labels)) <= _HOSTED_RUNNER_LABELS:
                non_hosted.setdefault(path.name, set()).add(job_id)
    assert callers == {}, ("reusable workflow caller found", callers)
    assert non_hosted == _NON_HOSTED_ALLOWLIST
    # Trigger shape remains pinned independently of the job's positive allowlist.
    assert _load_workflow(_TEST_WORKFLOW)[True] == {
        "workflow_call": None,
        "push": {"branches": ["main", "dev"]},
        "pull_request": {"branches": ["main", "dev"]},
    }
    # Release runs only on version tag pushes.
    assert _load_workflow(_WORKFLOWS / "release.yml")[True] == {"push": {"tags": ["[0-9]*", "v*"]}}


# Workflows allowed to use a privileged trigger, by file name. `pull_request_target` runs with
# the base repository's token and secrets even for fork PRs, and `workflow_run` runs with the
# same privileges after a PR-triggered run. With a PR-head checkout or PR artifacts, either
# hands PR code write access on any runner, hosted included. None is allowed today; add one
# only after security review.
_PRIVILEGED_TRIGGERS = {"pull_request_target", "workflow_run"}
_PRIVILEGED_TRIGGER_ALLOWLIST: dict[str, set[str]] = {}


def _workflow_events(workflow):
    """Return the event names of the string, list and mapping forms of ``on``."""
    # PyYAML (YAML 1.1) reads a bare `on:` key as True; a quoted "on" stays a string.
    triggers = workflow.get(True, workflow.get("on"))
    if isinstance(triggers, str):
        return {triggers}
    return set(triggers or ())


def test_ci_no_workflow_uses_a_privileged_pull_request_trigger():
    privileged = {}
    for path in sorted(_WORKFLOWS.glob("*.y*ml")):
        events = _workflow_events(_load_workflow(path)) & _PRIVILEGED_TRIGGERS
        if events:
            privileged[path.name] = events
    assert privileged == _PRIVILEGED_TRIGGER_ALLOWLIST


@pytest.mark.parametrize(
    "lane,required", [(lane, key) for lane, values in lanes.REQUIRED_ENV.items() for key in values]
)
def test_special_lanes_require_explicit_flags(lane, required):
    environment = {key: value or "/fixture" for key, value in lanes.REQUIRED_ENV[lane].items()}
    lanes.require_environment((lane,), environment)
    environment.pop(required)
    with pytest.raises(lanes.LaneError, match=required):
        lanes.require_environment((lane,), environment)


def test_cli_dry_run_displays_command_but_never_executes_or_enables_flags(monkeypatch, capsys):
    monkeypatch.setattr(lanes.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("dry run executed command"))
    before = dict(os.environ)
    assert lanes.main(["run", "native-live", "--dry-run"]) == 0
    assert "test_live_oci_root" in capsys.readouterr().out
    assert dict(os.environ) == before


def test_cli_run_requires_selection_and_special_flags_before_subprocess(monkeypatch, capsys):
    monkeypatch.delenv("PALIMPSEST_REQUIRE_OCI_ROOT_LIBVIRT", raising=False)
    monkeypatch.setattr(lanes.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("missing gate executed command"))
    assert lanes.main(["run"]) == 2
    assert lanes.main(["run", "native-live"]) == 2
    assert "requires explicit" in capsys.readouterr().err


def test_runner_preserves_current_python_and_nonzero_exit(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=3)

    monkeypatch.setattr(lanes.subprocess, "run", run)
    assert lanes.main(["run", "core-cli"]) == 3
    assert calls[0][0][0] == sys.executable
    assert calls[0][1] == {"cwd": lanes.ROOT, "check": False}


@pytest.mark.parametrize("kind", ["empty-shard", "collection-error", "all-skipped", "valid"])
def test_real_pytest_plugin_fails_closed_and_reports_shard_counts(tmp_path, kind):
    path = tmp_path / "test_plugin_probe.py"
    if kind == "collection-error":
        path.write_text("raise RuntimeError('collection failed')\n")
    elif kind == "all-skipped":
        path.write_text("import pytest\n@pytest.mark.skip(reason='unavailable')\ndef test_one(): pass\n")
    else:
        path.write_text("def test_one(): pass\n")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "scripts.test_lanes", str(path)]
    if kind == "empty-shard":
        # Find the exact node ID through real collection; then choose another shard.
        collected = subprocess.run(
            [*command, "--collect-only"], cwd=lanes.ROOT, text=True, capture_output=True, check=True
        )
        key = next(
            line.removeprefix("test-lane-key ")
            for line in collected.stdout.splitlines()
            if line.startswith("test-lane-key ")
        )
        chosen = 2 if int(key[:16], 16) % 2 + 1 == 1 else 1
        command.extend(("--test-lane-shard", f"{chosen}/2"))
    elif kind == "all-skipped":
        command.append("--test-lane-require-executed")
    else:
        command.extend(("--test-lane-shard", "1/1"))
    result = subprocess.run(command, cwd=lanes.ROOT, text=True, capture_output=True, check=False)
    assert result.returncode == (0 if kind == "valid" else 5 if kind in {"empty-shard", "all-skipped"} else 2), (
        result.stdout + result.stderr
    )
    if kind in {"empty-shard", "valid"}:
        assert "Lane shard" in result.stdout and "not a pass count" in result.stdout


def test_collection_key_uses_param_positions_not_random_display_values():
    one = SimpleNamespace(
        parent=SimpleNamespace(nodeid="tests/test_random.py"),
        originalname="test_random",
        name="test_random[uuid-A]",
        callspec=SimpleNamespace(indices={"value": 0}),
    )
    two = SimpleNamespace(
        parent=one.parent,
        originalname=one.originalname,
        name="test_random[uuid-B]",
        callspec=SimpleNamespace(indices={"value": 0}),
    )
    assert lanes.collection_key(one) == lanes.collection_key(two)
    two.callspec.indices["value"] = 1
    assert lanes.collection_key(one) != lanes.collection_key(two)


def test_separate_process_random_uuid_parameters_have_exact_complete_shard_union(tmp_path):
    path = tmp_path / "test_random_probe.py"
    path.write_text(
        "import uuid, pytest\n@pytest.mark.parametrize('value', [str(uuid.uuid4()) for _ in range(24)])\ndef test_random(value): pass\n"
    )
    base = [sys.executable, "-m", "pytest", "-q", "-p", "scripts.test_lanes", str(path), "--collect-only"]

    def collect(extra):
        result = subprocess.run([*base, *extra], cwd=lanes.ROOT, text=True, capture_output=True, check=True)
        return {
            line.removeprefix("test-lane-key ")
            for line in result.stdout.splitlines()
            if line.startswith("test-lane-key ")
        }

    unsharded = collect([])
    groups = [collect(["--test-lane-shard", f"{index}/4"]) for index in range(1, 5)]
    assert len(unsharded) == 24
    assert set.union(*groups) == unsharded
    assert sum(map(len, groups)) == len(unsharded)
    assert all(groups)


def test_duplicate_logical_keys_refuse_collection():
    item = SimpleNamespace(
        parent=SimpleNamespace(nodeid="tests/test_same.py"), originalname="test_same", name="test_same"
    )
    config = SimpleNamespace(getoption=lambda _: "1/2")
    with pytest.raises(lanes.LaneError, match="duplicate stable"):
        lanes.pytest_collection_modifyitems(config, [item, item])
