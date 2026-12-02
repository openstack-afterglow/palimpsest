"""Server-owned image origin, expiring assessment cache, and durable migration admission."""

from datetime import datetime

from sqlalchemy import BIGINT, CHAR, JSON, ForeignKey, Index
from sqlalchemy.dialects.mysql import DATETIME, VARCHAR
from sqlalchemy.orm import Mapped, mapped_column

from palimpsest_hub.models import Base, _now

ORIGIN_TABLE = "palimpsest_hub_image_origins"
CHECK_TABLE = "palimpsest_hub_migration_checks"
ATTEMPT_TABLE = "palimpsest_hub_migration_inspections"
RECORD_TABLE = "palimpsest_hub_migration_records"
AUDIT_TABLE = "palimpsest_hub_migration_audit"
MIGRATION_TABLES = frozenset({ORIGIN_TABLE, CHECK_TABLE, ATTEMPT_TABLE, RECORD_TABLE, AUDIT_TABLE})
COMPOSITION_RECORD_TABLE = "palimpsest_hub_composition_records"
COMPOSITION_AUDIT_TABLE = "palimpsest_hub_composition_audit"
COMPOSITION_TABLES = frozenset({COMPOSITION_RECORD_TABLE, COMPOSITION_AUDIT_TABLE})


class ImageOrigin(Base):
    __tablename__ = ORIGIN_TABLE

    image_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("palimpsest_hub_published_images.id", ondelete="RESTRICT"), primary_key=True
    )
    manifest_digest: Mapped[str] = mapped_column(VARCHAR(71), nullable=False)
    kind: Mapped[str] = mapped_column(VARCHAR(24), nullable=False)
    base_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("palimpsest_hub_published_images.id", ondelete="RESTRICT")
    )
    base_digest: Mapped[str | None] = mapped_column(VARCHAR(71))


class MigrationCheck(Base):
    __tablename__ = CHECK_TABLE

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True)
    owner: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    project: Mapped[str] = mapped_column(VARCHAR(64), nullable=False)
    key: Mapped[str] = mapped_column(VARCHAR(71), nullable=False, unique=True)
    seal: Mapped[dict] = mapped_column(JSON, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BIGINT, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, index=True)


class MigrationInspection(Base):
    __tablename__ = ATTEMPT_TABLE

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True)
    owner: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    project: Mapped[str] = mapped_column(VARCHAR(64), nullable=False)
    key: Mapped[str] = mapped_column(VARCHAR(71), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now, index=True)
    active_until: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), index=True)


class MigrationRecord(Base):
    __tablename__ = RECORD_TABLE

    image_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey(f"{ORIGIN_TABLE}.image_id", ondelete="RESTRICT"), primary_key=True
    )
    manifest_digest: Mapped[str] = mapped_column(VARCHAR(71), nullable=False)
    check_id: Mapped[str] = mapped_column(CHAR(36), nullable=False, index=True)
    request_fingerprint: Mapped[str] = mapped_column(VARCHAR(71), nullable=False)
    seal: Mapped[dict] = mapped_column(JSON, nullable=False)
    slots: Mapped[list[dict]] = mapped_column(JSON, nullable=False)


class MigrationAudit(Base):
    __tablename__ = AUDIT_TABLE

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True)
    image_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey(f"{RECORD_TABLE}.image_id", ondelete="RESTRICT"), nullable=False
    )
    project: Mapped[str] = mapped_column(VARCHAR(64), nullable=False)
    actor: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    credential_id: Mapped[str | None] = mapped_column(VARCHAR(64))
    operation_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    instance_id: Mapped[str | None] = mapped_column(CHAR(36))
    action: Mapped[str] = mapped_column(VARCHAR(24), nullable=False)
    report_digest: Mapped[str] = mapped_column(VARCHAR(71), nullable=False)
    reason: Mapped[str] = mapped_column(VARCHAR(40), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now)

    __table_args__ = (Index("idx_migration_audit_image_operation", "image_id", "operation_id", "action"),)


class CompositionRecord(Base):
    __tablename__ = COMPOSITION_RECORD_TABLE

    image_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey(f"{ORIGIN_TABLE}.image_id", ondelete="RESTRICT"), primary_key=True
    )
    manifest_digest: Mapped[str] = mapped_column(VARCHAR(71), nullable=False)
    seal: Mapped[dict] = mapped_column(JSON, nullable=False)


class CompositionAudit(Base):
    __tablename__ = COMPOSITION_AUDIT_TABLE

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True)
    image_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey(f"{COMPOSITION_RECORD_TABLE}.image_id", ondelete="RESTRICT"), nullable=False
    )
    actor: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    project: Mapped[str] = mapped_column(VARCHAR(64), nullable=False)
    credential_id: Mapped[str | None] = mapped_column(VARCHAR(64))
    operation_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    instance_id: Mapped[str | None] = mapped_column(CHAR(36))
    action: Mapped[str] = mapped_column(VARCHAR(24), nullable=False)
    report_digest: Mapped[str] = mapped_column(VARCHAR(71), nullable=False)
    acknowledgement_digest: Mapped[str | None] = mapped_column(VARCHAR(71))
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, default=_now)

    __table_args__ = (Index("idx_composition_audit_image_operation", "image_id", "operation_id", "action"),)
