"""Operator native worker TLS rotation tool: generation naming, grant fitting and config edits."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

TOOL = Path(__file__).parent.parent / "deploy" / "kolla" / "operator" / "native_tls_rotation.py"
HOUR = 3600


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("native_tls_rotation", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


STAGE_VARS = """\
palimpsest_native_sql_enabled: false
palimpsest_native_credentials_generation:
  cpu-native: g20261209t3
palimpsest_native_profiles:
  cpu-native:
    enabled: true
    preparation_generation: p20261213-pkg047
    credentials_generation: g20261209t3
    manifest_digest: "sha256:8e6c"
"""


def test_generation_names_are_unique_per_day(tool):
    day = dt.date(2026, 12, 21)
    assert tool.next_generation(day, set()) == ("g20261221", "p20261221")
    assert tool.next_generation(day, {"g20261221"}) == ("g20261221b", "p20261221b")
    assert tool.next_generation(day, {"g20261221", "p20261221b"}) == ("g20261221c", "p20261221c")


def _base_grant(cleanup_window=HOUR):
    expires = int(time.time()) + 24 * HOUR
    return {
        "grant_id": "native-cpu-02-sql-08",
        "preparation_generation": "p20261214t4",
        "source_package_sha256": "6c7750dd",
        "expires_unix": expires,
        "cleanup_expires_unix": expires + cleanup_window,
        "limits": {"max": 1},
        "recovery": {"runs": {}},
    }


@pytest.mark.parametrize("cleanup_window", [HOUR, 72 * HOUR])
def test_fitted_grant_satisfies_the_hub_leaf_rule(tool, cleanup_window):
    leaf = int(time.time()) + 7 * 24 * HOUR
    grant = tool.fit_grant(_base_grant(cleanup_window), "p20261221", leaf, "native-cpu-02-sql-09")
    assert max(grant["expires_unix"] + 48 * HOUR, grant["cleanup_expires_unix"]) < leaf
    assert grant["expires_unix"] % HOUR == 0
    assert grant["cleanup_expires_unix"] - grant["expires_unix"] == cleanup_window
    assert grant["preparation_generation"] == "p20261221" and grant["grant_id"] == "native-cpu-02-sql-09"
    assert grant["source_package_sha256"] == "6c7750dd" and grant["limits"] == {"max": 1}
    assert "recovery" not in grant


def test_a_leaf_too_short_for_a_grant_is_refused(tool):
    leaf = int(time.time()) + 49 * HOUR
    with pytest.raises(tool.StepError, match="no room"):
        tool.fit_grant(_base_grant(), "p20261221", leaf, "native-cpu-02-sql-09")


def test_next_grant_id_keeps_the_numbering_width(tool):
    assert tool.next_grant_id("native-cpu-02-sql-08") == "native-cpu-02-sql-09"
    assert tool.next_grant_id("native-cpu-02-sql-099") == "native-cpu-02-sql-100"
    with pytest.raises(tool.StepError):
        tool.next_grant_id("native-cpu-02-sql")


def test_generation_switch_touches_only_the_three_generation_lines(tool):
    updated = tool.switch_generation_vars(
        STAGE_VARS, "cpu-native", ("g20261209t3", "p20261213-pkg047"), ("g20261221", "p20261221")
    )
    assert updated == (
        STAGE_VARS.replace("cpu-native: g20261209t3", "cpu-native: g20261221")
        .replace("preparation_generation: p20261213-pkg047", "preparation_generation: p20261221")
        .replace("credentials_generation: g20261209t3", "credentials_generation: g20261221")
    )
    with pytest.raises(tool.StepError):  # the old generation is no longer staged
        tool.switch_generation_vars(updated, "cpu-native", ("g20261209t3", "p20261213-pkg047"), ("g2", "p2"))


def test_native_enable_flag_round_trips(tool):
    enabled = tool.set_native_enabled(STAGE_VARS, True)
    assert "palimpsest_native_sql_enabled: true" in enabled
    assert tool.set_native_enabled(enabled, False) == STAGE_VARS
    with pytest.raises(tool.StepError):
        tool.set_native_enabled("other: 1\n", True)


def _passwords():
    return {
        f"palimpsest_native_{kind}": {"cpu-native": {"g1": f"{kind}-g1"}}
        for kind in ("ca_cert", "ca_key", "worker_ssh_private_key", "ceph_conf", "issuer_keyring")
    }


def test_new_generation_gets_fresh_tls_and_carried_ceph_material(tool):
    passwords = _passwords()
    fragment = {
        f"palimpsest_native_{k}": {"cpu-native": {"g2": f"{k}-g2"}}
        for k in ("ca_cert", "ca_key", "worker_ssh_private_key")
    }
    tool.merge_credentials(passwords, fragment, "cpu-native", "g1", "g2")
    assert passwords["palimpsest_native_ca_key"]["cpu-native"] == {"g1": "ca_key-g1", "g2": "ca_key-g2"}
    assert passwords["palimpsest_native_ceph_conf"]["cpu-native"]["g2"] == "ceph_conf-g1"
    with pytest.raises(tool.StepError, match="already has g2"):
        tool.merge_credentials(passwords, fragment, "cpu-native", "g1", "g2")


def test_barrier_record_matches_the_role_contract(tool):
    record = json.loads(tool.barrier_record(("c3", "c1", "c2"), "ab" * 32, "rotation", 1000))
    assert record == {
        "controllers": ["c1", "c2", "c3"],
        "expires_at": 1000 + 2 * HOUR,
        "issued_at": 1000,
        "legacy_writers_excluded": True,
        "maintenance_barrier": True,
        "no_bound_open_runs_or_effects": True,
        "paired_sql_backup_sha256": "ab" * 32,
        "purpose": "rotation",
    }


def test_admin_image_requires_a_digest_pinned_reference(tool):
    digest = "a" * 64
    text = f"palimpsest_api_image_ref: ghcr.io/o/palimpsest-hub-api@sha256:{digest}\nother: x\n"
    assert tool.image_ref(text) == f"ghcr.io/o/palimpsest-hub-api@sha256:{digest}"
    with pytest.raises(tool.StepError):
        tool.image_ref("palimpsest_api_image_ref: ghcr.io/o/palimpsest-hub-api:0.3.47\n")


def test_alert_when_the_leaf_is_close_to_expiry(tool):
    now = 1_800_000_000
    evidence = {
        "generation": "p1",
        "credential_generation": "g1",
        "state": "ready",
        "drained": True,
        "preparation": {
            "tls_validity": {"leaf_not_after_unix": now + 100 * HOUR, "ca_not_after_unix": now + 600 * HOUR}
        },
    }
    assert tool.evaluate(evidence, now, 72)["alert"] is False
    assert tool.evaluate(evidence, now, 120)["alert"] is True


def test_config_file_rejects_unknown_keys(tool, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"controllers": ["a"], "controller_addresses": ["10.0.0.1"]}))
    cfg = tool.Config.load(str(path))
    assert cfg.controllers == ("a",) and cfg.profile == "cpu-native"
    path.write_text(json.dumps({"controler": ["a"]}))
    with pytest.raises(SystemExit, match="unknown config keys"):
        tool.Config.load(str(path))


NOW = 1_800_000_000


def _prepared(cred, leaf_hours):
    return {
        "credential_generation": cred,
        "preparation_generation": "p" + cred[1:],
        "leaf_not_after_unix": NOW + leaf_hours * HOUR,
    }


@pytest.mark.parametrize(
    ("active_left", "prepared", "expected"),
    [
        # The prepared generation became active in the last window: it is used, not prepared.
        (90, _prepared("g1", 90), ("mint", None)),
        (150, _prepared("g1", 150), ("wait", None)),
        (90, None, ("mint", None)),
        (150, None, ("wait", None)),
        (90, _prepared("g2", 160), ("reuse", None)),
        # An unused generation that aged out is discarded; a new one only once it is needed.
        (90, _prepared("g2", 100), ("mint", "g2")),
        (150, _prepared("g2", 100), ("wait", "g2")),
    ],
)
def test_prepare_mints_only_when_the_next_window_needs_material(tool, active_left, prepared, expected):
    assert tool.plan_prepare("g1", active_left * HOUR, prepared, NOW, 96, 120) == expected


def test_daily_runs_leave_room_to_run_the_window_before_the_alert(tool):
    """Walk daily runs from a fresh 7-day leaf: material exists before the 72-hour alert fires."""
    for offset in range(0, 24, 5):  # the timer runs at any hour relative to the leaf
        leaf = NOW + 168 * HOUR + offset * HOUR
        prepared, minted_at, alerted_at = None, None, None
        for day in range(8):
            now = NOW + day * 24 * HOUR
            action, _ = tool.plan_prepare("g1", leaf - now, prepared, now, 120, 120)
            if action == "mint" and minted_at is None:
                prepared, minted_at = _prepared("g2", 168 + day * 24), now
            if leaf - now < 96 * HOUR:
                alerted_at = now
                break
        grant_expires = leaf - 49 * HOUR
        assert minted_at is not None and minted_at <= alerted_at
        assert grant_expires - alerted_at >= 23 * HOUR
        assert prepared["leaf_not_after_unix"] - leaf >= 48 * HOUR  # the new leaf outlasts the old one


def test_openssl_end_dates_parse_with_padded_days(tool):
    assert tool.openssl_date("Jan  8 10:58:06 2027 GMT") == int(
        dt.datetime(2027, 1, 8, 10, 58, 6, tzinfo=dt.UTC).timestamp()
    )
    assert tool.openssl_date("Dec 21 09:41:18 2026 GMT") == int(
        dt.datetime(2026, 12, 21, 9, 41, 18, tzinfo=dt.UTC).timestamp()
    )


@pytest.mark.parametrize(
    ("grant_left", "failed", "kolla", "ready", "expected"),
    [
        (100, False, False, True, "wait"),
        (48, False, False, True, "rotate"),
        (30, False, True, True, "defer"),  # another kolla-ansible run
        (30, False, False, False, "defer"),  # a native run holds the environment
        (30, True, False, True, "failed"),  # never retry an unattended failure on its own
        (100, True, False, True, "failed"),
    ],
)
def test_auto_rotates_only_inside_the_grant_window_and_never_after_a_failure(
    tool, grant_left, failed, kolla, ready, expected
):
    assert tool.plan_auto(grant_left * HOUR, 48, failed, kolla, ready) == expected


def test_nightly_runs_rotate_before_the_grant_expires(tool):
    """Hourly 18-21 UTC runs reach the 48 h window at least a night before the grant ends, for any grant hour."""
    for grant_hour in range(24):
        grant_expires = 10 * 24 * HOUR + grant_hour * HOUR
        runs = [day * 24 * HOUR + hour * HOUR for day in range(11) for hour in (18, 19, 20, 21)]
        rotations = [t for t in runs if tool.plan_auto(grant_expires - t, 48, False, False, True) == "rotate"]
        assert rotations, grant_hour
        first = rotations[0]
        assert grant_expires - first > 24 * HOUR  # a whole further night of retries remains


def test_window_stops_the_build_worker_before_any_controller_reconfigure(tool, tmp_path, monkeypatch):
    """The first controller reconfigure recreates the Hub API; a build worker still claiming then halts
    (WorkerHalted, 2026-12-17 18:01Z). The window must stop it first, and a failed window must restart it."""
    events: list[str] = []

    class FakeRunner(tool.Runner):
        def run(self, argv, check=True, **kwargs):
            return ""

        def sql(self, query):
            return [("ready", "p-old", "grant-01", "")]

        def admin_json(self, *args):
            return {"credential_generation": "g-old"}

        def ssh_ok(self, address, command):
            return True

        def sudo(self, *args, **kwargs):
            return ""

        def read_root(self, path):
            return STAGE_VARS

        def reconfigure_controllers(self):
            events.append("reconfigure-controllers")

        def reconfigure_build_worker(self):
            events.append("reconfigure-build-worker")

        def build_worker_ssh(self, command):
            events.append("build-worker-stop" if "docker stop" in command else "build-worker-start")
            return "build-worker-stopped"

        def ssh(self, address, command, **kwargs):
            if "docker stop" in command:
                events.append("hub-stop")
                raise tool.StepError("stop the window here")
            return ""

    monkeypatch.setattr(tool, "_exists", lambda runner, path: True)
    runner = FakeRunner(tool.Config(kolla_dir=str(tmp_path)), None)
    args = type("Args", (), {"credential_generation": "g-new", "preparation_generation": "p-new", "dry_run": False})

    assert tool.window(runner, args) == 1
    assert events[:3] == ["build-worker-stop", "reconfigure-controllers", "hub-stop"]
    assert events[-2:] == ["reconfigure-build-worker", "build-worker-start"]
