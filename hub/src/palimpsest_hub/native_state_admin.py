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
from palimpsest_hub.services.native_state_connection import (
    NATIVE_ADMIN,
    NATIVE_API,
    NATIVE_DATABASE,
    NativeStateError,
    connection_scope,
    native_engine,
)
from palimpsest_hub.services.native_state_effects import install_transition_routine
from palimpsest_hub.services.native_state_grants import grant_command, install_grant_routine
from palimpsest_hub.services.native_state_hold import OPERATOR_USER, install_hold_release, release_no_call_hold
from palimpsest_hub.services.native_state_import import _pairs, import_sql_history, locked_legacy, sql_history_inventory


def _barrier(barrier_file: Path, probe_file: Path, reviewed_digest: str) -> None:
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


async def run(args) -> dict:
    try:
        if args.native_admin_operation == "inventory":
            with locked_legacy(args.directory) as snapshot:
                return snapshot.inventory()
        if args.native_admin_operation == "schema":
            _barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
            async with connection_scope(args.connection_file, account=None) as ddl:
                await _check_connected_writers(ddl, args.ordinary_user)
                identity = await bootstrap_schema(ddl, general_database=args.ordinary_database)
                await grant_schema_projection(ddl)
                await install_copy_probe(ddl, args.ordinary_database)
                await install_grant_routine(ddl)
                await install_transition_routine(ddl)
                await install_hold_release(ddl)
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
        if args.native_admin_operation == "release-no-call-hold":
            engine = native_engine(args.connection_file, account=None)
            try:
                if engine.url.database != NATIVE_DATABASE or OPERATOR_USER.fullmatch(engine.url.username or "") is None:
                    raise NativeStateError("HOLD release requires a named native operator login")
                receipt = await release_no_call_hold(
                    engine,
                    args.environment_id,
                    args.operation_id,
                    args.fence,
                    args.receipt_id,
                    args.process_evidence,
                    args.review_evidence,
                )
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
    except (CloudEnvError, NativeStateError, OSError, SQLAlchemyError, ValueError, RecursionError):
        raise CloudEnvError(
            "native offline operation refused or unconfirmed; leave native disabled and reconcile evidence"
        ) from None
