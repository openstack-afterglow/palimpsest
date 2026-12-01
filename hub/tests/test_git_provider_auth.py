from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from palimpsest_hub.services.git_provider_auth import (
    CONTENTS_READ_ONLY,
    GITHUB_APP_USER_TOKEN,
    GITHUB_PROVIDER,
    EncryptedTokenStore,
    ProviderAccess,
    ProviderToken,
    authorize_git_read,
)

NOW = datetime(2026, 11, 30, tzinfo=UTC)
USER = "hub-user"
URL = "https://github.com/Exact-Owner/Source.repo"
SHA = "a1" * 20
TEST_TOKEN = "synthetic-fixture-not-a-github-token"
TOKEN = ProviderToken(TEST_TOKEN, GITHUB_APP_USER_TOKEN, CONTENTS_READ_ONLY, NOW + timedelta(minutes=5))


class MemoryTokenStore(EncryptedTokenStore):
    """Test-only store. It deliberately does not implement at-rest encryption."""

    def __init__(self):
        self.tokens: dict[tuple[str, str], ProviderToken] = {}
        self.reads: list[tuple[str, str]] = []

    async def get(self, *, user_id: str, provider: str) -> ProviderToken | None:
        self.reads.append((user_id, provider))
        return self.tokens.get((user_id, provider))

    async def put(self, *, user_id: str, provider: str, token: ProviderToken) -> None:
        self.tokens[user_id, provider] = token

    async def delete(self, *, user_id: str, provider: str) -> None:
        self.tokens.pop((user_id, provider), None)


class FakeProvider:
    def __init__(self, verdict=ProviderAccess.ALLOW):
        self.verdict = verdict
        self.calls: list[tuple[str, str, str]] = []

    async def check_commit_read(self, *, owner: str, repo: str, commit_sha: str, token: str) -> ProviderAccess:
        assert token == TEST_TOKEN
        self.calls.append((owner, repo, commit_sha))
        if isinstance(self.verdict, Exception):
            raise self.verdict
        return self.verdict


@pytest.fixture
async def store():
    result = MemoryTokenStore()
    await result.put(user_id=USER, provider=GITHUB_PROVIDER, token=TOKEN)
    return result


async def authorize(store, provider, **overrides):
    return await authorize_git_read(
        **{
            "hub_can_build": True,
            "user_id": USER,
            "repo_url": URL,
            "commit_sha": SHA,
            "token_store": store,
            "provider_client": provider,
            "provider_timeout": 1.0,
            "clock": lambda: NOW,
            **overrides,
        }
    )


@pytest.mark.parametrize(
    ("hub_can_build", "verdict", "allowed", "provider_checked"),
    [
        (True, ProviderAccess.ALLOW, True, True),
        (True, ProviderAccess.DENY, False, True),
        (True, ProviderAccess.UNKNOWN, False, True),
        (True, None, False, True),
        (True, True, False, True),
        (True, "allow", False, True),
        (False, ProviderAccess.ALLOW, False, False),
        (None, ProviderAccess.ALLOW, False, False),
        (1, ProviderAccess.ALLOW, False, False),
    ],
)
async def test_both_authorities_must_explicitly_allow(store, hub_can_build, verdict, allowed, provider_checked):
    provider = FakeProvider(verdict)
    assert await authorize(store, provider, hub_can_build=hub_can_build) is allowed
    assert store.reads == ([(USER, GITHUB_PROVIDER)] if provider_checked else [])
    assert provider.calls == ([("Exact-Owner", "Source.repo", SHA)] if provider_checked else [])


async def test_provider_access_is_rechecked_for_every_operation(store):
    provider = FakeProvider()
    assert await authorize(store, provider, commit_sha=SHA.upper()) is True
    provider.verdict = ProviderAccess.DENY
    assert await authorize(store, provider) is False
    provider.verdict = ProviderAccess.ALLOW
    assert await authorize(store, provider, repo_url="https://github.com/Other/.github", commit_sha="a" * 40) is True
    assert provider.calls == [("Exact-Owner", "Source.repo", SHA)] * 2 + [("Other", ".github", "a" * 40)]


