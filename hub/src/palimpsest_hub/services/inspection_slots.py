"""Bound migration and composition work across API replicas before resolving image graphs."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import case, delete, func, select

from palimpsest_hub.migration_models import MigrationInspection
from palimpsest_hub.models import exact_identity
from palimpsest_hub.services.worker_leases import MutexBusy, sql_mutex

_RATE_WINDOW = timedelta(minutes=1)
_SLOT_TTL = timedelta(minutes=3)
# Keep the existing mutex identity so every replica coordinates on the same row.
_MUTEX = "build-api:base-migration-inspection"
# Rate per operation, concurrent slots shared across operations. A project can
# hold at most half the global slots even if several of its actors submit work.
_LIMITS = ((120, 4), (12, 2), (6, 1))


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def capacity():
    return HTTPException(429, "Image inspection capacity unavailable", headers={"Retry-After": "5"})


def scope_filters(table, actor, index):
    if index == 1:
        return (exact_identity(table.project, actor["project_id"]),)
    if index == 2:
        return (exact_identity(table.owner, actor["user_id"]),)
    return ()


@asynccontextmanager
async def fence(factory):
    try:
        async with sql_mutex(factory, _MUTEX, wait_seconds=0) as session:
            yield session
    except MutexBusy:
        raise capacity() from None


async def _reserve(factory, actor, operation):
    # Reuse the attempt key column without a schema migration.
    # Old migration-check attempt keys begin with sha256 and count toward its rate.
    async with fence(factory) as session:
        started = now()
        history = MigrationInspection.started_at > started - _RATE_WINDOW
        active = MigrationInspection.active_until > started
        await session.execute(
            delete(MigrationInspection).where(~history, ~active | MigrationInspection.active_until.is_(None))
        )
        operation_match = MigrationInspection.key == operation
        if operation == "migration-check":
            operation_match |= MigrationInspection.key.startswith("sha256:")
        for index, (rate, slots) in enumerate(_LIMITS):
            filters = scope_filters(MigrationInspection, actor, index)
            count, running = (
                await session.execute(
                    select(
                        func.count(case((history & operation_match, 1))),
                        func.count(case((active, 1))),
                    ).where(*filters)
                )
            ).one()
            if count >= rate or running >= slots:
                raise capacity()
        attempt = MigrationInspection(
            id=str(uuid4()),
            owner=actor["user_id"],
            project=actor["project_id"],
            key=operation,
            started_at=started,
            active_until=started + _SLOT_TTL,
        )
        session.add(attempt)
        await session.commit()
        return attempt.id


@asynccontextmanager
async def reserve(factory, actor, operation):
    attempt = await _reserve(factory, actor, operation)
    try:
        yield attempt
    finally:
        async with factory() as session:
            row = await session.get(MigrationInspection, attempt)
            if row is not None and row.active_until is not None:
                row.active_until = None
                await session.commit()
