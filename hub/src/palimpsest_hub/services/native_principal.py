"""Native-only member authority backed by the active SQL profile binding."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text

from palimpsest_hub.auth import (
    _package_member_actions,
    _require_package_member_token,
    validate_package_owner,
)
from palimpsest_hub.config import NativeSQLProfile, Settings
from palimpsest_hub.services import native_state_reads as reads
from palimpsest_hub.services.native_state_evidence import digest

NATIVE_ACTIONS = frozenset(
    {
        "packages:write",
        "packages:inventory",
        "packages:read",
        "packages:manage",
        "packages:manage_own",
        "images:migration_read",
        "images:composition_read",
    }
)

_BINDINGS = text("""
SELECT b.environment_id, b.profile_alias, b.profile_digest, b.manifest_digest
FROM palimpsest_native_bindings b
JOIN palimpsest_native_environments e ON e.environment_id=b.environment_id
WHERE BINARY e.project_id=BINARY :project AND BINARY e.user_id=BINARY :actor
LIMIT 2
""")


async def _read_bindings(settings: Settings, project_id: str, user_id: str):
    async with reads.authority(settings) as connection:
        return (await connection.execute(_BINDINGS, {"project": project_id, "actor": user_id})).all()


async def _bound_identity(settings: Settings, project_id: str, user_id: str) -> tuple[str, str] | None:
    rows = await _read_bindings(settings, project_id, user_id)
    if len(rows) != 1 or rows[0].manifest_digest is None:
        return None
    binding = rows[0]
    profile = settings.palimpsest_hub_native_profiles.get(binding.profile_alias)
    if (
        isinstance(profile, NativeSQLProfile)
        and profile.enabled
        and (profile.project_id, profile.user_id) == (project_id, user_id)
        and profile.environment_id == binding.environment_id
        and profile.manifest_digest == binding.manifest_digest
        and digest(profile.model_dump(mode="json")) == binding.profile_digest
    ):
        return project_id, user_id
    return None


async def get_native_principal(settings: Settings, token_info: dict[str, Any]) -> dict[str, Any]:
    if not settings.palimpsest_hub_native_sql_enabled:
        raise reads.unavailable()
    _require_package_member_token(token_info)
    if token_info.get("target_project_id") is not None or token_info.get("is_package_system_admin"):
        raise HTTPException(403, "Native lifecycle requires the original project scope")
    project_id, user_id = token_info["project_id"], token_info["user_id"]
    identity = None
    if (
        project_id in settings.palimpsest_hub_package_forbidden_project_ids
        and user_id not in settings.palimpsest_hub_package_forbidden_user_ids
    ):
        identity = await _bound_identity(settings, project_id, user_id)
    owner = await asyncio.to_thread(validate_package_owner, user_id, project_id, native_identity=identity)
    actor = _package_member_actions(token_info, owner)
    actions = actor["package_actions"] & NATIVE_ACTIONS
    return actor | {
        "native_profile": True,
        "native_identity": identity,
        "package_actions": actions,
        "can_write": "packages:write" in actions,
    }


def require_native_write(actor: dict[str, Any]) -> dict[str, Any]:
    if "packages:write" not in actor["package_actions"]:
        raise HTTPException(403, "Palimpsest publish authority required")
    return actor
