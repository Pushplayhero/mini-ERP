"""tw_tax SQLAlchemy ORM models (ADR-019)."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean as SQLBoolean,
)
from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, CustomDataMixin, TimestampAuditMixin
from app.core.tenancy import TenantScopedMixin

AMOUNT = Numeric(20, 6)


class TaxDirection(str, enum.Enum):
    OUTPUT = "output"
    INPUT = "input"


class TaxType(str, enum.Enum):
    TAXABLE = "taxable"
    ZERO_RATED = "zero_rated"
    EXEMPT = "exempt"
    SPECIAL = "special"


class TaxVoucherStatus(str, enum.Enum):
    ACTIVE = "active"
    VOIDED = "voided"


class TaxDeclarationStatus(str, enum.Enum):
    DRAFT = "draft"
    FINALIZED = "finalized"


class TwTaxVoucher(Base, TenantScopedMixin, TimestampAuditMixin, CustomDataMixin):
    __tablename__ = "tw_tax_vouchers"
    __table_args__ = (
        UniqueConstraint("company_id", "voucher_no", name="uq_tw_tax_vouchers_company_no"),
        Index("ix_tw_tax_vouchers_company_roc_ym", "company_id", "roc_year_month"),
        Index(
            "uq_tw_tax_vouchers_source_live",
            "company_id",
            "source_type",
            "source_id",
            unique=True,
            postgresql_where=text(
                "source_type IS NOT NULL AND source_id IS NOT NULL AND status != 'VOIDED'"
            ),
        ),
        CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_tax_vouchers_roc_ym",
        ),
        CheckConstraint(
            "(direction = 'INPUT' AND format_code IN "
            "('21','22','23','24','25','26','27','28','29')) OR "
            "(direction = 'OUTPUT' AND format_code IN ('31','32','33','34','35','36'))",
            name="ck_tw_tax_vouchers_format_code",
        ),
        CheckConstraint(
            "deduction_code IS NULL OR deduction_code IN ('1','2','3','4')",
            name="ck_tw_tax_vouchers_deduction_code",
        ),
        CheckConstraint(
            "(direction = 'INPUT') = (deduction_code IS NOT NULL)",
            name="ck_tw_tax_vouchers_input_requires_deduction",
        ),
        CheckConstraint(
            r"gui_number IS NULL OR gui_number ~ '^[A-Z]{2}\d{8}$'",
            name="ck_tw_tax_vouchers_gui_fmt",
        ),
        CheckConstraint(
            r"counterparty_tax_id IS NULL OR counterparty_tax_id ~ '^\d{8}$'",
            name="ck_tw_tax_vouchers_counterparty_ban",
        ),
        CheckConstraint("sales_amount >= 0", name="ck_tw_tax_vouchers_sales_nonneg"),
        CheckConstraint("tax_amount >= 0", name="ck_tw_tax_vouchers_tax_nonneg"),
        CheckConstraint(
            "total_amount >= 0 AND sales_amount + tax_amount = total_amount",
            name="ck_tw_tax_vouchers_total_sum",
        ),
        CheckConstraint("reclass_seq >= 0", name="ck_tw_tax_vouchers_reclass_seq_nonneg"),
        CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_tw_tax_vouchers_voided_at_consistency",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    voucher_no: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[TaxDirection] = mapped_column(
        Enum(TaxDirection, name="tw_tax_direction", native_enum=True),
        nullable=False,
    )
    roc_year_month: Mapped[str] = mapped_column(String(5), nullable=False)
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    format_code: Mapped[str] = mapped_column(String(2), nullable=False)
    tax_type: Mapped[TaxType] = mapped_column(
        Enum(TaxType, name="tw_tax_type", native_enum=True),
        nullable=False,
    )
    deduction_code: Mapped[str | None] = mapped_column(String(1), nullable=True)
    gui_number: Mapped[str | None] = mapped_column(String(10), nullable=True)
    other_cert_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    counterparty_tax_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    counterparty_name: Mapped[str] = mapped_column(String(255), nullable=False)
    sales_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    is_allowance: Mapped[bool] = mapped_column(SQLBoolean, nullable=False, server_default="false")
    source_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    status: Mapped[TaxVoucherStatus] = mapped_column(
        Enum(TaxVoucherStatus, name="tw_tax_voucher_status", native_enum=True),
        nullable=False,
    )
    vat_journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("journal_entries.id", ondelete="RESTRICT"), nullable=True
    )
    reclass_seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TwTaxDeclaration(Base, TenantScopedMixin, TimestampAuditMixin):
    __tablename__ = "tw_tax_declarations"
    __table_args__ = (
        UniqueConstraint("company_id", "roc_year_month", name="uq_tw_tax_declarations_company_ym"),
        CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_tax_declarations_roc_ym",
        ),
        CheckConstraint(r"seller_tax_id ~ '^\d{8}$'", name="ck_tw_tax_declarations_seller_ban"),
        CheckConstraint(
            r"tax_registration_no ~ '^\d{9}$'", name="ck_tw_tax_declarations_tax_reg_no"
        ),
        CheckConstraint("previous_offset_tax >= 0", name="ck_tw_tax_declarations_prev_offset"),
        CheckConstraint(
            "output_taxable_sales >= 0 AND output_zero_rated_sales >= 0 AND "
            "output_exempt_sales >= 0 AND output_allowance_sales >= 0 AND "
            "output_tax >= 0 AND output_allowance_tax >= 0 AND "
            "input_deductible_goods_amount >= 0 AND input_deductible_assets_amount >= 0 AND "
            "input_deductible_allowance_amount >= 0 AND input_deductible_tax >= 0 AND "
            "input_allowance_tax >= 0",
            name="ck_tw_tax_declarations_buckets_nonneg",
        ),
        CheckConstraint("net_tax_payable >= 0", name="ck_tw_tax_declarations_net_payable"),
        CheckConstraint(
            "carry_forward_offset_tax >= 0", name="ck_tw_tax_declarations_carry_forward"
        ),
        CheckConstraint(
            "(status = 'FINALIZED') = (finalized_at IS NOT NULL)",
            name="ck_tw_tax_declarations_finalized_consistency",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    roc_year_month: Mapped[str] = mapped_column(String(5), nullable=False)
    status: Mapped[TaxDeclarationStatus] = mapped_column(
        Enum(TaxDeclarationStatus, name="tw_tax_declaration_status", native_enum=True),
        nullable=False,
    )
    seller_tax_id: Mapped[str] = mapped_column(String(8), nullable=False)
    tax_registration_no: Mapped[str] = mapped_column(String(9), nullable=False)
    previous_offset_tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False, server_default="0")
    output_taxable_sales: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    output_zero_rated_sales: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    output_exempt_sales: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    output_allowance_sales: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    output_tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    output_allowance_tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    input_deductible_goods_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    input_deductible_assets_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    input_deductible_allowance_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    input_deductible_tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    input_allowance_tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    net_tax_payable: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    carry_forward_offset_tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    summary_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    media_txt_content: Mapped[str] = mapped_column(Text, nullable=False)
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finalized_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
