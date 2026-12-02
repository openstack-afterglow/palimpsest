"""Additive M52-05 SQL records. No model or relationship owns provider effects."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.dialects.mysql import DATETIME, VARBINARY
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from palimpsest_hub.models import Base, _now

LAUNCH_TABLE = "palimpsest_hub_volume_launches"
VOLUME_TABLE = "palimpsest_hub_volumes"
ATTACHMENT_TABLE = "palimpsest_hub_volume_attachments"
QUOTA_TABLE = "palimpsest_hub_volume_quota"
EFFECT_TABLE = "palimpsest_hub_volume_effects"
VOLUME_TABLES = (LAUNCH_TABLE, VOLUME_TABLE, ATTACHMENT_TABLE, QUOTA_TABLE, EFFECT_TABLE)


class _Identity(TypeDecorator):
    """Keep SQL equality byte-exact, including trailing bytes on MariaDB."""

    impl = String
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name in ("mysql", "mariadb"):
            return dialect.type_descriptor(VARBINARY(self.impl.length))
        return dialect.type_descriptor(self.impl)

    def process_bind_param(self, value, dialect):
        return value.encode("ascii") if value is not None and dialect.name in ("mysql", "mariadb") else value

    def process_result_value(self, value, dialect):
        return value.decode("ascii") if value is not None and dialect.name in ("mysql", "mariadb") else value


_identity = _Identity


def _owner_fk(table, *, column, local=None):
    return ForeignKeyConstraint(
        (local or column, "project_id", "owner_user_id"),
        (f"{table}.{column}", f"{table}.project_id", f"{table}.owner_user_id"),
        ondelete="RESTRICT",
    )


class _Owner:
    project_id: Mapped[str] = mapped_column(_identity(64), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(_identity(128), nullable=False)


class VolumeLaunch(Base, _Owner):
    __tablename__ = LAUNCH_TABLE
    __table_args__ = (
        UniqueConstraint("project_id", "owner_user_id", "request_id", name="uq_vol_launch_request"),
        UniqueConstraint("id", "project_id", "owner_user_id", name="uq_vol_launch_owner"),
        CheckConstraint("policy_version = 2", name="ck_vol_launch_version"),
    )

    id: Mapped[str] = mapped_column(_identity(36), primary_key=True)
    request_id: Mapped[str] = mapped_column(_identity(36), nullable=False)
    request_digest: Mapped[str] = mapped_column(_identity(71), nullable=False)
    instance_request_digest: Mapped[str] = mapped_column(_identity(71), nullable=False)
    job_id: Mapped[str] = mapped_column(_identity(36), nullable=False)
    profile_digest: Mapped[str] = mapped_column(_identity(71), nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    mounts: Mapped[list[dict]] = mapped_column(JSON, nullable=False)
    selectors: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now)


class DevcontainerVolume(Base, _Owner):
    __tablename__ = VOLUME_TABLE
    __table_args__ = (
        _owner_fk(LAUNCH_TABLE, column="id", local="launch_id"),
        UniqueConstraint("id", "project_id", "owner_user_id", name="uq_volume_owner"),
        UniqueConstraint("launch_id", "create_alias", name="uq_volume_launch_slot"),
        UniqueConstraint("backend", "provider_scope", "provider_id", name="uq_volume_provider_identity"),
        CheckConstraint("backend IN ('cinder', 'manila')", name="ck_volume_backend"),
        CheckConstraint(
            "(origin = 'existing' AND launch_id IS NULL AND create_alias IS NULL AND provider_id IS NOT NULL) OR "
            "(origin = 'hub-created' AND launch_id IS NOT NULL AND create_alias IS NOT NULL AND size_gib <= 100)",
            name="ck_volume_origin",
        ),
        CheckConstraint(
            "(provider_scope IS NULL AND provider_id IS NULL) OR "
            "(provider_scope IS NOT NULL AND provider_id IS NOT NULL AND "
            "(backend <> 'cinder' OR provider_scope = 'global'))",
            name="ck_volume_provider_identity",
        ),
        CheckConstraint("size_gib > 0 AND generation >= 0", name="ck_volume_capacity_generation"),
        CheckConstraint(
            "(provider_id IS NULL AND provenance_digest IS NULL) OR "
            "(provider_id IS NOT NULL AND provenance_digest IS NOT NULL)",
            name="ck_volume_provenance",
        ),
        CheckConstraint(
            "state IN ('provisioning', 'available', 'deleting', 'deleted', 'missing', 'error', 'reconcile_required')",
            name="ck_volume_state",
        ),
    )

    id: Mapped[str] = mapped_column(_identity(36), primary_key=True)
    backend: Mapped[str] = mapped_column(_identity(8), nullable=False)
    name: Mapped[str] = mapped_column(_identity(63), nullable=False)
    origin: Mapped[str] = mapped_column(_identity(16), nullable=False)
    size_gib: Mapped[int] = mapped_column(Integer, nullable=False)
    launch_id: Mapped[str | None] = mapped_column(_identity(36))
    create_alias: Mapped[str | None] = mapped_column(_identity(63))
    # Cinder: global / provider UUID. Manila: configured share UUID / subdirectory identity.
    provider_scope: Mapped[str | None] = mapped_column(_identity(128), active_history=True)
    provider_id: Mapped[str | None] = mapped_column(_identity(128), active_history=True)
    provenance_digest: Mapped[str | None] = mapped_column(_identity(71), active_history=True)
    root_init_digest: Mapped[str | None] = mapped_column(_identity(71), active_history=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(_identity(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now, onupdate=_now)


class VolumeAttachment(Base, _Owner):
    __tablename__ = ATTACHMENT_TABLE
    __table_args__ = (
        _owner_fk(VOLUME_TABLE, column="id", local="volume_id"),
        _owner_fk(LAUNCH_TABLE, column="id", local="launch_id"),
        UniqueConstraint("instance_id", "alias", name="uq_vol_attachment_alias"),
        UniqueConstraint("instance_id", "ordinal", name="uq_vol_attachment_slot"),
        CheckConstraint("ordinal >= 0 AND ordinal < 8 AND generation >= 0 AND fence_epoch >= 0", name="ck_vol_slot"),
        CheckConstraint("mode IN ('ro', 'rw')", name="ck_vol_attachment_mode"),
    )

    instance_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("palimpsest_hub_instances.id", ondelete="RESTRICT"), primary_key=True
    )
    volume_id: Mapped[str] = mapped_column(_identity(36), primary_key=True)
    launch_id: Mapped[str] = mapped_column(_identity(36), nullable=False)
    alias: Mapped[str] = mapped_column(_identity(63), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    target: Mapped[str] = mapped_column(String(1024), nullable=False)
    mode: Mapped[str] = mapped_column(_identity(2), nullable=False)
    desired_state: Mapped[str] = mapped_column(_identity(24), nullable=False, default="attached")
    observed_state: Mapped[str] = mapped_column(_identity(24), nullable=False, default="reserved")
    provider_attachment_id: Mapped[str | None] = mapped_column(_identity(128))
    operation_id: Mapped[str | None] = mapped_column(_identity(36))
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fence_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error_code: Mapped[str | None] = mapped_column(_identity(64))
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now, onupdate=_now)


class VolumeQuota(Base, _Owner):
    __tablename__ = QUOTA_TABLE
    __table_args__ = (
        _owner_fk(VOLUME_TABLE, column="id", local="volume_id"),
        CheckConstraint("size_gib > 0 AND size_gib <= 100", name="ck_vol_quota_size"),
        CheckConstraint("state IN ('reserved', 'charged', 'released')", name="ck_vol_quota_state"),
        CheckConstraint("backend IN ('cinder', 'manila')", name="ck_vol_quota_backend"),
    )

    volume_id: Mapped[str] = mapped_column(_identity(36), primary_key=True)
    backend: Mapped[str] = mapped_column(_identity(8), nullable=False)
    size_gib: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(_identity(12), nullable=False, default="reserved")
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now, onupdate=_now)


class VolumeEffect(Base, _Owner):
    __tablename__ = EFFECT_TABLE
    __table_args__ = (
        _owner_fk(VOLUME_TABLE, column="id", local="volume_id"),
        ForeignKeyConstraint(
            ("instance_id", "volume_id"),
            (f"{ATTACHMENT_TABLE}.instance_id", f"{ATTACHMENT_TABLE}.volume_id"),
            ondelete="RESTRICT",
        ),
        UniqueConstraint("volume_id", "generation", name="uq_vol_effect_generation"),
        CheckConstraint("generation > 0 AND fence_epoch > 0", name="ck_vol_effect_generation"),
        CheckConstraint(
            "operation IN ('create', 'attach', 'detach', 'grant', 'revoke', 'initialize', 'delete')",
            name="ck_vol_effect_operation",
        ),
        CheckConstraint("operation IN ('create', 'delete') OR instance_id IS NOT NULL", name="ck_vol_effect_slot"),
        CheckConstraint(
            "state IN ('intent', 'attempted', 'complete', 'failed', 'reconcile_required')", name="ck_vol_effect_state"
        ),
    )

    operation_id: Mapped[str] = mapped_column(_identity(36), primary_key=True)
    volume_id: Mapped[str] = mapped_column(_identity(36), nullable=False)
    instance_id: Mapped[str | None] = mapped_column(String(36))
    operation: Mapped[str] = mapped_column(_identity(24), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    fence_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    intent_digest: Mapped[str] = mapped_column(_identity(71), nullable=False)
    state: Mapped[str] = mapped_column(_identity(24), nullable=False, default="intent")
    safe_code: Mapped[str | None] = mapped_column(_identity(64))
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now, onupdate=_now)


_MUTABLE = {
    VolumeLaunch: frozenset(),
    DevcontainerVolume: frozenset(("state", "generation", "updated_at")),
    VolumeAttachment: frozenset(
        (
            "desired_state",
            "observed_state",
            "provider_attachment_id",
            "operation_id",
            "generation",
            "fence_epoch",
            "last_error_code",
            "updated_at",
        )
    ),
    VolumeQuota: frozenset(("state", "updated_at")),
    VolumeEffect: frozenset(("state", "safe_code", "updated_at")),
}
_ONE_TIME = frozenset(("provider_scope", "provider_id", "provenance_digest", "root_init_digest"))


def _protect_seal(mapper, connection, row):
    allowed = _MUTABLE[type(row)]
    for attribute in inspect(row).attrs:
        key = attribute.key
        if key in allowed or not attribute.history.has_changes():
            continue
        if type(row) is DevcontainerVolume and key in _ONE_TIME and tuple(attribute.history.deleted) == (None,):
            continue
        raise ValueError("Managed volume ownership and intent are immutable")


for _model in _MUTABLE:
    event.listen(_model, "before_update", _protect_seal)
