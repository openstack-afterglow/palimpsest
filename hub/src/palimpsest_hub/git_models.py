"""Private Git links, encrypted user credentials and managed context registrations."""

from datetime import datetime

from sqlalchemy import BIGINT, CHAR, Index, LargeBinary, UniqueConstraint
from sqlalchemy.dialects.mysql import DATETIME, VARCHAR
from sqlalchemy.orm import Mapped, mapped_column

from palimpsest_hub.models import Base


class GitCredential(Base):
    __tablename__ = "palimpsest_hub_git_credentials"

    user_id: Mapped[str] = mapped_column(VARCHAR(128), primary_key=True)
    provider: Mapped[str] = mapped_column(VARCHAR(16), primary_key=True)
    token: Mapped[bytes | None] = mapped_column(LargeBinary)
    device: Mapped[bytes | None] = mapped_column(LargeBinary)


class GitLink(Base):
    __tablename__ = "palimpsest_hub_git_links"

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(VARCHAR(64), nullable=False)
    created_by: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    repo_url: Mapped[str] = mapped_column(VARCHAR(192), nullable=False)
    repository_id: Mapped[int] = mapped_column(BIGINT, nullable=False)

    __table_args__ = (UniqueConstraint("project_id", "repo_url", name="uq_git_link_project_url"),)


class GitContext(Base):
    __tablename__ = "palimpsest_hub_git_contexts"

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(VARCHAR(64), nullable=False)
    created_by: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    digest: Mapped[str] = mapped_column(VARCHAR(71), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BIGINT, nullable=False)
    # A released registration remains a durable cleanup ticket until CAS recheck completes.
    released_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))

    __table_args__ = (
        Index("idx_git_context_project_digest", "project_id", "digest"),
        Index("idx_git_context_digest", "digest"),
    )
