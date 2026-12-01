"""GitHub App device authorization and repository-scoped user access."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from time import monotonic
from typing import Protocol
from urllib.parse import urlencode

import urllib3

from palimpsest_hub.services.git_provider_auth import (
    CONTENTS_READ_ONLY,
    GITHUB_APP_USER_TOKEN,
    ProviderAccess,
    ProviderToken,
)

VERIFICATION_URL = "https://github.com/login/device"
_API = "https://api.github.com"
_OAUTH = "https://github.com/login"
_MAX_JSON = 4 * 1024**2
_MAX_PAGES = 20
_TIMEOUT = 5
_WORKERS = 4
_provider_slots = asyncio.Semaphore(_WORKERS)
_provider_executor = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="github-provider")


async def _run_provider(fn, /, *args, **kwargs):
    try:
        async with asyncio.timeout(_TIMEOUT):
            await _provider_slots.acquire()
    except TimeoutError:
        raise ProviderError() from None
    try:
        work = asyncio.get_running_loop().run_in_executor(_provider_executor, partial(fn, *args, **kwargs))
    except BaseException:
        _provider_slots.release()
        raise

    def finished(result):
        # A cancelled caller must not free a slot while its blocking work is still running.
        _provider_slots.release()
        if not result.cancelled():
            result.exception()

    work.add_done_callback(finished)
    return await asyncio.shield(work)


class ProviderError(RuntimeError):
    """Upstream did not prove the requested operation. Carries no response data."""


@dataclass(frozen=True, slots=True)
class DeviceChallenge:
    device_code: str = field(repr=False)
    user_code: str = field(repr=False)
    expires_in: int
    interval: int


@dataclass(frozen=True, slots=True)
class ProviderRepository:
    id: int
    owner_id: int
    full_name: str


@dataclass(frozen=True, slots=True)
class PendingAuthorization:
    slow_down: bool = False


class GitHubProvider(Protocol):
    async def start_device(self) -> DeviceChallenge: ...

    async def poll_device(self, device_code: str, now: datetime) -> ProviderToken | PendingAuthorization: ...

    async def repository(self, owner: str, repo: str, token: str) -> ProviderRepository | None: ...

    async def user_id(self, token: str) -> int | None: ...

    async def check_commit_read(self, *, owner: str, repo: str, commit_sha: str, token: str) -> ProviderAccess: ...


Transport = Callable[[str, str, dict[str, str], bytes | None], dict | list | None]


def _positive_int(value) -> bool:
    return type(value) is int and value > 0


class GitHubAppProvider:
    def __init__(self, client_id: str, app_id: int, transport: Transport | None = None):
        self._client_id = client_id
        self._app_id = app_id
        if transport is None:
            self._pool = urllib3.PoolManager()
        self._transport = transport or self._http

    def _http(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> dict | list | None:
        response = self._pool.request(
            method,
            url,
            headers=headers,
            body=body,
            redirect=False,
            retries=False,
            timeout=urllib3.Timeout(total=_TIMEOUT, connect=_TIMEOUT, read=_TIMEOUT),
            preload_content=False,
        )
        try:
            if response.status in (401, 403, 404):
                return None
            if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ProviderError()
            payload = response.read(_MAX_JSON + 1, decode_content=False)
            if len(payload) > _MAX_JSON:
                raise ProviderError()
            value = json.loads(payload)
            if not isinstance(value, (dict, list)):
                raise ProviderError()
            return value
        finally:
            response.close()
            response.release_conn()

    def _json(self, url: str, *, token: str | None = None, fields: dict[str, str] | None = None) -> dict | list | None:
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if token is not None:
            headers.update(
                {
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                }
            )
        body = None
        if fields is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(fields).encode("ascii")
        try:
            return self._transport("GET" if fields is None else "POST", url, headers, body)
        except Exception:
            raise ProviderError() from None

    async def start_device(self) -> DeviceChallenge:
        data = await _run_provider(self._json, f"{_OAUTH}/device/code", fields={"client_id": self._client_id})
        if not isinstance(data, dict) or data.get("verification_uri") != VERIFICATION_URL:
            raise ProviderError()
        device, user, expires, interval = (
            data.get(key) for key in ("device_code", "user_code", "expires_in", "interval")
        )
        if (
            not isinstance(device, str)
            or not re.fullmatch(r"[a-zA-Z0-9._-]{1,256}", device)
            or not isinstance(user, str)
            or not re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", user)
            or not _positive_int(expires)
            or expires > 900
            or not _positive_int(interval)
            or interval > 60
        ):
            raise ProviderError()
        return DeviceChallenge(device, user, expires, interval)

    async def poll_device(self, device_code: str, now: datetime) -> ProviderToken | PendingAuthorization:
        data = await _run_provider(
            self._json,
            f"{_OAUTH}/oauth/access_token",
            fields={
                "client_id": self._client_id,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
        if not isinstance(data, dict):
            raise ProviderError()
        error = data.get("error")
        if error in ("authorization_pending", "slow_down"):
            return PendingAuthorization(slow_down=error == "slow_down")
        value, expires = data.get("access_token"), data.get("expires_in")
        if (
            error is not None
            or data.get("token_type") != "bearer"
            or data.get("scope") != ""
            or not isinstance(value, str)
            or not re.fullmatch(r"ghu_[a-zA-Z0-9_]{1,496}", value)
            or not _positive_int(expires)
            or expires > 8 * 3600
        ):
            raise ProviderError()
        # GitHub App responses may also include refresh_token. Never persist or use it.
        return ProviderToken(value, GITHUB_APP_USER_TOKEN, CONTENTS_READ_ONLY, now + timedelta(seconds=expires))

    def _items(self, path: str, key: str | None, token: str, deadline: float) -> Iterator[dict]:
        for page in range(1, _MAX_PAGES + 1):
            if monotonic() >= deadline:
                raise ProviderError()
            data = self._json(f"{_API}{path}?per_page=100&page={page}", token=token)
            if data is None:
                return
            entries = data if key is None else data.get(key) if isinstance(data, dict) else None
            if (
                not isinstance(entries, list)
                or len(entries) > 100
                or any(not isinstance(item, dict) for item in entries)
            ):
                raise ProviderError()
            yield from entries
            if len(entries) < 100:
                return

    def _repository(self, owner: str, repo: str, token: str) -> ProviderRepository | None:
        requested = f"{owner}/{repo}".lower()
        deadline = monotonic() + 8
        # A public `/repos` result alone is not App/user access. Prove the exact
        # repository appears in the user's intersection with the configured App.
        for installation in self._items("/user/installations", "installations", token, deadline):
            identifier = installation.get("id")
            if (
                not _positive_int(identifier)
                or installation.get("app_id") != self._app_id
                or installation.get("suspended_at") is not None
                or installation.get("permissions")
                not in ({"contents": "read"}, {"contents": "read", "metadata": "read"})
            ):
                continue
            for row in self._items(f"/user/installations/{identifier}/repositories", "repositories", token, deadline):
                full_name = row.get("full_name")
                if not isinstance(full_name, str) or full_name.lower() != requested:
                    continue
                repo_id = row.get("id")
                owner_obj = row.get("owner")
                owner_id = owner_obj.get("id") if isinstance(owner_obj, dict) else None
                if _positive_int(repo_id) and _positive_int(owner_id):
                    return ProviderRepository(repo_id, owner_id, requested)
                return None
        return None

    async def repository(self, owner: str, repo: str, token: str) -> ProviderRepository | None:
        return await _run_provider(self._repository, owner, repo, token)

    async def user_id(self, token: str) -> int | None:
        row = await _run_provider(self._json, f"{_API}/user", token=token)
        value = row.get("id") if isinstance(row, dict) else None
        return value if _positive_int(value) else None

    def _commit_read(self, owner: str, repo: str, sha: str, token: str) -> ProviderAccess:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return ProviderAccess.DENY
        path = f"/repos/{owner}/{repo}"
        deadline = monotonic() + 8
        # A GitHub commit object may exist in the fork network without belonging
        # to this repository. Require reachability from one of its branch/tag heads.
        seen = set()
        for kind in ("branches", "tags"):
            for entry in self._items(f"{path}/{kind}", None, token, deadline):
                commit = entry.get("commit")
                head = commit.get("sha") if isinstance(commit, dict) else None
                if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head) or head in seen:
                    continue
                if head == sha:
                    return ProviderAccess.ALLOW
                if monotonic() >= deadline or len(seen) >= 32:
                    return ProviderAccess.UNKNOWN
                seen.add(head)
                result = self._json(f"{_API}{path}/compare/{sha}...{head}?per_page=1", token=token)
                if isinstance(result, dict) and result.get("status") == "ahead":
                    base = result.get("merge_base_commit")
                    if isinstance(base, dict) and base.get("sha") == sha:
                        return ProviderAccess.ALLOW
        return ProviderAccess.DENY

    async def check_commit_read(self, *, owner: str, repo: str, commit_sha: str, token: str) -> ProviderAccess:
        return await _run_provider(self._commit_read, owner, repo, commit_sha, token)
