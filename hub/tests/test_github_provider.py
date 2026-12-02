import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event, current_thread
from urllib.parse import parse_qs

import pytest

from palimpsest_hub.services import github_provider
from palimpsest_hub.services.git_provider_auth import CONTENTS_READ_ONLY, ProviderAccess
from palimpsest_hub.services.github_provider import (
    VERIFICATION_URL,
    GitHubAppProvider,
    PendingAuthorization,
    ProviderError,
    ProviderRepository,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)
TOKEN = "ghu_synthetic_test_fixture_only"
SHA = "a0" * 20
_REPO = "https://api.github.com/repos/owner/source"
_BRANCHES = f"{_REPO}/branches?per_page=100&page=1"
_TAGS = f"{_REPO}/tags?per_page=100&page=1"
_INSTALLS = "https://api.github.com/user/installations?per_page=100&page=1"
_REPOS = "https://api.github.com/user/installations/12/repositories?per_page=100&page=1"


class Transport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        return self.routes[url]


async def test_device_grant_requests_no_broad_scopes_and_drops_refresh_credential():
    start = "https://github.com/login/device/code"
    poll = "https://github.com/login/oauth/access_token"
    routes = {
        start: {
            "verification_uri": VERIFICATION_URL,
            "device_code": "synthetic",
            "user_code": "ABCD-EFGH",
            "expires_in": 900,
            "interval": 5,
        },
        poll: {"error": "authorization_pending"},
    }
    transport = Transport(routes)
    provider = GitHubAppProvider("IvSynthetic", 7, transport)
    challenge = await provider.start_device()
    assert challenge.user_code == "ABCD-EFGH" and challenge.interval == 5
    assert parse_qs(transport.calls[0][3].decode()) == {"client_id": ["IvSynthetic"]}
    assert "synthetic" not in repr(challenge)
    assert isinstance(await provider.poll_device(challenge.device_code, NOW), PendingAuthorization)
    routes[poll] = {"error": "slow_down"}
    assert (await provider.poll_device(challenge.device_code, NOW)).slow_down
    routes[poll] = {
        "access_token": TOKEN,
        "token_type": "bearer",
        "scope": "",
        "expires_in": 120,
        "refresh_token": "fixture-not-retained",
    }
    token = await provider.poll_device(challenge.device_code, NOW)
    assert token.value == TOKEN and token.expires_at == NOW + timedelta(seconds=120)
    assert token.permissions == CONTENTS_READ_ONLY
    assert "refresh" not in repr(token) and TOKEN not in repr(token)
    fields = parse_qs(transport.calls[-1][3].decode())
    assert set(fields) == {"client_id", "device_code", "grant_type"}
    assert "Authorization" not in transport.calls[-1][2]


@pytest.mark.parametrize(
    "patch",
    [
        {"scope": "repo"},
        {"expires_in": None},
        {"expires_in": 8 * 3600 + 1},
        {"access_token": "ghp_not_app_user"},
        {"token_type": "wrong"},
    ],
)
async def test_exchange_fails_closed_for_other_token_shape(patch):
    response = {"access_token": TOKEN, "token_type": "bearer", "scope": "", "expires_in": 120, **patch}
    provider = GitHubAppProvider("IvSynthetic", 7, lambda *_: response)
    with pytest.raises(ProviderError) as error:
        await provider.poll_device("fixture", NOW)
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize(
    "patch",
    [
        {"app_id": 9},
        {"permissions": {"contents": "write"}},
        {"permissions": {"contents": "read", "issues": "read"}},
        {"suspended_at": "2026-01-01T00:00:00Z"},
    ],
)
async def test_repository_lookup_refuses_a_wrong_or_overprivileged_installation(patch):
    record = {"id": 12, "app_id": 7, "permissions": {"contents": "read", "metadata": "read"}, **patch}
    transport = Transport({_INSTALLS: {"installations": [record]}})
    provider = GitHubAppProvider("IvSynthetic", 7, transport)
    assert await provider.repository("owner", "source", TOKEN) is None
    assert [call[1] for call in transport.calls] == [_INSTALLS]


