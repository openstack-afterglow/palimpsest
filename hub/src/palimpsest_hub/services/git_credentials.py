"""Short-lived GitHub user credentials bound to one exact Hub identity and App."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from math import ceil
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.exc import IntegrityError

from palimpsest_hub.git_models import GitCredential
from palimpsest_hub.services.git_provider_auth import ProviderToken
from palimpsest_hub.services.github_provider import GitHubProvider, PendingAuthorization, ProviderError
from palimpsest_hub.services.worker_leases import sql_mutex


class CredentialConflict(RuntimeError):
    """The database already holds a credential for a colliding identity."""


class SqlGitCredentials:
    def __init__(self, factory, key: bytes, app_id: int):
        self._factory = factory
        self._cipher = AESGCM(key)
        self._app_id = app_id

    def _aad(self, user_id: str, provider: str, kind: str) -> bytes:
        return json.dumps(["palimpsest.git.v1", self._app_id, user_id, provider, kind]).encode()

    def _seal(self, row: GitCredential, kind: str, value: dict) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._cipher.encrypt(
            nonce, json.dumps(value).encode(), self._aad(row.user_id, row.provider, kind)
        )

    def _open(self, row: GitCredential, kind: str) -> dict | None:
        value = getattr(row, kind)
        if value is None:
            return None
        try:
            return json.loads(self._cipher.decrypt(value[:12], value[12:], self._aad(row.user_id, row.provider, kind)))
        except (InvalidTag, ValueError):
            return None

    async def _get(self, session, user_id: str, provider: str) -> GitCredential | None:
        row = await session.get(GitCredential, (user_id, provider))
        return row if row is not None and (row.user_id, row.provider) == (user_id, provider) else None

    @asynccontextmanager
    async def _locked(self, user_id: str, provider: str, *, create: bool = False):
        identity = hashlib.sha256(f"{provider}:{user_id}".encode()).hexdigest()[:32]
        async with sql_mutex(self._factory, f"build-api:git-credential:{identity}") as session:
            row = await self._get(session, user_id, provider)
            if row is None and create:
                row = GitCredential(user_id=user_id, provider=provider)
                session.add(row)
                try:
                    await session.flush()
                except IntegrityError:
                    raise CredentialConflict() from None
            yield session, row
            await session.commit()

    async def get(self, *, user_id: str, provider: str) -> ProviderToken | None:
        async with self._factory() as session:
            row = await self._get(session, user_id, provider)
            payload = self._open(row, "token") if row is not None else None
        if payload is None:
            return None
        return ProviderToken(
            payload["value"],
            payload["kind"],
            frozenset(payload["permissions"]),
            datetime.fromisoformat(payload["expires_at"]),
        )

    def _set_token(self, row: GitCredential, token: ProviderToken) -> None:
        row.token = self._seal(
            row,
            "token",
            {
                "value": token.value,
                "kind": token.kind,
                "permissions": sorted(token.permissions),
                "expires_at": token.expires_at.isoformat(),
            },
        )

    async def put(self, *, user_id: str, provider: str, token: ProviderToken) -> None:
        async with self._locked(user_id, provider, create=True) as (_, row):
            self._set_token(row, token)

    async def delete(self, *, user_id: str, provider: str) -> None:
        async with self._locked(user_id, provider) as (session, row):
            if row is not None:
                await session.delete(row)

    async def start_device(self, user_id: str, provider: str, client: GitHubProvider) -> dict:
        async with self._locked(user_id, provider, create=True) as (_, row):
            challenge = await client.start_device()
            now = datetime.now(UTC)
            request_id = str(uuid4())
            row.device = self._seal(
                row,
                "device",
                {
                    "request_id": request_id,
                    "device_code": challenge.device_code,
                    "expires_at": (now + timedelta(seconds=challenge.expires_in)).isoformat(),
                    "poll_after": (now + timedelta(seconds=challenge.interval)).isoformat(),
                    "interval": challenge.interval,
                },
            )
        return {
            "request_id": request_id,
            "user_code": challenge.user_code,
            "interval": challenge.interval,
            "expires_in": challenge.expires_in,
        }

    async def poll_device(self, user_id: str, provider: str, client: GitHubProvider, request_id: str) -> dict:
        async with self._locked(user_id, provider) as (_, row):
            pending = self._open(row, "device") if row is not None else None
            if pending is None or pending["request_id"] != request_id:
                return {"status": "unavailable"}
            now = datetime.now(UTC)
            if now >= datetime.fromisoformat(pending["expires_at"]):
                row.device = None
                return {"status": "unavailable"}
            wait = datetime.fromisoformat(pending["poll_after"]) - now
            if wait > timedelta(0):
                return {"status": "pending", "interval": ceil(wait.total_seconds())}
            try:
                result = await client.poll_device(pending["device_code"], now)
            except ProviderError:
                row.device = None
                return {"status": "unavailable"}
            if isinstance(result, PendingAuthorization):
                interval = pending["interval"] + (5 if result.slow_down else 0)
                pending["interval"] = interval
                pending["poll_after"] = (datetime.now(UTC) + timedelta(seconds=interval)).isoformat()
                row.device = self._seal(row, "device", pending)
                return {"status": "pending", "interval": interval}
            self._set_token(row, result)
            row.device = None
            return {"status": "connected", "expires_at": result.expires_at.isoformat()}
