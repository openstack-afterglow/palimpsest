"""Read native API projections from the canonical SQL ledger only."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from palimpsest_hub.services.native_instances import _result_projection
from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_SECRETS,
    NativeStateError,
    connection_scope,
    require_sql_authority,
)

_FIELDS = (
    "id, request_id, request_digest, display_name, image_id, manifest_digest, profile, status, server_id, run_id, "
    "error_code, retain_requested, historical, created_at, updated_at, sql_journal_json, created_by"
)
_PROJECT_ROWS = f"SELECT {_FIELDS} FROM palimpsest_native.palimpsest_native_instances WHERE project_id = :project"
_ROWS = _PROJECT_ROWS + " AND created_by = :actor"
_RUNTIME_ROWS = _ROWS.replace(
    " FROM ",
    ", environment_id, preparation_generation, grant_id, profile_digest, protected_command, protected_nonce FROM ",
    1,
)


def unavailable() -> HTTPException:
    return HTTPException(503, "Native SQL authority unavailable")


@asynccontextmanager
async def authority(settings):
    if not settings.palimpsest_hub_native_sql_enabled:
        raise unavailable()
    try:
        async with connection_scope(NATIVE_SECRETS / "sql/connection.conf", account=NATIVE_API) as connection:
            await require_sql_authority(connection, settings, secrets_root=NATIVE_SECRETS)
            yield connection
    except (NativeStateError, SQLAlchemyError, OSError):
        raise unavailable() from None


def _project(row) -> dict:
    try:
        run = json.loads(row.sql_journal_json) if row.sql_journal_json is not None else {}
        if not isinstance(run, dict):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise unavailable() from None
    result = _result_projection(run.get("verified_result"))
    sealed = run.get("run")
    last_resume = sealed.get("last_resume", {"status": "confirmed"}) if isinstance(sealed, dict) else None
    deadline = run.get("allocation_deadline")
    eligible = (
        row.status == "retained"
        and not row.historical
        and bool(row.server_id)
        and isinstance(sealed, dict)
        and sealed.get("status") == "retained"
        and sealed.get("keep") is True
        and sealed.get("enrolled") is True
        and sealed.get("outcome") == "success"
        and not sealed.get("budget_exceeded")
        and isinstance(last_resume, dict)
        and last_resume.get("status") == "confirmed"
        and isinstance(run.get("verified_result"), dict)
        and run["verified_result"].get("success") is True
        and type(deadline) in (float, int)
        and time.time() < deadline
    )
    return {
        "id": row.id,
        "request_id": row.request_id,
        "name": row.display_name,
        "image_id": row.image_id,
        "manifest_digest": row.manifest_digest,
        "profile": row.profile,
        "status": row.status,
        "server_id": row.server_id,
        "run_id": row.run_id,
        "resume_eligible": eligible,
        "restart_policy": "no",
        "error_code": row.error_code,
        "keep": bool(row.retain_requested),
        "command_exit_code": (result.get("command") or {}).get("exit_code"),
        "result": result,
        "allocation_deadline": run.get("allocation_deadline"),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "semantics": "bounded-command-then-idle-pid1; not long-lived readiness or attestation",
    }


async def project_for_actor(row, actor: dict) -> dict:
    response = _project(row)
    if row.historical or row.sql_journal_json is None:
        return response
    journal = json.loads(row.sql_journal_json)
    pins = {
        kind: journal.get(f"{kind}_report") for kind in ("migration", "composition") if journal.get(f"{kind}_report")
    }
    if not pins:
        return response
    from palimpsest_hub.api.hub import _factory_or_503
    from palimpsest_hub.services.published_images import resolve_image

    try:
        current = await resolve_image(_factory_or_503(), row.image_id, actor)
    except (HTTPException, SQLAlchemyError):
        response["resume_eligible"] = False
        return response
    for kind, pin in pins.items():
        report = current.get(kind)
        if (
            current["manifest_digest"] == row.manifest_digest
            and isinstance(report, dict)
            and report.get("report_digest") == pin
        ):
            response[kind] = report
        else:
            response["resume_eligible"] = False
    return response


async def list_instances(settings, actor: dict, limit: int) -> list[dict]:
    async with authority(settings) as connection:
        rows = await connection.execute(
            text(_ROWS + " ORDER BY created_at DESC, id DESC LIMIT :limit"),
            _scope(actor) | {"limit": limit},
        )
        selected = rows.all()
    return [await project_for_actor(row, actor) for row in selected]


async def get(settings, actor: dict, identity: str) -> dict:
    async with authority(settings) as connection:
        row = await _owned(connection, actor, identity)
    return await project_for_actor(row, actor)


def _scope(actor: dict) -> dict:
    if actor.get("target_project_id") is not None or actor.get("is_package_system_admin"):
        raise HTTPException(403, "Native lifecycle requires the original project scope")
    return {"project": actor["project_id"], "actor": actor["user_id"]}


async def _owned(connection, actor: dict, identity: str, *, runtime: bool = False):
    row = (
        await connection.execute(
            text((_RUNTIME_ROWS if runtime else _ROWS) + " AND id = :identity"), _scope(actor) | {"identity": identity}
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Native instance not found")
    return row


async def _resume_request(connection, project: str, request_id: str):
    return (
        await connection.execute(
            text(
                "SELECT instance_id, request_digest FROM palimpsest_native.palimpsest_native_resume_requests "
                "WHERE project_id = :project AND request_id = :request"
            ),
            {"project": project, "request": request_id},
        )
    ).one_or_none()


def _conflict() -> HTTPException:
    return HTTPException(409, "Native request or lifecycle is already sealed; HOLD")