@pytest.mark.parametrize("owner", ["octocat_acme", "o", "a" * 34 + "_acme"])
async def test_owner_is_passed_verbatim_including_managed_user_shortcode(store, owner):
    provider = FakeProvider()
    assert await authorize(store, provider, repo_url=f"https://github.com/{owner}/repo") is True
    assert provider.calls == [(owner, "repo", SHA)]


@pytest.mark.parametrize(
    "repo_url",
    [
        "http://github.com/owner/repo",
        "git@github.com:owner/repo",
        "https://GitHub.com/owner/repo",
        "https://github.com.:443/owner/repo",
        "https://github.com:443/owner/repo",
        "https://github.com.evil.invalid/owner/repo",
        "https://github.com@evil.invalid/owner/repo",
        "https://dummy:fixture@github.com/owner/repo",
        "https://github.com//owner/repo",
        "https://github.com/_octocat_acme/repo",
        "https://github.com/octocat_acme_/repo",
        "https://github.com/" + "a" * 35 + "_acme/repo",
        "https://github.com/owner/repo/",
        "https://github.com/owner/repo/commit",
        "https://github.com/owner/repo.git",
        "https://github.com/owner/..",
        "https://github.com/owner/%2e%2e",
        "https://github.com/owner/repo?",
        "https://github.com/owner/repo#",
        "https://github.com/owner\\repo",
        URL + "\n",
        " " + URL,
    ],
)
async def test_noncanonical_urls_never_reach_dependencies(store, repo_url):
    provider = FakeProvider()
    assert await authorize(store, provider, repo_url=repo_url) is False
    assert store.reads == []
    assert provider.calls == []


@pytest.mark.parametrize(
    "commit_sha", ["main", "v1.2.3", SHA[:39], SHA + "0", "g" + SHA[1:], SHA + "\n", "refs/" + SHA]
)
async def test_only_full_commit_sha_reaches_provider(store, commit_sha):
    provider = FakeProvider()
    assert await authorize(store, provider, commit_sha=commit_sha) is False
    assert store.reads == []
    assert provider.calls == []


@pytest.mark.parametrize(
    ("changes", "allowed"),
    [
        ({"expires_at": NOW - timedelta(microseconds=1)}, False),
        ({"expires_at": NOW}, False),
        ({"expires_at": NOW + timedelta(microseconds=1)}, True),
        ({"expires_at": NOW + timedelta(hours=8)}, True),
        ({"expires_at": NOW + timedelta(hours=8, seconds=1)}, False),
        ({"expires_at": datetime.max.replace(tzinfo=UTC)}, False),
        ({"expires_at": TOKEN.expires_at.replace(tzinfo=None)}, False),
        ({"kind": "installation"}, False),
        ({"kind": "personal-access-token"}, False),
        ({"permissions": frozenset()}, False),
        ({"permissions": frozenset({"metadata:read"})}, False),
        ({"permissions": frozenset({"contents:read", "metadata:read"})}, True),
        ({"permissions": frozenset({"contents:write"})}, False),
        ({"permissions": CONTENTS_READ_ONLY | {"contents:write"}}, False),
        ({"permissions": CONTENTS_READ_ONLY | {"issues:read"}}, False),
        ({"permissions": CONTENTS_READ_ONLY | {"metadata:write"}}, False),
        ({"permissions": CONTENTS_READ_ONLY | {"metadata:read", "pull_requests:read"}}, False),
        ({"value": ""}, False),
        ({"value": "  "}, False),
    ],
)
async def test_only_unexpired_read_only_user_tokens_reach_provider(store, changes, allowed):
    provider = FakeProvider()
    await store.put(user_id=USER, provider=GITHUB_PROVIDER, token=replace(TOKEN, **changes))
    assert await authorize(store, provider) is allowed
    assert len(provider.calls) == int(allowed)


@pytest.mark.parametrize(
    ("cap", "allowed"), [(timedelta(minutes=5), True), (timedelta(seconds=299), False), (28800, False)]
)
async def test_token_lifetime_cap_can_be_lowered_but_requires_a_timedelta(store, cap, allowed):
    provider = FakeProvider()
    assert await authorize(store, provider, max_token_lifetime=cap) is allowed
    assert len(provider.calls) == int(allowed)


