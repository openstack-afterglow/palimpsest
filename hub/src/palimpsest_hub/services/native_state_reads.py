"""Read native API projections from the canonical SQL ledger only."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from palimpsest_hub.auth import package_target_project_id
from palimpsest_hub.services.native_instances import _digest, _result_projection
from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_SECRETS,
    NativeStateError,
    active_installation,
    connection_scope,
)

_FIELDS = (
    "id, request_id, request_digest, display_name, image_id, manifest_digest, profile, status, server_id, run_id, "
    "error_code, retain_requested, historical, created_at, updated_at, sql_journal_json, created_by"
)
_PROJECT_ROWS = f"SELECT {_FIELDS} FROM palimpsest_native.palimpsest_native_instances WHERE project_id = :project"
_ROWS = _PROJECT_ROWS + " AND created_by = :actor"


def unavailable() -> HTTPException:
    return HTTPException(503, "Native SQL authority unavailable")


@asynccontextmanager
async def authority(settings):
    if not settings.palimpsest_hub_native_sql_enabled:
        raise unavailable()
    try:
        async with connection_scope(NATIVE_SECRETS / "sql/connection.conf", account=NATIVE_API) as connection:
            await active_installation(connection)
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
        "resume_eligible": False,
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


async def list_instances(settings, actor: dict, limit: int) -> list[dict]:
    async with authority(settings) as connection:
        rows = await connection.execute(
            text(_ROWS + " ORDER BY created_at DESC, id DESC LIMIT :limit"),
            {"project": package_target_project_id(actor), "actor": actor["user_id"], "limit": limit},
        )
        return [_project(row) for row in rows]


async def get(settings, actor: dict, identity: str) -> dict:
    async with authority(settings) as connection:
        return _project(await _owned(connection, actor, identity))


def _scope(actor: dict) -> dict:
    return {"project": package_target_project_id(actor), "actor": actor["user_id"]}


async def _owned(connection, actor: dict, identity: str):
    row = (
        await connection.execute(text(_ROWS + " AND id = :identity"), _scope(actor) | {"identity": identity})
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


async def replay_create(settings, actor: dict, request: dict) -> dict:
    async with authority(settings) as connection:
        project = package_target_project_id(actor)
        row = (
            await connection.execute(
                text(_PROJECT_ROWS + " AND request_id = :request"),
                {"project": project, "request": request["request_id"]},
            )
        ).one_or_none()
        if row is not None:
            if row.historical or row.created_by != actor["user_id"] or row.request_digest != _digest(request):
                raise _conflict()
            return _project(row)
        if await _resume_request(connection, project, request["request_id"]) is not None:
            raise _conflict()
    raise unavailable()


async def replay_resume(settings, actor: dict, identity: str, request: dict) -> dict:
    async with authority(settings) as connection:
        row = await _owned(connection, actor, identity)
        if row.historical:
            raise _conflict()
        intent = await _resume_request(connection, package_target_project_id(actor), request["request_id"])
        if intent is not None:
            if intent.instance_id != identity or intent.request_digest != _digest(request):
                raise _conflict()
            return {**_project(row), "resume_request_id": request["request_id"]}
        prior_create = await connection.scalar(
            text(_PROJECT_ROWS + " AND request_id = :request"),
            {"project": package_target_project_id(actor), "request": request["request_id"]},
        )
        if row.status != "retained" or prior_create is not None:
            raise _conflict()
    raise unavailable()


async def observe_delete(settings, actor: dict, identity: str) -> dict:
    async with authority(settings) as connection:
        row = await _owned(connection, actor, identity)
        if row.historical:
            raise _conflict()
        if row.status == "deleted":
            return _project(row)
        if row.status in {"creating", "deleting", "resuming", "held"}:
            raise _conflict()
    raise unavailable()
