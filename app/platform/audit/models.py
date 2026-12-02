"""ORM model for `audit_logs` (ADR-020 / Phase 5A)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.tenancy import TenantScopedMixin


class AuditLog(TenantScopedMixin, Base):
    """Append-only, tenant-scoped immutable audit log record.

    Deliberately omits `TimestampAuditMixin` because audit entries are point-in-time
    immutable facts (`occurred_at`) protected against `UPDATE`/`DELETE` by both
    least-privilege `GRANT`s (`SELECT, INSERT` only) and PostgreSQL trigger
    `trg_audit_logs_immutable`.
    """

    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint(
            "source IN ('orm', 'service', 'auth', 'cli')",
            name="ck_audit_logs_source_valid",
        ),
        CheckConstraint("length(btrim(action)) > 0", name="ck_audit_logs_action_nonempty"),
        CheckConstraint(
            "length(btrim(entity_type)) > 0",
            name="ck_audit_logs_entity_type_nonempty",
        ),
        CheckConstraint(
            "length(btrim(entity_id)) > 0",
            name="ck_audit_logs_entity_id_nonempty",
        ),
        CheckConstraint(
            "record_hash ~ '^[0-9a-f]{64}$'",
            name="ck_audit_logs_record_hash_hex64",
        ),
        Index(
            "ix_audit_logs_company_occurred_at",
            "company_id",
            desc("occurred_at"),
            desc("id"),
        ),
        Index(
            "ix_audit_logs_company_entity",
            "company_id",
            "entity_type",
            "entity_id",
            desc("occurred_at"),
        ),
        Index(
            "ix_audit_logs_company_actor",
            "company_id",
            "actor_id",
            desc("occurred_at"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="RESTRICT"),
        nullable=False,
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    actor_is_system: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False)
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    record_hash: Mapped[str] = mapped_column(String(64), nullable=False)