@pytest.mark.parametrize("cap", [timedelta(hours=24), timedelta.max])
@pytest.mark.parametrize(("offset_seconds", "allowed"), [(0, True), (1, False)])
async def test_token_lifetime_cap_cannot_exceed_eight_hours(store, cap, offset_seconds, allowed):
    provider = FakeProvider()
    token = replace(TOKEN, expires_at=NOW + timedelta(hours=8, seconds=offset_seconds))
    await store.put(user_id=USER, provider=GITHUB_PROVIDER, token=token)
    assert await authorize(store, provider, max_token_lifetime=cap) is allowed
    assert len(provider.calls) == int(allowed)


async def test_token_must_still_be_live_when_provider_returns(store):
    provider = FakeProvider()
    moments = iter((NOW, TOKEN.expires_at))
    assert await authorize(store, provider, clock=lambda: next(moments)) is False
    assert provider.calls == [("Exact-Owner", "Source.repo", SHA)]


async def test_naive_clock_fails_closed(store):
    provider = FakeProvider()
    assert await authorize(store, provider, clock=lambda: NOW.replace(tzinfo=None)) is False
    assert provider.calls == []


async def test_exact_user_and_provider_scope_and_revoke(store):
    provider = FakeProvider()
    await store.put(user_id="other-user", provider=GITHUB_PROVIDER, token=TOKEN)
    await store.put(user_id=USER, provider="other-provider", token=TOKEN)
    assert await authorize(store, provider, user_id=USER.upper()) is False
    await store.delete(user_id=USER, provider=GITHUB_PROVIDER)
    await store.delete(user_id=USER, provider=GITHUB_PROVIDER)
    assert await authorize(store, provider) is False
    assert provider.calls == []
    assert await store.get(user_id=USER, provider="other-provider") is TOKEN
    assert await authorize(store, provider, user_id="other-user") is True


@pytest.mark.parametrize("error_type", [TimeoutError, RuntimeError])
async def test_provider_exceptions_fail_closed_without_leaking_token(store, caplog, capsys, error_type):
    provider = FakeProvider(error_type(TEST_TOKEN))
    assert await authorize(store, provider) is False
    assert provider.calls == [("Exact-Owner", "Source.repo", SHA)]
    assert TEST_TOKEN not in repr(TOKEN)
    assert TEST_TOKEN not in caplog.text
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("stalled_dependency", ["provider", "token-store"])
async def test_authorization_denies_when_a_dependency_never_returns(store, monkeypatch, stalled_dependency):
    started = asyncio.Event()

    async def stalled(**_kwargs):
        started.set()
        await asyncio.Event().wait()

    provider = FakeProvider()
    if stalled_dependency == "provider":
        monkeypatch.setattr(provider, "check_commit_read", stalled)
    else:
        monkeypatch.setattr(store, "get", stalled)
    assert await asyncio.wait_for(authorize(store, provider, provider_timeout=0.01), timeout=1) is False
    assert started.is_set()


async def test_provider_cannot_allow_after_deadline_cancellation(store, monkeypatch):
    async def late_allow(**_kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return ProviderAccess.ALLOW

    provider = FakeProvider()
    monkeypatch.setattr(provider, "check_commit_read", late_allow)
    assert await asyncio.wait_for(authorize(store, provider, provider_timeout=0.01), timeout=1) is False


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
async def test_invalid_provider_timeout_fails_closed(store, timeout):
    provider = FakeProvider()
    assert await authorize(store, provider, provider_timeout=timeout) is False
    assert store.reads == []
    assert provider.calls == []


async def test_token_store_failure_fails_closed(store, monkeypatch):
    async def unavailable(**_kwargs):
        raise RuntimeError(TEST_TOKEN)

    monkeypatch.setattr(store, "get", unavailable)
    provider = FakeProvider()
    assert await authorize(store, provider) is False
    assert provider.calls == []
