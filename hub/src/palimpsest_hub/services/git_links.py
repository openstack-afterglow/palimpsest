"""Project-scoped repository links. GitHub retains Git write, clone and recovery authority."""

from __future__ import annotations

import re
from collections import OrderedDict
from datetime import UTC, datetime
from functools import lru_cache
from hashlib import sha256
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from palimpsest_hub.api.hub import _factory_or_503
from palimpsest_hub.auth import package_target_project_id
from palimpsest_hub.config import get_settings
from palimpsest_hub.git_models import GitLink
from palimpsest_hub.models import exact_identity
from palimpsest_hub.services.git_credentials import SqlGitCredentials
from palimpsest_hub.services.git_provider_auth import (
    ProviderAccess,
    ProviderToken,
    authorized_git_token,
    repository_parts,
)
from palimpsest_hub.services.github_provider import GitHubAppProvider
from palimpsest_hub.services.worker_leases import sql_mutex

_VERDICT_TTL = 30
_VERDICT_LIMIT = 1024
_revision_verdicts: OrderedDict[tuple[str, str, str, int, str, bytes, datetime], tuple[float, bool]] = OrderedDict()


@lru_cache(maxsize=1)
def github_provider(client_id: str, app_id: int):
    return GitHubAppProvider(client_id, app_id)


def services():
    settings = get_settings()
    client_id = settings.palimpsest_hub_github_client_id
    app_id = settings.palimpsest_hub_github_app_id
    secret = settings.palimpsest_hub_git_secret_key.get_secret_value()
    if (
        not app_id
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", client_id)
        or not re.fullmatch(r"[A-Fa-f0-9]{64}", secret)
    ):
        raise HTTPException(status_code=503, detail="linked GitHub repositories are not configured")
    return SqlGitCredentials(_factory_or_503(), bytes.fromhex(secret), app_id), github_provider(client_id, app_id)


def canonical_repository(url: str) -> str:
    parts = repository_parts(url)
    if parts is None:
        raise HTTPException(status_code=422, detail="use https://github.com/OWNER/REPOSITORY without a suffix")
    return f"https://github.com/{parts[0].lower()}/{parts[1].lower()}"


def project_mutex(project: str) -> str:
    return "build-api:image:project:" + project


async def find_link(session, project: str, url: str) -> GitLink | None:
    return await session.scalar(
        select(GitLink).where(exact_identity(GitLink.project_id, project), GitLink.repo_url == url)
    )


def describe(link: GitLink) -> dict:
    return {"id": link.id, "repo_url": link.repo_url, "clone_url": link.repo_url + ".git"}


async def authorize(
    actor: dict, url: str, *, link: GitLink | None = None, revision: str | None = None, cache_verdict: bool = False
):
    credentials, provider = services()
    repository = None

    async def check(owner, repo, token: ProviderToken):
        nonlocal repository
        key = None
        if cache_verdict and link is not None and revision is not None:
            key = (
                actor["user_id"],
                link.project_id,
                link.id,
                link.repository_id,
                revision,
                sha256(token.value.encode()).digest(),
                token.expires_at,
            )
            cached = _revision_verdicts.get(key)
            if cached is not None:
                expires, allowed = cached
                if monotonic() < expires:
                    _revision_verdicts.move_to_end(key)
                    return allowed
                del _revision_verdicts[key]

        repository = await provider.repository(owner, repo, token.value)
        if repository is None or repository.full_name != f"{owner}/{repo}":
            verdict = ProviderAccess.DENY
        elif link is None:
            # Only the GitHub account that owns the repository may register it.
            return repository.owner_id == await provider.user_id(token.value)
        elif repository.id != link.repository_id:
            verdict = ProviderAccess.DENY
        elif revision is None:
            return True
        else:
            verdict = await provider.check_commit_read(owner=owner, repo=repo, commit_sha=revision, token=token.value)
        allowed = verdict is ProviderAccess.ALLOW
        if key is not None and verdict is not ProviderAccess.UNKNOWN:
            ttl = min(_VERDICT_TTL, (token.expires_at - datetime.now(UTC)).total_seconds())
            if ttl > 0:
                _revision_verdicts[key] = monotonic() + ttl, allowed
                _revision_verdicts.move_to_end(key)
                if len(_revision_verdicts) > _VERDICT_LIMIT:
                    _revision_verdicts.popitem(last=False)
        return allowed

    token = await authorized_git_token(
        hub_can_build="packages:write" in actor.get("package_actions", ()),
        user_id=actor["user_id"],
        repo_url=url,
        token_store=credentials,
        provider_timeout=10,
        clock=lambda: datetime.now(UTC),
        check=check,
    )
    if token is None:
        raise HTTPException(status_code=403, detail="GitHub repository access was not proved")
    return repository, token


async def register(actor: dict, url: str) -> dict:
    url = canonical_repository(url)
    repository, _ = await authorize(actor, url)
    project = package_target_project_id(actor)
    async with sql_mutex(_factory_or_503(), project_mutex(project)) as session:
        link = await find_link(session, project, url)
        if link is None:
            link = GitLink(
                id=str(uuid4()),
                project_id=project,
                created_by=actor["user_id"],
                repo_url=url,
                repository_id=repository.id,
            )
            session.add(link)
        elif link.repository_id != repository.id or link.created_by != actor["user_id"]:
            raise HTTPException(status_code=409, detail="repository link is already registered")
        await session.commit()
        return describe(link)


async def linked_source(
    actor: dict, url: str, *, revision: str | None = None, provenance_repository_id: int | None = None
):
    url = canonical_repository(url)
    async with _factory_or_503()() as session:
        link = await find_link(session, package_target_project_id(actor), url)
    if link is None or (provenance_repository_id is not None and link.repository_id != provenance_repository_id):
        raise HTTPException(status_code=404, detail="GitHub repository link not found")
    _, token = await authorize(
        actor, url, link=link, revision=revision, cache_verdict=provenance_repository_id is not None
    )
    return link, token


async def unlink(actor: dict, link_id: str) -> None:
    project = package_target_project_id(actor)
    async with sql_mutex(_factory_or_503(), project_mutex(project)) as session:
        link = await session.get(GitLink, link_id)
        if link is None or link.project_id != project or link.created_by != actor["user_id"]:
            raise HTTPException(status_code=404, detail="GitHub repository link not found")
        await session.delete(link)
        await session.commit()
