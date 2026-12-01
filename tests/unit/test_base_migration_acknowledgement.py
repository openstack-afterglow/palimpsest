from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest

from palimpsest_local.base_migration import Entry, check, report_digest
from palimpsest_local.base_migration_acknowledgement import (
    AdmissionChecks,
    CompatibilityAcknowledgement,
    LaunchTarget,
    MigrationBase,
    MigrationImage,
    MigrationPair,
    MigrationReport,
    Outcome,
    Reason,
    decide_migration,
)


def digest(digit):
    return "sha256:" + digit * 64


OLD = MigrationBase("ubuntu", "22.04", "linux/amd64", digest("a"), (digest("1"), digest("2"), digest("1")))
NEW = MigrationBase("ubuntu", "24.04", "linux/amd64", digest("b"), (digest("3"),))
EXISTING = MigrationImage("ubuntu", "22.04", "linux/amd64")
PAIR = MigrationPair(EXISTING, OLD, NEW)
TARGET = LaunchTarget(UUID(int=1), digest("c"), UUID(int=2))
CHECKS = AdmissionChecks(
    authenticated=True,
    authorized=True,
    ownership_valid=True,
    visibility_valid=True,
    integrity_valid=True,
    quota_available=True,
    oci_root_prefix_valid=True,
    recorded_base_matches=True,
    report_verified=True,
)


def report_facts(report, **overrides):
    return replace(
        MigrationReport(
            verdict=report["verdict"],
            digest=report_digest(report),
            inputs_complete=report["inputs_complete"],
            root_admitted=True,
            existing_risk=None,
            new_base_risk=None,
        ),
        **overrides,
    )


CLEAN = report_facts(check({}, {}, []))
CONFLICT = report_facts(check({}, {"opt": Entry("opt", "dir")}, [("app", [Entry("opt", "file", content=digest("4"))])]))
INCOMPLETE = report_facts(check({}, {}, [], complete=False))


def acknowledge(report=CONFLICT, pair=PAIR, action="start", operation_id="request-1", launch_target=TARGET):
    return CompatibilityAcknowledgement(
        acknowledge_compatibility_risk=True,
        report_digest=report.digest,
        old_base_manifest_digest=pair.old_base.manifest_digest,
        new_base_manifest_digest=pair.new_base.manifest_digest,
        action=action,
        operation_id=operation_id,
        launch_target=launch_target if action in ("start", "resume") else None,
    )


def decide(
    report=CONFLICT,
    pair=PAIR,
    checks=CHECKS,
    action="start",
    operation_id="request-1",
    *,
    is_extension=False,
    **options,
):
    return decide_migration(
        report=report,
        pair=pair,
        checks=checks,
        action=action,
        operation_id=operation_id,
        is_extension=is_extension,
        runtime_lane=options.pop("runtime_lane", "amd64-openstack"),
        launch_target=options.pop("launch_target", TARGET if action in ("start", "resume") else None),
        **options,
    )


@pytest.mark.parametrize("action", ["create-combination", "start", "resume"])
@pytest.mark.parametrize("restart_policy", [None, "no", "unless-stopped"])
def test_clean_does_not_require_acknowledgement_and_preserves_restart(action, restart_policy):
    decision = decide(CLEAN, action=action, restart_policy=restart_policy)
    assert decision.outcome is Outcome.ALLOW
    assert decision.reason is Reason.CLEAN
    assert decision.effective_risk == "clean"
    assert decision.restart_policy == restart_policy


