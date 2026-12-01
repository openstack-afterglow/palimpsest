"""Dual authorization for one Hub-triggered GitHub read or pinned build.

Contents:read only permits GitHub's implicit read-only Metadata permission.
No other permission is accepted.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Protocol

GITHUB_PROVIDER = "github"
GITHUB_APP_USER_TOKEN = "github-app-user-to-server"
CONTENTS_READ_ONLY = frozenset({"contents:read"})
_CONTENTS_AND_METADATA_READ_ONLY = CONTENTS_READ_ONLY | {"metadata:read"}
_MAX_TOKEN_LIFETIME = timedelta(hours=8)
# Managed-user owners can contain an interior underscore (handle_shortcode).
# Keep alphanumeric edges and the 1–39 character owner limit.
_REPOSITORY_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?)/([A-Za-z0-9_.-]{1,100})"
)
_COMMIT_SHA = re.compile(r"[0-9a-fA-F]{40}")


@dataclass(frozen=True, slots=True)
class ProviderToken:
    """Internal credential with trusted issuance metadata; never serialize it to an API."""

    value: str = field(repr=False)
    kind: str
    permissions: frozenset[str]
    expires_at: datetime


class EncryptedTokenStore(Protocol):
    """Hub-internal storage: encrypt at rest and key by exact Hub user and provider."""

    async def get(self, *, user_id: str, provider: str) -> ProviderToken | None:
        """Read only this user's credential for this provider; honor cancellation."""
        ...

    async def put(self, *, user_id: str, provider: str, token: ProviderToken) -> None:
        """Store the encrypted credential for this user and provider."""
        ...

    async def delete(self, *, user_id: str, provider: str) -> None:
        """Delete this credential on revocation; an already absent credential is fine."""
        ...


class ProviderAccess(Enum):
    ALLOW = "allow"
    DENY = "deny"
    UNKNOWN = "unknown"


class ProviderClient(Protocol):
    async def check_commit_read(self, *, owner: str, repo: str, commit_sha: str, token: str) -> ProviderAccess:
        """Check current user and commit access in this exact repository, without a cached verdict.

        Honor cancellation. Do not follow repository redirects, use another token or
        retry anonymously. A commit lookup that does not prove access in this repository
        is not an allow. Never log or include the token in the result.
        """
        ...


def _valid_expiry(token: ProviderToken, now: datetime, max_lifetime: timedelta) -> bool:
    if now.utcoffset() is None or token.expires_at.utcoffset() is None:
        return False
    remaining = token.expires_at.astimezone(UTC) - now.astimezone(UTC)
    return timedelta(0) < remaining <= min(max_lifetime, _MAX_TOKEN_LIFETIME)


def repository_parts(repo_url: str) -> tuple[str, str] | None:
    match = _REPOSITORY_URL.fullmatch(repo_url)
    if match is None:
        return None
    owner, repo = match.groups()
    if repo in {".", ".."} or repo.lower().endswith(".git"):
        return None
    return owner, repo


async def authorize_git_read(
    *,
    hub_can_build: bool,
    user_id: str,
    repo_url: str,
    commit_sha: str,
    token_store: EncryptedTokenStore,
    provider_client: ProviderClient,
    provider_timeout: float,
    clock: Callable[[], datetime],
    max_token_lifetime: timedelta = _MAX_TOKEN_LIFETIME,
) -> bool:
    """Use a shared I/O timeout in seconds and an expiry cap that callers may only lower."""
    if not isinstance(commit_sha, str) or not _COMMIT_SHA.fullmatch(commit_sha):
        return False

    async def check(owner: str, repo: str, token: ProviderToken) -> bool:
        return (
            await provider_client.check_commit_read(
                owner=owner, repo=repo, commit_sha=commit_sha.lower(), token=token.value
            )
            is ProviderAccess.ALLOW
        )

    return (
        await authorized_git_token(
            hub_can_build=hub_can_build,
            user_id=user_id,
            repo_url=repo_url,
            token_store=token_store,
            check=check,
            provider_timeout=provider_timeout,
            clock=clock,
            max_token_lifetime=max_token_lifetime,
        )
        is not None
    )


async def authorized_git_token(
    *,
    hub_can_build: bool,
    user_id: str,
    repo_url: str,
    token_store: EncryptedTokenStore,
    check: Callable[[str, str, ProviderToken], Awaitable[bool]],
    provider_timeout: float,
    clock: Callable[[], datetime],
    max_token_lifetime: timedelta = _MAX_TOKEN_LIFETIME,
) -> ProviderToken | None:
    """Return only the exact short-lived token that passed both current checks."""
    if hub_can_build is not True or not isinstance(user_id, str) or not user_id.strip():
        return None
    parts = repository_parts(repo_url) if isinstance(repo_url, str) else None
    if parts is None:
        return None

    try:
        if not math.isfinite(provider_timeout) or provider_timeout <= 0:
            return None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + provider_timeout
        async with asyncio.timeout_at(deadline):
            token = await token_store.get(user_id=user_id, provider=GITHUB_PROVIDER)
            if (
                not isinstance(token, ProviderToken)
                or token.kind != GITHUB_APP_USER_TOKEN
                or token.permissions not in (CONTENTS_READ_ONLY, _CONTENTS_AND_METADATA_READ_ONLY)
                or not isinstance(token.value, str)
                or not token.value.strip()
                or not _valid_expiry(token, clock(), max_token_lifetime)
                or loop.time() >= deadline
            ):
                return None
            allowed = await check(*parts, token)
        if allowed is True and _valid_expiry(token, clock(), max_token_lifetime) and loop.time() < deadline:
            return token
    except Exception:
        # Dependency failures may contain sensitive data, so expose only denial.
        return None
    return None
