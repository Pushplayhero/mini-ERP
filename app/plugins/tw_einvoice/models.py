"""tw_einvoice SQLAlchemy ORM models (ADR-019).

All 7 tables inherit `TenantScopedMixin` (fail-closed ORM filtering) and are
protected by forced PostgreSQL Row-Level Security (`tenant_isolation_policy`
from migration 0020).
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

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
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base, CustomDataMixin, TimestampAuditMixin
from app.core.tenancy import TenantScopedMixin

AMOUNT = Numeric(20, 6)


class EInvoiceGatewayMode(str, enum.Enum):
    TURNKEY_OUTBOX = "turnkey_outbox"
    MOCK_VAC = "mock_vac"


class EInvoiceTaxType(str, enum.Enum):
    TAXABLE = "taxable"
    ZERO_RATED = "zero_rated"
    EXEMPT = "exempt"
    SPECIAL = "special"


class EInvoiceCarrierType(str, enum.Enum):
    NONE = "none"
    MOBILE_BARCODE = "mobile_barcode"
    CDC_BARCODE = "cdc_barcode"
    LOVE_CODE = "love_code"
    PAPER_B2B = "paper_b2b"


class EInvoiceDocStatus(str, enum.Enum):
    ISSUED = "issued"
    VOIDED = "voided"


class EInvoiceAllowanceStatus(str, enum.Enum):
    ISSUED = "issued"
    VOIDED = "voided"


class EInvoiceXmlMessageType(str, enum.Enum):
    F0401 = "F0401"
    F0501 = "F0501"
    G0401 = "G0401"
    G0501 = "G0501"


class EInvoiceTransmissionStatus(str, enum.Enum):
    GENERATED = "generated"
    TRANSMITTED = "transmitted"
    FAILED = "failed"


class TwEInvoiceGatewayConfig(Base, TenantScopedMixin, TimestampAuditMixin):
    __tablename__ = "tw_einvoice_gateway_configs"
    __table_args__ = (
        UniqueConstraint("company_id", name="uq_tw_einvoice_gateway_configs_company"),
        CheckConstraint(r"seller_tax_id ~ '^\d{8}$'", name="ck_tw_einvoice_gw_seller_tax_id"),
        CheckConstraint("length(btrim(seller_name)) > 0", name="ck_tw_einvoice_gw_seller_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    seller_tax_id: Mapped[str] = mapped_column(String(8), nullable=False)
    seller_name: Mapped[str] = mapped_column(String(255), nullable=False)
    seller_address: Mapped[str] = mapped_column(String(255), nullable=False, server_default="")
    gateway_mode: Mapped[EInvoiceGatewayMode] = mapped_column(
        Enum(EInvoiceGatewayMode, name="tw_einvoice_gateway_mode", native_enum=True),
        nullable=False,
        server_default=EInvoiceGatewayMode.TURNKEY_OUTBOX.name,
    )
    turnkey_routing_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    api_endpoint: Mapped[str | None] = mapped_column(String(512), nullable=True)
    encrypted_api_secret: Mapped[str | None] = mapped_column(Text, nullable=True)


class TwEInvoiceTrack(Base, TenantScopedMixin, TimestampAuditMixin):
    __tablename__ = "tw_einvoice_tracks"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "roc_year_month",
            "track_prefix",
            "start_no",
            name="uq_tw_einvoice_tracks_range",
        ),
        CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_einvoice_tracks_roc_ym",
        ),
        CheckConstraint(r"track_prefix ~ '^[A-Z]{2}$'", name="ck_tw_einvoice_tracks_prefix"),
        CheckConstraint(
            "start_no >= 0 AND start_no <= 99999999", name="ck_tw_einvoice_tracks_start_bounds"
        ),
        CheckConstraint(
            "end_no >= start_no AND end_no <= 99999999", name="ck_tw_einvoice_tracks_end_bounds"
        ),
        CheckConstraint(
            "next_no >= start_no AND next_no <= end_no + 1",
            name="ck_tw_einvoice_tracks_next_bounds",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    roc_year_month: Mapped[str] = mapped_column(String(5), nullable=False)
    track_prefix: Mapped[str] = mapped_column(String(2), nullable=False)
    start_no: Mapped[int] = mapped_column(Integer, nullable=False)
    end_no: Mapped[int] = mapped_column(Integer, nullable=False)
    next_no: Mapped[int] = mapped_column(Integer, nullable=False)
    last_issued_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(SQLBoolean, nullable=False, server_default="true")


class TwEInvoiceDocument(Base, TenantScopedMixin, TimestampAuditMixin, CustomDataMixin):
    __tablename__ = "tw_einvoice_documents"
    __table_args__ = (
        UniqueConstraint("company_id", "gui_number", name="uq_tw_einvoice_docs_company_gui"),
        Index("ix_tw_einvoice_documents_track_id", "track_id"),
        Index(
            "uq_tw_einvoice_docs_ar_invoice_live",
            "company_id",
            "receivables_invoice_id",
            unique=True,
            postgresql_where=text("receivables_invoice_id IS NOT NULL AND status != 'VOIDED'"),
        ),
        CheckConstraint(r"gui_number ~ '^[A-Z]{2}\d{8}$'", name="ck_tw_einvoice_docs_gui_fmt"),
        CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_einvoice_docs_roc_ym",
        ),
        CheckConstraint(r"seller_tax_id ~ '^\d{8}$'", name="ck_tw_einvoice_docs_seller_ban"),
        CheckConstraint(
            r"buyer_tax_id IS NULL OR buyer_tax_id ~ '^\d{8}$'",
            name="ck_tw_einvoice_docs_buyer_ban",
        ),
        CheckConstraint("length(btrim(buyer_name)) > 0", name="ck_tw_einvoice_docs_buyer_name"),
        CheckConstraint("sales_amount >= 0", name="ck_tw_einvoice_docs_sales_nonneg"),
        CheckConstraint("tax_amount >= 0", name="ck_tw_einvoice_docs_tax_nonneg"),
        CheckConstraint(
            "total_amount > 0 AND sales_amount + tax_amount = total_amount",
            name="ck_tw_einvoice_docs_total_sum",
        ),
        CheckConstraint("print_mark IN ('Y', 'N')", name="ck_tw_einvoice_docs_print_mark"),
        CheckConstraint(r"random_number ~ '^\d{4}$'", name="ck_tw_einvoice_docs_random_number"),
        CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_tw_einvoice_docs_voided_at_consistency",
        ),
        CheckConstraint(
            "(carrier_type = 'LOVE_CODE') = (love_code IS NOT NULL) AND "
            r"(carrier_type != 'LOVE_CODE' OR "
            r"(buyer_tax_id IS NULL AND print_mark = 'N' AND love_code ~ '^\d{3,7}$'))",
            name="ck_tw_einvoice_docs_love_code_rules",
        ),
        CheckConstraint(
            "(carrier_type IN ('MOBILE_BARCODE', 'CDC_BARCODE')) = (carrier_id IS NOT NULL) AND "
            "(carrier_type NOT IN ('MOBILE_BARCODE', 'CDC_BARCODE') OR "
            "(buyer_tax_id IS NULL AND print_mark = 'N'))",
            name="ck_tw_einvoice_docs_carrier_rules",
        ),
        CheckConstraint(
            "(carrier_type != 'PAPER_B2B' OR buyer_tax_id IS NOT NULL) AND "
            "(buyer_tax_id IS NOT NULL OR carrier_type != 'NONE' OR print_mark = 'Y')",
            name="ck_tw_einvoice_docs_b2b_b2c_print_rules",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    track_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tw_einvoice_tracks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    receivables_invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("invoices.id", ondelete="RESTRICT"), nullable=True
    )
    gui_number: Mapped[str] = mapped_column(String(10), nullable=False)
    roc_year_month: Mapped[str] = mapped_column(String(5), nullable=False)
    issued_date: Mapped[date] = mapped_column(Date, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    seller_tax_id: Mapped[str] = mapped_column(String(8), nullable=False)
    seller_name: Mapped[str] = mapped_column(String(255), nullable=False)
    buyer_tax_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    buyer_name: Mapped[str] = mapped_column(String(255), nullable=False)
    tax_type: Mapped[EInvoiceTaxType] = mapped_column(
        Enum(EInvoiceTaxType, name="tw_einvoice_tax_type", native_enum=True),
        nullable=False,
    )
    sales_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    carrier_type: Mapped[EInvoiceCarrierType] = mapped_column(
        Enum(EInvoiceCarrierType, name="tw_einvoice_carrier_type", native_enum=True),
        nullable=False,
    )
    carrier_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    love_code: Mapped[str | None] = mapped_column(String(7), nullable=True)
    print_mark: Mapped[str] = mapped_column(String(1), nullable=False)
    random_number: Mapped[str] = mapped_column(String(4), nullable=False)
    status: Mapped[EInvoiceDocStatus] = mapped_column(
        Enum(EInvoiceDocStatus, name="tw_einvoice_doc_status", native_enum=True),
        nullable=False,
    )
    void_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    lines: Mapped[list[TwEInvoiceLine]] = relationship(
        back_populates="document", order_by="TwEInvoiceLine.line_no", cascade="all, delete-orphan"
    )


class TwEInvoiceLine(Base, TenantScopedMixin):
    __tablename__ = "tw_einvoice_lines"
    __table_args__ = (
        UniqueConstraint("document_id", "line_no", name="uq_tw_einvoice_lines_doc_line"),
        CheckConstraint("line_no >= 1", name="ck_tw_einvoice_lines_line_no_positive"),
        CheckConstraint("qty > 0", name="ck_tw_einvoice_lines_qty_positive"),
        CheckConstraint("unit_price >= 0", name="ck_tw_einvoice_lines_unit_price_nonneg"),
        CheckConstraint("amount >= 0", name="ck_tw_einvoice_lines_amount_nonneg"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tw_einvoice_documents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(String(256), nullable=False)
    qty: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(16), nullable=True)
    unit_price: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    document: Mapped[TwEInvoiceDocument] = relationship(back_populates="lines")


class TwEInvoiceAllowance(Base, TenantScopedMixin, TimestampAuditMixin):
    __tablename__ = "tw_einvoice_allowances"
    __table_args__ = (
        UniqueConstraint("company_id", "allowance_no", name="uq_tw_einvoice_allowances_company_no"),
        Index("ix_tw_einvoice_allowances_document_id", "document_id"),
        CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_einvoice_allowances_roc_ym",
        ),
        CheckConstraint("allowance_type IN ('1', '2')", name="ck_tw_einvoice_allowances_type"),
        CheckConstraint("sales_amount >= 0", name="ck_tw_einvoice_allowances_sales_nonneg"),
        CheckConstraint("tax_amount >= 0", name="ck_tw_einvoice_allowances_tax_nonneg"),
        CheckConstraint(
            "total_amount > 0 AND sales_amount + tax_amount = total_amount",
            name="ck_tw_einvoice_allowances_total_sum",
        ),
        CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_tw_einvoice_allowances_voided_at_consistency",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tw_einvoice_documents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    allowance_no: Mapped[str] = mapped_column(String(24), nullable=False)
    allowance_date: Mapped[date] = mapped_column(Date, nullable=False)
    roc_year_month: Mapped[str] = mapped_column(String(5), nullable=False)
    allowance_type: Mapped[str] = mapped_column(String(1), nullable=False, server_default="2")
    tax_type: Mapped[EInvoiceTaxType] = mapped_column(
        Enum(EInvoiceTaxType, name="tw_einvoice_tax_type", native_enum=True),
        nullable=False,
    )
    sales_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    status: Mapped[EInvoiceAllowanceStatus] = mapped_column(
        Enum(EInvoiceAllowanceStatus, name="tw_einvoice_allowance_status", native_enum=True),
        nullable=False,
    )
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    void_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    lines: Mapped[list[TwEInvoiceAllowanceLine]] = relationship(
        back_populates="allowance",
        order_by="TwEInvoiceAllowanceLine.line_no",
        cascade="all, delete-orphan",
    )


class TwEInvoiceAllowanceLine(Base, TenantScopedMixin):
    __tablename__ = "tw_einvoice_allowance_lines"
    __table_args__ = (
        UniqueConstraint("allowance_id", "line_no", name="uq_tw_einvoice_allowance_lines_no"),
        CheckConstraint("line_no >= 1", name="ck_tw_einvoice_allowance_lines_no_positive"),
        CheckConstraint("qty > 0", name="ck_tw_einvoice_allowance_lines_qty_positive"),
        CheckConstraint("unit_price >= 0", name="ck_tw_einvoice_allowance_lines_price_nonneg"),
        CheckConstraint("amount >= 0", name="ck_tw_einvoice_allowance_lines_amount_nonneg"),
        CheckConstraint("tax >= 0", name="ck_tw_einvoice_allowance_lines_tax_nonneg"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    allowance_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tw_einvoice_allowances.id", ondelete="RESTRICT"),
        nullable=False,
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(String(256), nullable=False)
    qty: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    allowance: Mapped[TwEInvoiceAllowance] = relationship(back_populates="lines")


class TwEInvoiceTransmission(Base, TenantScopedMixin):
    __tablename__ = "tw_einvoice_transmissions"
    __table_args__ = (
        Index("ix_tw_einvoice_transmissions_document_id", "document_id"),
        Index("ix_tw_einvoice_transmissions_allowance_id", "allowance_id"),
        CheckConstraint(
            "(document_id IS NOT NULL) <> (allowance_id IS NOT NULL)",
            name="ck_tw_einvoice_tx_single_target",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tw_einvoice_documents.id", ondelete="RESTRICT"),
        nullable=True,
    )
    allowance_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("tw_einvoice_allowances.id", ondelete="RESTRICT"),
        nullable=True,
    )
    message_type: Mapped[EInvoiceXmlMessageType] = mapped_column(
        Enum(EInvoiceXmlMessageType, name="tw_einvoice_xml_message_type", native_enum=True),
        nullable=False,
    )
    status: Mapped[EInvoiceTransmissionStatus] = mapped_column(
        Enum(EInvoiceTransmissionStatus, name="tw_einvoice_tx_status", native_enum=True),
        nullable=False,
    )
    xml_payload: Mapped[str] = mapped_column(Text, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    gateway_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    transmitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