@pytest.mark.parametrize("action", ["create-combination", "start", "resume"])
@pytest.mark.parametrize("report", [CONFLICT, INCOMPLETE], ids=["conflict", "incomplete"])
@pytest.mark.parametrize("restart_policy", [None, "no"])
def test_non_clean_requires_dedicated_acknowledgement_and_disables_restart(action, report, restart_policy):
    blocked = decide(report, action=action, restart_policy=restart_policy)
    assert blocked.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert blocked.reason is Reason.ACKNOWLEDGEMENT_REQUIRED
    assert blocked.effective_risk == report.verdict
    assert blocked.restart_policy is None

    admitted = decide(
        report, action=action, acknowledgement=acknowledge(report, action=action), restart_policy=restart_policy
    )
    assert admitted.outcome is Outcome.ALLOW
    assert admitted.reason is Reason.RISK_ACKNOWLEDGED
    assert admitted.effective_risk == report.verdict
    assert admitted.restart_policy == "no"


def test_comparison_unavailable_requires_acknowledgement_even_when_listings_are_complete():
    report = check(
        {"app": Entry("app", "file", content=digest("4"))},
        {"app": Entry("app", "file")},
        [("kept", [Entry("app", "file", content=digest("5"))])],
    )
    assert report["inputs_complete"] is True
    assert report["findings"][0]["code"] == "comparison-unavailable"
    facts = report_facts(report)
    assert decide(facts).outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert decide(facts, acknowledgement=acknowledge(facts)).reason is Reason.RISK_ACKNOWLEDGED


@pytest.mark.parametrize(
    "generic",
    [True, 1, "--force", "--yes", "confirm", {"force": True}, {"yes": True}, {"confirm": True}],
)
def test_generic_confirmation_cannot_acknowledge(generic):
    decision = decide(acknowledgement=generic)
    assert decision.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert decision.reason is Reason.ACKNOWLEDGEMENT_REQUIRED


@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_dedicated_control_must_be_literal_true(value):
    decision = decide(acknowledgement=replace(acknowledge(), acknowledge_compatibility_risk=value))
    assert decision.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert decision.reason is Reason.ACKNOWLEDGEMENT_REQUIRED


@pytest.mark.parametrize(
    "changes",
    [
        {"old_base_manifest_digest": digest("c")},
        {"new_base_manifest_digest": digest("d")},
        {"old_base_manifest_digest": NEW.manifest_digest, "new_base_manifest_digest": OLD.manifest_digest},
        {"action": "create-combination"},
        {"action": "resume"},
        {"operation_id": "request-2"},
    ],
)
def test_acknowledgement_is_bound_to_ordered_pair_and_operation(changes):
    decision = decide(acknowledgement=replace(acknowledge(), **changes))
    assert decision.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert decision.reason is Reason.ACKNOWLEDGEMENT_MISMATCH


@pytest.mark.parametrize("action", ["start", "resume"])
@pytest.mark.parametrize(
    "changes",
    [
        {"publication_id": UUID(int=3)},
        {"manifest_digest": digest("d")},
        {"instance_id": UUID(int=4)},
    ],
)
def test_launch_acknowledgement_cannot_be_reused_for_another_target(action, changes):
    target = replace(TARGET, **changes)
    previous = acknowledge(action=action)
    decision = decide(action=action, launch_target=target, acknowledgement=previous)
    assert (decision.outcome, decision.reason) == (Outcome.REQUIRE_ACKNOWLEDGEMENT, Reason.ACKNOWLEDGEMENT_MISMATCH)
    matching = acknowledge(action=action, launch_target=target)
    assert decide(action=action, launch_target=target, acknowledgement=matching).outcome is Outcome.ALLOW


@pytest.mark.parametrize("report", [CLEAN, CONFLICT], ids=["clean", "conflict"])
@pytest.mark.parametrize("action", ["start", "resume"])
def test_only_start_may_omit_the_instance_pin(action, report):
    target = replace(TARGET, instance_id=None)
    acknowledgement = acknowledge(report, action=action, launch_target=target)
    decision = decide(report, action=action, launch_target=target, acknowledgement=acknowledgement)
    if action == "resume":
        assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.INVALID_LAUNCH_TARGET)
    else:
        assert decision.outcome is Outcome.ALLOW


