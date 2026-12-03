"""Private MariaDB connection inputs for native SQL, independent of Hub readiness."""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from palimpsest_local.cloud_env import CloudEnvError
from palimpsest_local.native_material import private_bytes
from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

NATIVE_DATABASE = "palimpsest_native"
NATIVE_SECRETS = Path("/run/palimpsest/native-secrets")
NATIVE_PORT = 3306
NATIVE_API = "palimpsest_native_api"
NATIVE_ADMIN = "palimpsest_native_admin"
NATIVE_DEFINER = "palimpsest_native_definer"
NATIVE_INSPECTOR = "palimpsest_native_inspector"
NATIVE_PROBE = "palimpsest_native_migration_preflight"
NATIVE_SCHEMA_VERSION = 1


class NativeStateError(RuntimeError):
    """Native state is unavailable or conflicts with durable authority."""


def _pairs(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError
        values[key] = value
    return values


class UnknownNativeCommit(NativeStateError):
    """A missing commit acknowledgement cannot authorize provider dispatch."""


def _known_abort(error: DBAPIError) -> bool:
    # MariaDB ER_LOCK_DEADLOCK, also used for Galera certification aborts.
    # A transport failure or local timeout is not proof of rollback.
    return not error.connection_invalidated and error.orig.args[:1] == (1213,)


async def acknowledged_transaction[T](
    engine: AsyncEngine, operation: Callable[[AsyncConnection], Awaitable[T]], *, attempts: int = 3
) -> T:
    """Retry only a known rollback. The callback must perform SQL exclusively."""
    if not 1 <= attempts <= 3:
        raise ValueError("invalid native transaction retry bound")
    for attempt in range(attempts):
        retryable_phase = False
        try:
            async with engine.connect() as connection:
                await require_mariadb(connection)
                async with connection.begin():
                    retryable_phase = True
                    result = await operation(connection)
                    retryable_phase = False
                    try:
                        await connection.commit()
                    except asyncio.CancelledError:
                        # The outer request stops and the caller must not dispatch.
                        raise
                    except DBAPIError as error:
                        if _known_abort(error):
                            retryable_phase = True
                            raise
                        raise UnknownNativeCommit("native SQL commit acknowledgement lost; HOLD") from None
                    except Exception:
                        raise UnknownNativeCommit("native SQL commit acknowledgement lost; HOLD") from None
            return result
        except DBAPIError as error:
            if not retryable_phase or not _known_abort(error) or attempt + 1 == attempts:
                raise NativeStateError("native SQL transaction did not return a usable acknowledgement; HOLD") from None
            await asyncio.sleep(0)
    raise AssertionError("bounded native transaction loop exhausted")


def native_engine(path: Path, *, account: str | None) -> AsyncEngine:
    try:
        document = json.loads(private_bytes(path, maximum=8192), object_pairs_hook=_pairs)
        if not isinstance(document, dict) or set(document) != {
            "host",
            "port",
            "user",
            "database",
            "password",
            "ssl_ca",
        }:
            raise ValueError
        for key in ("host", "user", "database", "password", "ssl_ca"):
            value = document[key]
            if not isinstance(value, str) or not value or len(value) > 4096 or "\0" in value:
                raise ValueError
        if (
            type(document["port"]) is not int
            or not 1 <= document["port"] <= 65535
            or (account is not None and (document["user"] != account or document["database"] != NATIVE_DATABASE))
        ):
            raise ValueError
        ca_path = Path(document["ssl_ca"])
        ca = private_bytes(ca_path).decode("ascii")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_verify_locations(cadata=ca)
        url = URL.create(
            "mysql+asyncmy",
            username=document["user"],
            password=document["password"],
            host=document["host"],
            port=document["port"],
            database=document["database"],
        )
    except (OSError, ValueError, RecursionError, CloudEnvError):
        raise NativeStateError("native MariaDB connection inputs are unavailable or unsafe") from None
    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=0,
        pool_timeout=5,
        hide_parameters=True,
        connect_args={"ssl": tls, "connect_timeout": 5, "read_timeout": 5},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def configure(connection, _record):
        cursor = connection.cursor()
        try:
            cursor.execute("SET SESSION time_zone = '+00:00', innodb_lock_wait_timeout = 4, wsrep_sync_wait = 15")
        finally:
            cursor.close()

    return engine


async def require_mariadb(connection: AsyncConnection) -> None:
    if connection.dialect.name not in {"mysql", "mariadb"} or not connection.dialect.is_mariadb:
        raise NativeStateError("native SQL state requires MariaDB/InnoDB")


async def active_installation(connection: AsyncConnection) -> str:
    await require_mariadb(connection)
    row = (
        await connection.execute(
            text(
                "SELECT marker.installation_id FROM palimpsest_native.palimpsest_native_state_schema AS marker "
                "JOIN palimpsest_native.palimpsest_native_admin_receipts AS receipt "
                "ON receipt.installation_id = marker.installation_id AND receipt.receipt_digest = marker.activation_receipt "
                "AND receipt.action = 'activate' "
                "WHERE marker.singleton = 1 AND marker.schema_version = :version AND marker.writer_protocol = :version "
                "AND marker.custody_mode = 'sql_active'"
            ),
            {"version": NATIVE_SCHEMA_VERSION},
        )
    ).one_or_none()
    if row is None:
        raise NativeStateError("native SQL installation is not active")
    return row[0]


@asynccontextmanager
async def connection_scope(path: Path, *, account: str | None):
    engine = native_engine(path, account=account)
    try:
        async with engine.connect() as connection:
            await require_mariadb(connection)
            yield connection
    finally:
        await engine.dispose()
