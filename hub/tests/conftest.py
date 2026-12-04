"""Disposable localhost SQL authority shared by the Hub's native integration tests."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from palimpsest_hub.services.native_state_connection import NATIVE_DATABASE
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE


@pytest.fixture
def native_private_tmp_path():
    # Trust checks intentionally reject Linux /tmp and /dev/shm ancestry.
    # Keep test-only custody under the checkout and remove the private tree.
    with tempfile.TemporaryDirectory(prefix=".native-test-", dir=Path(__file__).resolve().parents[1]) as path:
        yield Path(path)


@pytest.fixture
async def native_mariadb():
    root_url = os.environ.get("PALIMPSEST_NATIVE_TEST_SQL_URL")
    if not root_url:
        if os.environ.get("PALIMPSEST_REQUIRE_NATIVE_SQL") == "1":
            pytest.fail("PALIMPSEST_NATIVE_TEST_SQL_URL is required for native SQL integration tests")
        pytest.skip("requires a disposable MariaDB instance")
    parsed = make_url(root_url)
    assert parsed.drivername == "mysql+asyncmy" and parsed.host == "127.0.0.1" and parsed.database is None
    root = create_async_engine(parsed)
    general = f"hub_native_test_{uuid4().hex}"
    native = NATIVE_DATABASE
    accounts = (
        "palimpsest_native_api",
        "palimpsest_native_admin",
        "palimpsest_native_definer",
        "palimpsest_native_inner_definer",
        "palimpsest_native_inspector",
        "palimpsest_native_op_alice",
        "palimpsest_native_op_bob",
        "palimpsest_native_probe_definer",
        "ordinary_hub",
        "build_worker",
    )
    created_accounts = []
    created_databases = []
    role_created = False
    engines = []
    password = uuid4().hex

    def engine(database, user=None):
        url = parsed.set(database=database)
        if user is not None:
            assert user in accounts
            url = url.set(username=user, password=password)
        result = create_async_engine(url)
        engines.append(result)
        return result

    try:
        async with root.connect() as control:
            assert control.dialect.is_mariadb
            assert await control.scalar(text("SELECT GET_LOCK('palimpsest-native-test-fixture', 10)")) == 1
            try:
                for name in (general, native):
                    # No IF NOT EXISTS: never borrow or clean up pre-existing authority.
                    await control.execute(text(f"CREATE DATABASE `{name}`"))
                    created_databases.append(name)
                for name in accounts:
                    lock = " ACCOUNT LOCK" if name.endswith("definer") else ""
                    await control.execute(
                        text(f"CREATE USER '{name}'@'%' IDENTIFIED BY :password{lock}"), {"password": password}
                    )
                    created_accounts.append(name)
                await control.execute(text(f"CREATE ROLE {OPERATOR_ROLE}"))
                role_created = True
                for name in ("ordinary_hub", "build_worker"):
                    await control.execute(
                        text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{general}`.* TO '{name}'@'%'")
                    )
                yield SimpleNamespace(root=root, general=general, native=native, engine=engine)
            finally:
                for item in engines:
                    await item.dispose()
                for name in reversed(created_databases):
                    await control.execute(text(f"DROP DATABASE `{name}`"))
                if role_created:
                    await control.execute(text(f"DROP ROLE {OPERATOR_ROLE}"))
                for name in reversed(created_accounts):
                    await control.execute(text(f"DROP USER '{name}'@'%'"))
                await control.execute(text("DO RELEASE_LOCK('palimpsest-native-test-fixture')"))
    finally:
        await root.dispose()