@pytest.mark.parametrize("action", ["start", "resume"])
@pytest.mark.parametrize(
    "target",
    [
        None,
        replace(TARGET, publication_id=None),
        replace(TARGET, manifest_digest="latest"),
        replace(TARGET, instance_id="instance"),
    ],
)
def test_launch_requires_a_valid_target_pin_even_when_clean(action, target):
    decision = decide(CLEAN, action=action, launch_target=target)
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.INVALID_LAUNCH_TARGET)


def test_acknowledgement_for_report_a_cannot_admit_report_b_on_the_same_pair():
    report_b = replace(CONFLICT, digest=digest("f"))
    ack_a = acknowledge(CONFLICT)
    assert decide(CONFLICT, acknowledgement=ack_a).outcome is Outcome.ALLOW
    decision = decide(report_b, acknowledgement=ack_a)
    assert decision.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert decision.reason is Reason.ACKNOWLEDGEMENT_MISMATCH


@pytest.mark.parametrize("action", ["start", "resume"])
def test_second_operation_requires_new_acknowledgement(action):
    first = acknowledge(action=action, operation_id="first")
    admitted = decide(action=action, operation_id="first", acknowledgement=first)
    assert admitted.outcome is Outcome.ALLOW
    assert decide(action=action, operation_id="first", acknowledgement=first) == admitted

    repeated = decide(action=action, operation_id="second", acknowledgement=first)
    assert repeated.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert repeated.reason is Reason.ACKNOWLEDGEMENT_MISMATCH
    second = acknowledge(action=action, operation_id="second")
    assert decide(action=action, operation_id="second", acknowledgement=second).outcome is Outcome.ALLOW


def test_an_empty_operation_id_cannot_bind_acknowledgement():
    decision = decide(operation_id="", acknowledgement=acknowledge(operation_id=""))
    assert decision.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert decision.reason is Reason.ACKNOWLEDGEMENT_MISMATCH


@pytest.mark.parametrize(
    ("old", "new", "allowed"),
    [
        ("22.04", "22.04", True),
        ("22.04", "24.04", True),
        ("22.04", "26.04", False),
        ("24.04", "22.04", False),
        ("24.04", "24.04", True),
        ("24.04", "26.04", True),
        ("26.04", "22.04", False),
        ("26.04", "24.04", False),
        ("26.04", "26.04", True),
    ],
)
def test_supported_release_matrix(old, new, allowed):
    pair = MigrationPair(replace(EXISTING, os_version=old), replace(OLD, os_version=old), replace(NEW, os_version=new))
    decision = decide(pair=pair, acknowledgement=acknowledge(pair=pair))
    assert (decision.outcome, decision.reason) == (
        (Outcome.ALLOW, Reason.RISK_ACKNOWLEDGED) if allowed else (Outcome.REFUSE, Reason.UNSUPPORTED_RELEASE_STEP)
    )


@pytest.mark.parametrize("side", ["existing_image", "old_base", "new_base"])
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"os_family": "debian"}, Reason.UNSUPPORTED_OS_FAMILY),
        ({"os_version": "20.04"}, Reason.UNSUPPORTED_OS_RELEASE),
        ({"os_version": "24.04.1"}, Reason.UNSUPPORTED_OS_RELEASE),
        ({"platform": "linux/arm64"}, Reason.UNSUPPORTED_ARCHITECTURE),
        ({"platform": "amd64"}, Reason.UNSUPPORTED_ARCHITECTURE),
    ],
)
def test_each_image_must_have_supported_os_and_architecture(side, changes, reason):
    pair = replace(PAIR, **{side: replace(getattr(PAIR, side), **changes)})
    decision = decide(pair=pair, acknowledgement=acknowledge(pair=pair))
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, reason)


