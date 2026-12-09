"""Explicit native maintenance path; the ordinary Hub bootstrap never calls it."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4

from palimpsest_local.cloud_env import CloudEnvError
from palimpsest_local.native_material import private_bytes
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from palimpsest_hub.native_state_schema import bootstrap_schema, grant_schema_projection, install_copy_probe
from palimpsest_hub.ordinary_copy_drain import observe_copy_drain, require_copy_drain
from palimpsest_hub.services.native_state_activation import activate_enrollment
from palimpsest_hub.services.native_state_admission import install_admission_routines
from palimpsest_hub.services.native_state_binding import bind_manifest, install_bind_manifest_routine, upgrade_binding
from palimpsest_hub.services.native_state_cleanup import authorize_cleanup, install_cleanup_routines
from palimpsest_hub.services.native_state_connection import (
    NATIVE_ADMIN,
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_PROBE_PROTOCOL,
    NativeStateError,
    connection_scope,
    native_engine,
)
from palimpsest_hub.services.native_state_effects import TerminalOutcome, install_transition_routine
from palimpsest_hub.services.native_state_evidence import MountBinding, NativeEvidenceError, ReceiptSpool
from palimpsest_hub.services.native_state_grants import NativeGrantBindingError, grant_command, install_grant_routine
from palimpsest_hub.services.native_state_hold import (
    OPERATOR_USER,
    install_hold_release,
    reconcile_hold,
    release_no_call_hold,
)
from palimpsest_hub.services.native_state_import import (
    _pairs,
    import_enrollment,
    import_sql_history,
    locked_legacy,
    sql_history_inventory,
)
from palimpsest_hub.services.native_state_journal import install_journal_routine
from palimpsest_hub.services.native_state_keys import install_key_routine, rotate_journal_key
from palimpsest_hub.services.native_state_recovery import recovery_digests
from palimpsest_hub.services.native_state_rotation import (
    install_rotation_routines,
    preparation_evidence,
    rotate_preparation,
    upgrade_rotation_routines,
)


def _hold_plan(path: Path, expected_digest: str) -> tuple[TerminalOutcome | None, list[dict], list[dict]]:
    raw = private_bytes(path, maximum=65536)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != expected_digest:
        raise NativeStateError("native HOLD plan does not match the reviewed digest")
    try:
        plan = json.loads(raw, object_pairs_hook=_pairs)
        if (
            not isinstance(plan, dict)
            or plan.keys() != {"schema", "outcome", "effects", "resources"}
            or plan["schema"] != "palimpsest.native-hold-plan.v1"
            or not isinstance(plan["effects"], list)
            or not isinstance(plan["resources"], list)
        ):
            raise ValueError
        outcome = None if plan["outcome"] is None else TerminalOutcome(**plan["outcome"])
    except (TypeError, ValueError):
        raise NativeStateError("native HOLD plan is invalid") from None
    return outcome, plan["effects"], plan["resources"]


def _barrier(barrier_file: Path, probe_file: Path, reviewed_digest: str) -> tuple[str, ...]:
    raw = private_bytes(barrier_file, maximum=16384)
    barrier_digest = hashlib.sha256(raw).hexdigest()
    try:
        barrier = json.loads(raw, object_pairs_hook=_pairs)
        probe = json.loads(private_bytes(probe_file, maximum=16384), object_pairs_hook=_pairs)
        now = int(time.time())
        if (
            reviewed_digest != barrier_digest
            or not isinstance(barrier, dict)
            or not isinstance(probe, dict)
            or set(probe)
            != {"schema", "barrier_sha256", "controllers", "observed_unix", "api_stopped", "native_disabled"}
            or probe["schema"] != "palimpsest.native-drain-probe.v1"
            or probe["barrier_sha256"] != barrier_digest
            or probe["api_stopped"] is not True
            or probe["native_disabled"] is not True
            or barrier["legacy_writers_excluded"] is not True
            or barrier["maintenance_barrier"] is not True
            or type(barrier["expires_at"]) is not int
            or type(probe["observed_unix"]) is not int
            or not 0 <= now - probe["observed_unix"] <= 300
            or now >= barrier["expires_at"]
        ):
            raise ValueError
        controllers = barrier["controllers"]
        if (
            not isinstance(controllers, list)
            or len(controllers) != 3
            or any(not isinstance(item, str) or not item or len(item) > 128 for item in controllers)
            or controllers != sorted(set(controllers))
            or controllers != probe["controllers"]
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise NativeStateError(
            "native offline operation requires current proof of all three stopped API controllers"
        ) from None
    return tuple(controllers)


async def _check_connected_writers(connection, ordinary_user: str) -> None:
    if ordinary_user in {"", NATIVE_API, NATIVE_ADMIN}:
        raise NativeStateError("native offline operation requires the exact distinct ordinary Hub login")
    visible = await connection.scalar(
        text(
            "SELECT 1 FROM information_schema.USER_PRIVILEGES "
            "WHERE PRIVILEGE_TYPE = 'PROCESS' "
            "AND REPLACE(GRANTEE, CHAR(39), '') = CURRENT_USER() LIMIT 1"
        )
    )
    if visible != 1:
        raise NativeStateError("native offline operation cannot prove writer connection visibility")
    connected = await connection.scalar(
        text("SELECT 1 FROM information_schema.PROCESSLIST WHERE USER IN (:ordinary, :native) LIMIT 1"),
        {"ordinary": ordinary_user, "native": NATIVE_API},
    )
    if connected == 1:
        raise NativeStateError("ordinary or native API database sessions remain connected; keep the barrier closed")


def _reviewed_json(path: Path, expected_digest: str) -> dict:
    raw = private_bytes(path, maximum=65536)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != expected_digest:
        raise NativeStateError("native reviewed document does not match its reviewed digest")
    value = json.loads(raw, object_pairs_hook=_pairs)
    if not isinstance(value, dict):
        raise NativeStateError("native reviewed document must be one JSON object")
    return value


async def run(args) -> dict:
    try:
        if args.native_admin_operation == "inventory":
            with locked_legacy(args.directory) as snapshot:
                return snapshot.inventory()
        if args.native_admin_operation == "schema":
            if args.native_schema_operation == "observe-copy-drain":
                return observe_copy_drain(args)
            copy_probe = args.native_schema_operation == "install-copy-probe"
            if copy_probe:
                endpoint, isolated, expires = require_copy_drain(args)
            else:
                _barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
            options = {"expected_endpoint": endpoint} if copy_probe else {}
            async with connection_scope(args.connection_file, account=None, **options) as ddl:
                await _check_connected_writers(ddl, args.ordinary_user)
                if copy_probe:
                    if await ddl.scalar(text("SELECT DATABASE()")) != args.ordinary_database:
                        raise NativeStateError("ordinary copy probe requires a DDL connection to the reviewed database")
                    if time.time() >= expires:
                        raise NativeStateError("ordinary copy drain proof expired during SQL preflight")
                    await install_copy_probe(
                        ddl,
                        args.ordinary_database,
                        destination_only=isolated,
                        reviewed_writer=(*endpoint, args.ordinary_user),
                    )
                    scope = "destination-only" if isolated else "source-and-destination"
                    return {"database": args.ordinary_database, "probe": NATIVE_PROBE_PROTOCOL, "scope": scope}
                if args.native_schema_operation == "upgrade-binding":
                    result = await upgrade_binding(
                        ddl,
                        args.ordinary_database,
                        qualification_path=args.qualification_file,
                        expected_digest=args.qualification_sha256,
                    )
                    await install_bind_manifest_routine(ddl, args.ordinary_database)
                    await install_rotation_routines(ddl)
                    return result
                if args.native_schema_operation == "upgrade-rotation":
                    return await upgrade_rotation_routines(ddl)
                identity = await bootstrap_schema(ddl, general_database=args.ordinary_database)
                await grant_schema_projection(ddl)
                await install_copy_probe(ddl, args.ordinary_database)
                await install_grant_routine(ddl)
                await install_transition_routine(ddl)
                await install_hold_release(ddl)
                await install_journal_routine(ddl)
                await install_key_routine(ddl)
                await install_cleanup_routines(ddl)
                await install_admission_routines(ddl, args.ordinary_database)
                await install_bind_manifest_routine(ddl, args.ordinary_database)
                await install_rotation_routines(ddl)
            return {"installation_id": identity, "custody_mode": "offline"}
        if args.native_admin_operation == "import":
            if bool(args.import_id) != bool(args.history_sha256):
                raise NativeStateError("historical import requires both the receipt ID and reviewed history digest")
            _barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
            async with connection_scope(args.connection_file, account=None) as conn:
                await _check_connected_writers(conn, args.ordinary_user)
                if args.import_id is None:
                    return await sql_history_inventory(conn, args.ordinary_database)
                return await import_sql_history(
                    conn, args.ordinary_database, import_id=args.import_id, expected_digest=args.history_sha256
                )
        if args.native_admin_operation == "enroll":
            _barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
            async with connection_scope(args.connection_file, account=None) as conn:
                await _check_connected_writers(conn, args.ordinary_user)
                return await import_enrollment(
                    conn,
                    args.ordinary_database,
                    directory=args.directory,
                    enrollment_path=args.enrollment_file,
                    expected_digest=args.enrollment_sha256,
                    environment_id=args.environment_id,
                    import_id=args.import_id,
                )
        if args.native_admin_operation == "activate":
            controllers = _barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
            async with connection_scope(args.connection_file, account=None) as conn:
                await _check_connected_writers(conn, args.ordinary_user)
                return await activate_enrollment(
                    conn,
                    args.ordinary_database,
                    qualification_path=args.qualification_file,
                    expected_digest=args.qualification_sha256,
                    receipt_id=args.receipt_id,
                    controllers=controllers,
                )
        if args.native_admin_operation == "rotate-journal-key":
            _barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
            async with connection_scope(args.inspector_connection_file, account=None) as conn:
                await _check_connected_writers(conn, args.ordinary_user)
            engine = native_engine(args.connection_file, account=None)
            try:
                if engine.url.database != NATIVE_DATABASE or OPERATOR_USER.fullmatch(engine.url.username or "") is None:
                    raise NativeStateError("journal rotation requires a named native operator login")
                receipt = await rotate_journal_key(
                    engine,
                    installation=args.installation_id,
                    expected_epoch=args.expected_epoch,
                    key_id=args.key_id,
                    receipt_id=args.receipt_id,
                )
                return {"receipt_digest": receipt}
            finally:
                await engine.dispose()
        if args.native_admin_operation == "preparation-evidence":
            engine = native_engine(args.connection_file, account=NATIVE_ADMIN)
            try:
                return await preparation_evidence(engine, args.environment_id)
            finally:
                await engine.dispose()
        if args.native_admin_operation in {"rotate-preparation", "bind-manifest"}:
            _barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
            async with connection_scope(args.inspector_connection_file, account=None) as conn:
                await _check_connected_writers(conn, args.ordinary_user)
            engine = native_engine(args.connection_file, account=None)
            try:
                if engine.url.database != NATIVE_DATABASE or OPERATOR_USER.fullmatch(engine.url.username or "") is None:
                    raise NativeStateError("native preparation and manifest binding require a named operator login")
                async with engine.connect() as conn:
                    if args.native_admin_operation == "bind-manifest":
                        return await bind_manifest(
                            conn,
                            args.ordinary_database,
                            environment_id=args.environment_id,
                            image_id=args.image_id,
                            receipt_id=args.receipt_id,
                            profile_document=_reviewed_json(args.profile_file, args.profile_sha256),
                            old_profile_document=_reviewed_json(args.old_profile_file, args.old_profile_sha256),
                        )
                    async with conn.begin():
                        return await rotate_preparation(
                            conn,
                            rotation_path=args.rotation_file,
                            expected_digest=args.rotation_sha256,
                            receipt_id=args.receipt_id,
                            new_profile_path=args.new_profile_file,
                        )
            finally:
                await engine.dispose()
        if args.native_admin_operation == "recovery-digests":
            engine = native_engine(args.connection_file, account=NATIVE_ADMIN)
            try:
                return await recovery_digests(engine, args.environment_id)
            finally:
                await engine.dispose()
        if args.native_admin_operation in {"release-no-call-hold", "reconcile-hold", "authorize-held-cleanup"}:
            engine = native_engine(args.connection_file, account=None)
            try:
                if engine.url.database != NATIVE_DATABASE or OPERATOR_USER.fullmatch(engine.url.username or "") is None:
                    raise NativeStateError("HOLD release requires a named native operator login")
                if args.native_admin_operation == "authorize-held-cleanup":
                    outcome, _, resources = _hold_plan(args.plan_file, args.plan_sha256)
                    if outcome is not None:
                        raise NativeStateError("cleanup authorization plan cannot carry a terminal outcome")
                    receipt = await authorize_cleanup(
                        engine,
                        args.environment_id,
                        args.operation_id,
                        args.fence,
                        args.review_receipt,
                        args.receipt_id,
                        args.grant_id,
                        args.grant_digest,
                        resources,
                        worker_effects={
                            action: value
                            for action, value in (
                                ("enrollment-revoke", args.enrollment_review_evidence),
                                ("carrier-remove", args.carrier_review_evidence),
                            )
                            if value is not None
                        },
                    )
                    return {"receipt_digest": receipt}
                identity = (
                    engine,
                    args.environment_id,
                    args.operation_id,
                    args.fence,
                    args.receipt_id,
                    args.process_evidence,
                    args.review_evidence,
                )
                if args.native_admin_operation == "release-no-call-hold":
                    receipt = await release_no_call_hold(*identity)
                else:
                    outcome, effects, resources = _hold_plan(args.plan_file, args.plan_sha256)
                    if bool(args.spool_directory) != bool(args.spool_mount_file):
                        raise NativeStateError("specify both the reviewed spool directory and mount binding")
                    spool = (
                        ReceiptSpool(args.spool_directory, MountBinding.load(args.spool_mount_file))
                        if args.spool_directory is not None
                        else None
                    )
                    receipt = await reconcile_hold(*identity, effects, outcome, resources=resources, spool=spool)
            finally:
                await engine.dispose()
            return {"receipt_digest": receipt}
        approval = None
        if args.native_grant_operation == "register":
            approval = json.loads(private_bytes(args.grant_file, maximum=32768), object_pairs_hook=_pairs)
            if not isinstance(approval, dict) or approval.get("grant_id") != args.grant_id:
                raise NativeStateError("native grant file does not match the requested ID")
        engine = native_engine(args.connection_file, account=NATIVE_ADMIN)
        try:
            receipt = await grant_command(
                engine, args.native_grant_operation, args.environment_id, args.grant_id, str(uuid4()), approval
            )
        finally:
            await engine.dispose()
        return {"receipt_digest": receipt}
    except NativeGrantBindingError as exc:
        # Only allowlisted SQL refusal texts (limiting certificate, binding scope) reach the operator.
        raise CloudEnvError(str(exc)) from None
    except (CloudEnvError, NativeEvidenceError, NativeStateError, OSError, SQLAlchemyError, ValueError, RecursionError):
        raise CloudEnvError(
            "native offline operation refused or unconfirmed; leave native disabled and reconcile evidence"
        ) from None
