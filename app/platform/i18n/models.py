"""platform.i18n SQLAlchemy models — ADR-022 / Phase 5C.

- `EntityTranslation`: tenant-scoped (`TenantScopedMixin` + `TimestampAuditMixin`,
  forced PostgreSQL RLS, audited via `platform.audit`) storing localized display
  values for `customer`, `supplier`, `product`, `account`,
  `custom_field_definition`, and `bom`.
- `GlobalTranslation`: shared reference translation table (no `TenantScopedMixin`,
  mirrors `uom` / `currencies`) managed via CLI only.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampAuditMixin
from app.core.tenancy import TenantScopedMixin


class EntityTranslation(Base, TenantScopedMixin, TimestampAuditMixin):
    """Localized display value for one `(company, entity_type, entity_id, field, locale)`."""

    __tablename__ = "entity_translations"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "entity_type",
            "entity_id",
            "field_name",
            "locale",
            name="uq_entity_translations_key",
        ),
        CheckConstraint(
            "entity_type IN ('customer', 'supplier', 'product', 'account', "
            "'custom_field_definition', 'bom')",
            name="ck_entity_translations_entity_type_valid",
        ),
        CheckConstraint(
            "(entity_type IN ('customer', 'supplier', 'product', 'account') "
            "AND field_name = 'name') OR "
            "(entity_type = 'custom_field_definition' AND field_name = 'label') OR "
            "(entity_type = 'bom' AND field_name = 'notes')",
            name="ck_entity_translations_field_name_valid",
        ),
        CheckConstraint(
            "locale IN ('en', 'zh-TW')",
            name="ck_entity_translations_locale_valid",
        ),
        CheckConstraint(
            "length(btrim(translated_value)) > 0",
            name="ck_entity_translations_value_nonempty",
        ),
        Index(
            "ix_entity_translations_lookup",
            "company_id",
            "entity_type",
            "field_name",
            "locale",
            "entity_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    field_name: Mapped[str] = mapped_column(String(64), nullable=False)
    locale: Mapped[str] = mapped_column(String(16), nullable=False)
    translated_value: Mapped[str] = mapped_column(String(500), nullable=False)


class GlobalTranslation(Base):
    """Localized display value for shared reference data (`uom`, `currency`)."""

    __tablename__ = "global_translations"
    __table_args__ = (
        UniqueConstraint(
            "entity_type",
            "entity_key",
            "field_name",
            "locale",
            name="uq_global_translations_key",
        ),
        CheckConstraint(
            "entity_type IN ('uom', 'currency')",
            name="ck_global_translations_entity_type_valid",
        ),
        CheckConstraint(
            "field_name = 'name'",
            name="ck_global_translations_field_name_valid",
        ),
        CheckConstraint(
            "length(btrim(entity_key)) > 0",
            name="ck_global_translations_entity_key_nonempty",
        ),
        CheckConstraint(
            "locale IN ('en', 'zh-TW')",
            name="ck_global_translations_locale_valid",
        ),
        CheckConstraint(
            "length(btrim(translated_value)) > 0",
            name="ck_global_translations_value_nonempty",
        ),
        Index(
            "ix_global_translations_lookup",
            "entity_type",
            "field_name",
            "locale",
            "entity_key",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_key: Mapped[str] = mapped_column(String(32), nullable=False)
    field_name: Mapped[str] = mapped_column(String(32), nullable=False)
    locale: Mapped[str] = mapped_column(String(16), nullable=False)
    translated_value: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