@pytest.mark.parametrize(
    ("existing_release", "old_release", "new_release", "allowed"),
    [
        ("24.04", "22.04", "22.04", False),
        ("22.04", "24.04", "26.04", False),
        ("24.04", "22.04", "24.04", True),
    ],
)
def test_existing_image_release_can_neither_downgrade_nor_skip(existing_release, old_release, new_release, allowed):
    pair = MigrationPair(
        replace(EXISTING, os_version=existing_release),
        replace(OLD, os_version=old_release),
        replace(NEW, os_version=new_release),
    )
    decision = decide(pair=pair, acknowledgement=acknowledge(pair=pair))
    assert (decision.outcome, decision.reason) == (
        (Outcome.ALLOW, Reason.RISK_ACKNOWLEDGED) if allowed else (Outcome.REFUSE, Reason.UNSUPPORTED_RELEASE_STEP)
    )


@pytest.mark.parametrize("action", ["start", "resume"])
@pytest.mark.parametrize("lane", [None, "amd64-local", "arm64-vz"])
def test_unsupported_launch_lane_is_refused_even_when_clean(action, lane):
    decision = decide(CLEAN, action=action, runtime_lane=lane)
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.UNSUPPORTED_RUNTIME)


def test_registration_does_not_need_a_launch_lane():
    assert decide(CLEAN, action="create-combination", runtime_lane=None).outcome is Outcome.ALLOW


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"manifest_digest": OLD.manifest_digest}, Reason.SAME_BASE_MANIFEST),
        ({"payload_digests": OLD.payload_digests}, Reason.SAME_BASE_PAYLOADS),
        ({"manifest_digest": "latest"}, Reason.INTEGRITY_FAILED),
        ({"payload_digests": ()}, Reason.INTEGRITY_FAILED),
        ({"payload_digests": ("latest",)}, Reason.INTEGRITY_FAILED),
    ],
)
def test_base_identity_refusals_do_not_depend_on_acknowledgement(changes, reason):
    pair = replace(PAIR, new_base=replace(NEW, **changes))
    decision = decide(pair=pair)
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, reason)
    assert decide(pair=pair, acknowledgement=acknowledge(pair=pair)) == decision


@pytest.mark.parametrize("payloads", [(digest("1"), digest("1"), digest("2")), (digest("1"), digest("2"))])
def test_payload_no_op_compares_order_and_occurrences_not_sets(payloads):
    pair = replace(PAIR, new_base=replace(NEW, payload_digests=payloads))
    assert decide(CLEAN, pair=pair).outcome is Outcome.ALLOW


@pytest.mark.parametrize(
    ("flag", "reason"),
    [
        ("authenticated", Reason.AUTHENTICATION_FAILED),
        ("authorized", Reason.AUTHORIZATION_FAILED),
        ("ownership_valid", Reason.OWNERSHIP_FAILED),
        ("visibility_valid", Reason.VISIBILITY_FAILED),
        ("integrity_valid", Reason.INTEGRITY_FAILED),
        ("quota_available", Reason.QUOTA_FAILED),
        ("oci_root_prefix_valid", Reason.INVALID_OCI_ROOT_PREFIX),
        ("recorded_base_matches", Reason.RECORDED_BASE_MISMATCH),
        ("report_verified", Reason.UNVERIFIED_REPORT),
    ],
)
@pytest.mark.parametrize("value", [False, None, 1])
def test_hard_admission_needs_positive_checks_and_cannot_be_overridden(flag, reason, value):
    checks = replace(CHECKS, **{flag: value})
    decision = decide(checks=checks)
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, reason)
    assert decide(checks=checks, acknowledgement=acknowledge()) == decision
    assert decide(CLEAN, checks=checks) == decision


@pytest.mark.parametrize("root_admitted", [False, None, 1])
def test_unavailable_or_failed_root_admission_is_not_acknowledgeable(root_admitted):
    report = replace(INCOMPLETE, root_admitted=root_admitted)
    decision = decide(report, acknowledgement=acknowledge(report))
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.ROOT_ADMISSION_FAILED)


def test_missing_report_is_not_an_incomplete_report():
    decision = decide(None, acknowledgement=acknowledge(INCOMPLETE))
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.UNVERIFIED_REPORT)


