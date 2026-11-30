"""tw_reports SQLAlchemy ORM models (ADR-019)."""

from __future__ import annotations

import enum
import uuid

from sqlalchemy import CheckConstraint, Enum, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampAuditMixin
from app.core.tenancy import TenantScopedMixin


class TaiwanReportStandard(str, enum.Enum):
    EAS = "EAS"
    T_IFRS = "T_IFRS"


class TwReportAccountMapping(Base, TenantScopedMixin, TimestampAuditMixin):
    __tablename__ = "tw_report_account_mappings"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "standard",
            "account_id",
            name="uq_tw_report_mappings_company_std_acct",
        ),
        CheckConstraint(
            "length(btrim(statement_line_code)) > 0",
            name="ck_tw_report_mappings_line_code_nonempty",
        ),
        CheckConstraint(
            "length(btrim(display_name_zh)) > 0",
            name="ck_tw_report_mappings_display_name_nonempty",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    standard: Mapped[TaiwanReportStandard] = mapped_column(
        Enum(TaiwanReportStandard, name="tw_report_standard", native_enum=True),
        nullable=False,
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    statement_line_code: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name_zh: Mapped[str] = mapped_column(String(128), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