async def test_repository_and_commit_are_exact_and_use_only_the_callers_token():
    routes = {
        _INSTALLS: {"installations": [{"id": 12, "app_id": 7, "permissions": {"contents": "read"}}]},
        _REPOS: {"repositories": [{"id": 21, "full_name": "Owner/Source", "owner": {"id": 5}}]},
        _BRANCHES: [{"commit": {"sha": SHA}}],
    }
    transport = Transport(routes)
    provider = GitHubAppProvider("IvSynthetic", 7, transport)
    assert await provider.repository("owner", "source", TOKEN) == ProviderRepository(21, 5, "owner/source")
    assert await provider.repository("owner", "wrong", TOKEN) is None

    async def verdict():
        return await provider.check_commit_read(owner="owner", repo="source", commit_sha=SHA, token=TOKEN)

    assert await verdict() is ProviderAccess.ALLOW
    head = "b" * 40
    routes[_BRANCHES] = [{"commit": {"sha": head}}]
    routes[_TAGS] = []
    compare = f"{_REPO}/compare/{SHA}...{head}?per_page=1"
    routes[compare] = {"status": "diverged", "merge_base_commit": {"sha": SHA}}
    assert await verdict() is ProviderAccess.DENY
    routes[compare] = {"status": "ahead", "merge_base_commit": {"sha": "c" * 40}}
    assert await verdict() is ProviderAccess.DENY
    routes[compare]["merge_base_commit"]["sha"] = SHA
    assert await verdict() is ProviderAccess.ALLOW
    routes[_TAGS] = [{"commit": {"sha": SHA}}]
    routes[compare] = None
    assert await verdict() is ProviderAccess.ALLOW
    assert all(call[2]["Authorization"] == f"Bearer {TOKEN}" for call in transport.calls)
    assert all(call[0] == "GET" and call[3] is None for call in transport.calls)


async def test_default_transport_configuration_refuses_redirects_without_exposing_location(monkeypatch):
    class Redirect:
        status = 302

        def close(self):
            pass

        def release_conn(self):
            pass

    provider = GitHubAppProvider("IvSynthetic", 7)

    def request(method, url, **options):
        assert method == "GET" and url == "https://api.github.com/user"
        assert not options["redirect"] and not options["retries"] and not options["preload_content"]
        return Redirect()

    monkeypatch.setattr(provider._pool, "request", request)
    with pytest.raises(ProviderError):
        await provider.user_id(TOKEN)


async def test_cancelled_provider_call_holds_process_slot_until_worker_exits(monkeypatch):
    monkeypatch.setattr(github_provider, "_provider_slots", asyncio.Semaphore(1))
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = Event()
    threads = []
    submitted = []
    submit = github_provider._provider_executor.submit

    def record(*args, **kwargs):
        submitted.append(True)
        return submit(*args, **kwargs)

    monkeypatch.setattr(github_provider._provider_executor, "submit", record)

    def blocked(*_):
        threads.append(current_thread().name)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=2)
        return {"id": 1}

    def available(*_):
        threads.append(current_thread().name)
        return {"id": 2}

    first = GitHubAppProvider("IvSynthetic", 7, blocked)
    second = GitHubAppProvider("IvSynthetic", 7, available)
    task = asyncio.create_task(first.user_id(TOKEN))
    queued = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        queued = asyncio.create_task(second.user_id(TOKEN))
        await asyncio.sleep(0)
        assert not queued.done() and len(submitted) == 1
    finally:
        release.set()
        if queued is not None:
            assert await asyncio.wait_for(queued, timeout=1) == 2
        await asyncio.gather(task, return_exceptions=True)
    assert len(threads) == 2 and all(name.startswith("github-provider") for name in threads)