@pytest.mark.parametrize(
    "changes",
    [
        {"digest": ""},
        {"verdict": "unknown"},
        {"inputs_complete": 1},
        {"inputs_complete": False},
        {"verdict": "conflict", "inputs_complete": False},
        {"existing_risk": "unknown"},
        {"new_base_risk": "unknown"},
    ],
)
def test_invalid_or_contradictory_report_cannot_be_acknowledged(changes):
    report = replace(CLEAN, **changes)
    decision = decide(report, acknowledgement=acknowledge(report))
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.INVALID_REPORT)


@pytest.mark.parametrize(
    ("report", "existing_risk", "new_base_risk", "effective"),
    [
        (CLEAN, "conflict", None, "conflict"),
        (CLEAN, None, "conflict", "conflict"),
        (CLEAN, "incomplete", "conflict", "incomplete"),
        (CONFLICT, "clean", "incomplete", "incomplete"),
        (INCOMPLETE, "conflict", "clean", "incomplete"),
    ],
)
def test_remigration_inherits_strictest_risk_from_runtime_ancestors(report, existing_risk, new_base_risk, effective):
    report = replace(report, existing_risk=existing_risk, new_base_risk=new_base_risk)
    blocked = decide(report)
    assert blocked.outcome is Outcome.REQUIRE_ACKNOWLEDGEMENT
    assert blocked.effective_risk == effective
    admitted = decide(report, acknowledgement=acknowledge(report))
    assert admitted.outcome is Outcome.ALLOW
    assert admitted.effective_risk == effective
    assert admitted.restart_policy == "no"


@pytest.mark.parametrize("report", [CONFLICT, INCOMPLETE, replace(CLEAN, existing_risk="conflict")])
def test_creating_an_extension_of_non_clean_lineage_is_refused_even_with_acknowledgement(report):
    action = "create-combination"
    decision = decide(report, action=action, is_extension=True, acknowledgement=acknowledge(report, action=action))
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.NON_CLEAN_EXTENSION)


def test_clean_extension_is_not_blocked_by_the_non_clean_extension_guard():
    assert decide(CLEAN, action="create-combination", is_extension=True).outcome is Outcome.ALLOW


def test_omitting_extension_status_is_rejected():
    action = "create-combination"
    with pytest.raises(TypeError, match="is_extension"):
        decide_migration(
            report=CONFLICT,
            pair=PAIR,
            checks=CHECKS,
            action=action,
            operation_id="request-1",
            acknowledgement=acknowledge(action=action),
        )


@pytest.mark.parametrize("is_extension", [None, 0, 1, "false"])
def test_unknown_extension_status_is_refused_even_with_acknowledgement(is_extension):
    action = "create-combination"
    decision = decide(CONFLICT, action=action, is_extension=is_extension, acknowledgement=acknowledge(action=action))
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.INVALID_EXTENSION_STATUS)


@pytest.mark.parametrize("action", ["create-combination", "start", "resume"])
@pytest.mark.parametrize("settings", [{"restart_policy": "unless-stopped"}, {"automatic_restart_enabled": True}])
def test_automatic_restart_is_refused_even_with_acknowledgement(action, settings):
    report = replace(CLEAN, new_base_risk="incomplete")
    decision = decide(report, action=action, acknowledgement=acknowledge(report, action=action), **settings)
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.AUTOMATIC_RESTART_FORBIDDEN)
    assert decision.restart_policy is None


@pytest.mark.parametrize("settings", [{"restart_policy": "always"}, {"automatic_restart_enabled": 1}])
def test_invalid_restart_policy_is_refused(settings):
    decision = decide(CLEAN, **settings)
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.INVALID_RESTART_POLICY)


def test_unknown_action_cannot_enter_the_gate():
    decision = decide(CLEAN, action="restart")
    assert (decision.outcome, decision.reason) == (Outcome.REFUSE, Reason.UNSUPPORTED_ACTION)
