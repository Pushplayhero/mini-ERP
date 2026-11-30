"""phase4_taiwan_localization: tw_einvoice, tw_tax, tw_reports tables, perms & RLS (ADR-019)

Revision ID: e4f5a6b7c8d9
Revises: d3e4f5a6b7c8
Create Date: 2026-11-25 16:00:00.000000

Creates:
- Native PostgreSQL enums for `tw_einvoice`, `tw_tax`, and `tw_reports`
- 10 tenant-scoped localization tables:
  `tw_einvoice_gateway_configs`, `tw_einvoice_tracks`, `tw_einvoice_documents`,
  `tw_einvoice_lines`, `tw_einvoice_allowances`, `tw_einvoice_allowance_lines`,
  `tw_einvoice_transmissions`, `tw_tax_vouchers`, `tw_tax_declarations`,
  `tw_report_account_mappings`
- Enables and forces PostgreSQL Row-Level Security (`tenant_isolation_policy`) and grants
  DML privileges to `mini_erp_app` across all 10 new single-tenant tables (`44 -> 54`).
- Seeds 11 canonical permissions (`90 -> 101`) granted to `admin`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e4f5a6b7c8d9"
down_revision: str | None = "d3e4f5a6b7c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSIONS_CATALOG: list[dict[str, str]] = [
    {
        "code": "tw_einvoice.config.manage",
        "description": "Manage Taiwan e-invoice seller profile and encrypted gateway secrets.",
    },
    {
        "code": "tw_einvoice.track.read",
        "description": "View Taiwan e-invoice tracks in the active company.",
    },
    {
        "code": "tw_einvoice.track.manage",
        "description": "Create and manage Taiwan e-invoice tracks in the active company.",
    },
    {
        "code": "tw_einvoice.document.read",
        "description": "View Taiwan e-invoices, allowances, and MIG 4.0 XML transmissions.",
    },
    {
        "code": "tw_einvoice.document.manage",
        "description": "Issue, void, transmit Taiwan e-invoices and allowances.",
    },
    {
        "code": "tw_tax.voucher.read",
        "description": "View Taiwan VAT input and output tax vouchers in the active company.",
    },
    {
        "code": "tw_tax.voucher.manage",
        "description": "Create and adjust Taiwan VAT tax vouchers in the active company.",
    },
    {
        "code": "tw_tax.declaration.read",
        "description": "Preview and export Taiwan 401 VAT declarations and media TXT files.",
    },
    {
        "code": "tw_tax.declaration.manage",
        "description": "Finalize and lock bi-monthly Taiwan 401 VAT declarations.",
    },
    {
        "code": "tw_reports.report.read",
        "description": "Generate Taiwan EAS and T-IFRS statements and GL audit exports.",
    },
    {
        "code": "tw_reports.mapping.manage",
        "description": "Configure tenant account mapping overrides for Taiwan financial reports.",
    },
]

NEW_RLS_TENANT_TABLES: tuple[str, ...] = (
    "tw_einvoice_gateway_configs",
    "tw_einvoice_tracks",
    "tw_einvoice_documents",
    "tw_einvoice_lines",
    "tw_einvoice_allowances",
    "tw_einvoice_allowance_lines",
    "tw_einvoice_transmissions",
    "tw_tax_vouchers",
    "tw_tax_declarations",
    "tw_report_account_mappings",
)

_ENUM_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("tw_einvoice_gateway_mode", ("TURNKEY_OUTBOX", "MOCK_VAC")),
    ("tw_einvoice_tax_type", ("TAXABLE", "ZERO_RATED", "EXEMPT", "SPECIAL")),
    (
        "tw_einvoice_carrier_type",
        ("NONE", "MOBILE_BARCODE", "CDC_BARCODE", "LOVE_CODE", "PAPER_B2B"),
    ),
    ("tw_einvoice_doc_status", ("ISSUED", "VOIDED")),
    ("tw_einvoice_allowance_status", ("ISSUED", "VOIDED")),
    ("tw_einvoice_xml_message_type", ("F0401", "F0501", "G0401", "G0501")),
    ("tw_einvoice_tx_status", ("GENERATED", "TRANSMITTED", "FAILED")),
    ("tw_tax_direction", ("OUTPUT", "INPUT")),
    ("tw_tax_type", ("TAXABLE", "ZERO_RATED", "EXEMPT", "SPECIAL")),
    ("tw_tax_voucher_status", ("ACTIVE", "VOIDED")),
    ("tw_tax_declaration_status", ("DRAFT", "FINALIZED")),
    ("tw_report_standard", ("EAS", "T_IFRS")),
)


def _enum_col(name: str, values: tuple[str, ...]) -> postgresql.ENUM:
    return postgresql.ENUM(*values, name=name, create_type=False)


def _create_tw_einvoice_core_tables() -> None:
    op.create_table(
        "tw_einvoice_gateway_configs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("seller_tax_id", sa.String(length=8), nullable=False),
        sa.Column("seller_name", sa.String(length=255), nullable=False),
        sa.Column("seller_address", sa.String(length=255), server_default="", nullable=False),
        sa.Column(
            "gateway_mode",
            _enum_col("tw_einvoice_gateway_mode", ("TURNKEY_OUTBOX", "MOCK_VAC")),
            server_default="TURNKEY_OUTBOX",
            nullable=False,
        ),
        sa.Column("turnkey_routing_id", sa.String(length=64), nullable=True),
        sa.Column("api_endpoint", sa.String(length=512), nullable=True),
        sa.Column("encrypted_api_secret", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(r"seller_tax_id ~ '^\d{8}$'", name="ck_tw_einvoice_gw_seller_tax_id"),
        sa.CheckConstraint("length(btrim(seller_name)) > 0", name="ck_tw_einvoice_gw_seller_name"),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_id", name="uq_tw_einvoice_gateway_configs_company"),
    )
    op.create_index(
        op.f("ix_tw_einvoice_gateway_configs_company_id"),
        "tw_einvoice_gateway_configs",
        ["company_id"],
        unique=False,
    )

    op.create_table(
        "tw_einvoice_tracks",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("roc_year_month", sa.String(length=5), nullable=False),
        sa.Column("track_prefix", sa.String(length=2), nullable=False),
        sa.Column("start_no", sa.Integer(), nullable=False),
        sa.Column("end_no", sa.Integer(), nullable=False),
        sa.Column("next_no", sa.Integer(), nullable=False),
        sa.Column("last_issued_date", sa.Date(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_einvoice_tracks_roc_ym",
        ),
        sa.CheckConstraint(r"track_prefix ~ '^[A-Z]{2}$'", name="ck_tw_einvoice_tracks_prefix"),
        sa.CheckConstraint(
            "start_no >= 0 AND start_no <= 99999999",
            name="ck_tw_einvoice_tracks_start_bounds",
        ),
        sa.CheckConstraint(
            "end_no >= start_no AND end_no <= 99999999",
            name="ck_tw_einvoice_tracks_end_bounds",
        ),
        sa.CheckConstraint(
            "next_no >= start_no AND next_no <= end_no + 1",
            name="ck_tw_einvoice_tracks_next_bounds",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "company_id",
            "roc_year_month",
            "track_prefix",
            "start_no",
            name="uq_tw_einvoice_tracks_range",
        ),
    )
    op.create_index(
        op.f("ix_tw_einvoice_tracks_company_id"),
        "tw_einvoice_tracks",
        ["company_id"],
        unique=False,
    )

    op.create_table(
        "tw_einvoice_documents",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("track_id", sa.UUID(), nullable=False),
        sa.Column("receivables_invoice_id", sa.UUID(), nullable=True),
        sa.Column("gui_number", sa.String(length=10), nullable=False),
        sa.Column("roc_year_month", sa.String(length=5), nullable=False),
        sa.Column("issued_date", sa.Date(), nullable=False),
        sa.Column(
            "issued_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("seller_tax_id", sa.String(length=8), nullable=False),
        sa.Column("seller_name", sa.String(length=255), nullable=False),
        sa.Column("buyer_tax_id", sa.String(length=8), nullable=True),
        sa.Column("buyer_name", sa.String(length=255), nullable=False),
        sa.Column(
            "tax_type",
            _enum_col("tw_einvoice_tax_type", ("TAXABLE", "ZERO_RATED", "EXEMPT", "SPECIAL")),
            nullable=False,
        ),
        sa.Column("sales_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("tax_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("total_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column(
            "carrier_type",
            _enum_col(
                "tw_einvoice_carrier_type",
                ("NONE", "MOBILE_BARCODE", "CDC_BARCODE", "LOVE_CODE", "PAPER_B2B"),
            ),
            nullable=False,
        ),
        sa.Column("carrier_id", sa.String(length=64), nullable=True),
        sa.Column("love_code", sa.String(length=7), nullable=True),
        sa.Column("print_mark", sa.String(length=1), nullable=False),
        sa.Column("random_number", sa.String(length=4), nullable=False),
        sa.Column(
            "status",
            _enum_col("tw_einvoice_doc_status", ("ISSUED", "VOIDED")),
            nullable=False,
        ),
        sa.Column("void_reason", sa.String(length=200), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "custom_data",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(r"gui_number ~ '^[A-Z]{2}\d{8}$'", name="ck_tw_einvoice_docs_gui_fmt"),
        sa.CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_einvoice_docs_roc_ym",
        ),
        sa.CheckConstraint(r"seller_tax_id ~ '^\d{8}$'", name="ck_tw_einvoice_docs_seller_ban"),
        sa.CheckConstraint(
            r"buyer_tax_id IS NULL OR buyer_tax_id ~ '^\d{8}$'",
            name="ck_tw_einvoice_docs_buyer_ban",
        ),
        sa.CheckConstraint("length(btrim(buyer_name)) > 0", name="ck_tw_einvoice_docs_buyer_name"),
        sa.CheckConstraint("sales_amount >= 0", name="ck_tw_einvoice_docs_sales_nonneg"),
        sa.CheckConstraint("tax_amount >= 0", name="ck_tw_einvoice_docs_tax_nonneg"),
        sa.CheckConstraint(
            "total_amount > 0 AND sales_amount + tax_amount = total_amount",
            name="ck_tw_einvoice_docs_total_sum",
        ),
        sa.CheckConstraint("print_mark IN ('Y', 'N')", name="ck_tw_einvoice_docs_print_mark"),
        sa.CheckConstraint(r"random_number ~ '^\d{4}$'", name="ck_tw_einvoice_docs_random_number"),
        sa.CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_tw_einvoice_docs_voided_at_consistency",
        ),
        sa.CheckConstraint(
            "(carrier_type = 'LOVE_CODE') = (love_code IS NOT NULL) AND "
            r"(carrier_type != 'LOVE_CODE' OR "
            r"(buyer_tax_id IS NULL AND print_mark = 'N' AND love_code ~ '^\d{3,7}$'))",
            name="ck_tw_einvoice_docs_love_code_rules",
        ),
        sa.CheckConstraint(
            "(carrier_type IN ('MOBILE_BARCODE', 'CDC_BARCODE')) = (carrier_id IS NOT NULL) AND "
            "(carrier_type NOT IN ('MOBILE_BARCODE', 'CDC_BARCODE') OR "
            "(buyer_tax_id IS NULL AND print_mark = 'N'))",
            name="ck_tw_einvoice_docs_carrier_rules",
        ),
        sa.CheckConstraint(
            "(carrier_type != 'PAPER_B2B' OR buyer_tax_id IS NOT NULL) AND "
            "(buyer_tax_id IS NOT NULL OR carrier_type != 'NONE' OR print_mark = 'Y')",
            name="ck_tw_einvoice_docs_b2b_b2c_print_rules",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["track_id"], ["tw_einvoice_tracks.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["receivables_invoice_id"], ["invoices.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_id", "gui_number", name="uq_tw_einvoice_docs_company_gui"),
    )
    op.create_index(
        op.f("ix_tw_einvoice_documents_company_id"),
        "tw_einvoice_documents",
        ["company_id"],
        unique=False,
    )
    op.create_index(
        "ix_tw_einvoice_documents_track_id",
        "tw_einvoice_documents",
        ["track_id"],
        unique=False,
    )
    op.create_index(
        "uq_tw_einvoice_docs_ar_invoice_live",
        "tw_einvoice_documents",
        ["company_id", "receivables_invoice_id"],
        unique=True,
        postgresql_where=sa.text("receivables_invoice_id IS NOT NULL AND status != 'VOIDED'"),
    )


def _create_tw_einvoice_detail_tables() -> None:
    op.create_table(
        "tw_einvoice_lines",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("description", sa.String(length=256), nullable=False),
        sa.Column("qty", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("unit", sa.String(length=16), nullable=True),
        sa.Column("unit_price", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("line_no >= 1", name="ck_tw_einvoice_lines_line_no_positive"),
        sa.CheckConstraint("qty > 0", name="ck_tw_einvoice_lines_qty_positive"),
        sa.CheckConstraint("unit_price >= 0", name="ck_tw_einvoice_lines_unit_price_nonneg"),
        sa.CheckConstraint("amount >= 0", name="ck_tw_einvoice_lines_amount_nonneg"),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["document_id"], ["tw_einvoice_documents.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "line_no", name="uq_tw_einvoice_lines_doc_line"),
    )
    op.create_index(
        op.f("ix_tw_einvoice_lines_company_id"),
        "tw_einvoice_lines",
        ["company_id"],
        unique=False,
    )

    op.create_table(
        "tw_einvoice_allowances",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("allowance_no", sa.String(length=24), nullable=False),
        sa.Column("allowance_date", sa.Date(), nullable=False),
        sa.Column("roc_year_month", sa.String(length=5), nullable=False),
        sa.Column("allowance_type", sa.String(length=1), server_default="2", nullable=False),
        sa.Column(
            "tax_type",
            _enum_col("tw_einvoice_tax_type", ("TAXABLE", "ZERO_RATED", "EXEMPT", "SPECIAL")),
            nullable=False,
        ),
        sa.Column("sales_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("tax_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("total_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column(
            "status",
            _enum_col("tw_einvoice_allowance_status", ("ISSUED", "VOIDED")),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=200), nullable=True),
        sa.Column("void_reason", sa.String(length=200), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_einvoice_allowances_roc_ym",
        ),
        sa.CheckConstraint("allowance_type IN ('1', '2')", name="ck_tw_einvoice_allowances_type"),
        sa.CheckConstraint("sales_amount >= 0", name="ck_tw_einvoice_allowances_sales_nonneg"),
        sa.CheckConstraint("tax_amount >= 0", name="ck_tw_einvoice_allowances_tax_nonneg"),
        sa.CheckConstraint(
            "total_amount > 0 AND sales_amount + tax_amount = total_amount",
            name="ck_tw_einvoice_allowances_total_sum",
        ),
        sa.CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_tw_einvoice_allowances_voided_at_consistency",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["document_id"], ["tw_einvoice_documents.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "company_id", "allowance_no", name="uq_tw_einvoice_allowances_company_no"
        ),
    )
    op.create_index(
        op.f("ix_tw_einvoice_allowances_company_id"),
        "tw_einvoice_allowances",
        ["company_id"],
        unique=False,
    )
    op.create_index(
        "ix_tw_einvoice_allowances_document_id",
        "tw_einvoice_allowances",
        ["document_id"],
        unique=False,
    )

    op.create_table(
        "tw_einvoice_allowance_lines",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("allowance_id", sa.UUID(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("description", sa.String(length=256), nullable=False),
        sa.Column("qty", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("tax", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("line_no >= 1", name="ck_tw_einvoice_allowance_lines_no_positive"),
        sa.CheckConstraint("qty > 0", name="ck_tw_einvoice_allowance_lines_qty_positive"),
        sa.CheckConstraint("unit_price >= 0", name="ck_tw_einvoice_allowance_lines_price_nonneg"),
        sa.CheckConstraint("amount >= 0", name="ck_tw_einvoice_allowance_lines_amount_nonneg"),
        sa.CheckConstraint("tax >= 0", name="ck_tw_einvoice_allowance_lines_tax_nonneg"),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["allowance_id"], ["tw_einvoice_allowances.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("allowance_id", "line_no", name="uq_tw_einvoice_allowance_lines_no"),
    )
    op.create_index(
        op.f("ix_tw_einvoice_allowance_lines_company_id"),
        "tw_einvoice_allowance_lines",
        ["company_id"],
        unique=False,
    )

    op.create_table(
        "tw_einvoice_transmissions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=True),
        sa.Column("allowance_id", sa.UUID(), nullable=True),
        sa.Column(
            "message_type",
            _enum_col("tw_einvoice_xml_message_type", ("F0401", "F0501", "G0401", "G0501")),
            nullable=False,
        ),
        sa.Column(
            "status",
            _enum_col("tw_einvoice_tx_status", ("GENERATED", "TRANSMITTED", "FAILED")),
            nullable=False,
        ),
        sa.Column("xml_payload", sa.Text(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("gateway_ref", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("transmitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            "(document_id IS NOT NULL) <> (allowance_id IS NOT NULL)",
            name="ck_tw_einvoice_tx_single_target",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["document_id"], ["tw_einvoice_documents.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["allowance_id"], ["tw_einvoice_allowances.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_tw_einvoice_transmissions_company_id"),
        "tw_einvoice_transmissions",
        ["company_id"],
        unique=False,
    )
    op.create_index(
        "ix_tw_einvoice_transmissions_document_id",
        "tw_einvoice_transmissions",
        ["document_id"],
        unique=False,
    )
    op.create_index(
        "ix_tw_einvoice_transmissions_allowance_id",
        "tw_einvoice_transmissions",
        ["allowance_id"],
        unique=False,
    )


def _create_tw_tax_and_reports_tables() -> None:
    op.create_table(
        "tw_tax_vouchers",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("voucher_no", sa.String(length=32), nullable=False),
        sa.Column(
            "direction",
            _enum_col("tw_tax_direction", ("OUTPUT", "INPUT")),
            nullable=False,
        ),
        sa.Column("roc_year_month", sa.String(length=5), nullable=False),
        sa.Column("voucher_date", sa.Date(), nullable=False),
        sa.Column("format_code", sa.String(length=2), nullable=False),
        sa.Column(
            "tax_type",
            _enum_col("tw_tax_type", ("TAXABLE", "ZERO_RATED", "EXEMPT", "SPECIAL")),
            nullable=False,
        ),
        sa.Column("deduction_code", sa.String(length=1), nullable=True),
        sa.Column("gui_number", sa.String(length=10), nullable=True),
        sa.Column("other_cert_no", sa.String(length=64), nullable=True),
        sa.Column("counterparty_tax_id", sa.String(length=8), nullable=True),
        sa.Column("counterparty_name", sa.String(length=255), nullable=False),
        sa.Column("sales_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("tax_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("total_amount", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("is_allowance", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("source_type", sa.String(length=64), nullable=True),
        sa.Column("source_id", sa.UUID(), nullable=True),
        sa.Column(
            "status",
            _enum_col("tw_tax_voucher_status", ("ACTIVE", "VOIDED")),
            nullable=False,
        ),
        sa.Column("vat_journal_entry_id", sa.UUID(), nullable=True),
        sa.Column("reclass_seq", sa.Integer(), server_default="0", nullable=False),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "custom_data",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_tax_vouchers_roc_ym",
        ),
        sa.CheckConstraint(
            "(direction = 'INPUT' AND format_code IN "
            "('21','22','23','24','25','26','27','28','29')) OR "
            "(direction = 'OUTPUT' AND format_code IN ('31','32','33','34','35','36'))",
            name="ck_tw_tax_vouchers_format_code",
        ),
        sa.CheckConstraint(
            "deduction_code IS NULL OR deduction_code IN ('1','2','3','4')",
            name="ck_tw_tax_vouchers_deduction_code",
        ),
        sa.CheckConstraint(
            "(direction = 'INPUT') = (deduction_code IS NOT NULL)",
            name="ck_tw_tax_vouchers_input_requires_deduction",
        ),
        sa.CheckConstraint(
            r"gui_number IS NULL OR gui_number ~ '^[A-Z]{2}\d{8}$'",
            name="ck_tw_tax_vouchers_gui_fmt",
        ),
        sa.CheckConstraint(
            r"counterparty_tax_id IS NULL OR counterparty_tax_id ~ '^\d{8}$'",
            name="ck_tw_tax_vouchers_counterparty_ban",
        ),
        sa.CheckConstraint("sales_amount >= 0", name="ck_tw_tax_vouchers_sales_nonneg"),
        sa.CheckConstraint("tax_amount >= 0", name="ck_tw_tax_vouchers_tax_nonneg"),
        sa.CheckConstraint(
            "total_amount >= 0 AND sales_amount + tax_amount = total_amount",
            name="ck_tw_tax_vouchers_total_sum",
        ),
        sa.CheckConstraint("reclass_seq >= 0", name="ck_tw_tax_vouchers_reclass_seq_nonneg"),
        sa.CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_tw_tax_vouchers_voided_at_consistency",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["vat_journal_entry_id"], ["journal_entries.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_id", "voucher_no", name="uq_tw_tax_vouchers_company_no"),
    )
    op.create_index(
        op.f("ix_tw_tax_vouchers_company_id"),
        "tw_tax_vouchers",
        ["company_id"],
        unique=False,
    )
    op.create_index(
        "ix_tw_tax_vouchers_company_roc_ym",
        "tw_tax_vouchers",
        ["company_id", "roc_year_month"],
        unique=False,
    )
    op.create_index(
        "uq_tw_tax_vouchers_source_live",
        "tw_tax_vouchers",
        ["company_id", "source_type", "source_id"],
        unique=True,
        postgresql_where=sa.text(
            "source_type IS NOT NULL AND source_id IS NOT NULL AND status != 'VOIDED'"
        ),
    )

    op.create_table(
        "tw_tax_declarations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("roc_year_month", sa.String(length=5), nullable=False),
        sa.Column(
            "status",
            _enum_col("tw_tax_declaration_status", ("DRAFT", "FINALIZED")),
            nullable=False,
        ),
        sa.Column("seller_tax_id", sa.String(length=8), nullable=False),
        sa.Column("tax_registration_no", sa.String(length=9), nullable=False),
        sa.Column(
            "previous_offset_tax",
            sa.Numeric(precision=20, scale=6),
            server_default="0",
            nullable=False,
        ),
        sa.Column("output_taxable_sales", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("output_zero_rated_sales", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("output_exempt_sales", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("output_allowance_sales", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("output_tax", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("output_allowance_tax", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column(
            "input_deductible_goods_amount", sa.Numeric(precision=20, scale=6), nullable=False
        ),
        sa.Column(
            "input_deductible_assets_amount", sa.Numeric(precision=20, scale=6), nullable=False
        ),
        sa.Column(
            "input_deductible_allowance_amount",
            sa.Numeric(precision=20, scale=6),
            nullable=False,
        ),
        sa.Column("input_deductible_tax", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("input_allowance_tax", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("net_tax_payable", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("carry_forward_offset_tax", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column(
            "summary_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("media_txt_content", sa.Text(), nullable=False),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finalized_by", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            r"roc_year_month ~ '^\d{3}(02|04|06|08|10|12)$'",
            name="ck_tw_tax_declarations_roc_ym",
        ),
        sa.CheckConstraint(r"seller_tax_id ~ '^\d{8}$'", name="ck_tw_tax_declarations_seller_ban"),
        sa.CheckConstraint(
            r"tax_registration_no ~ '^\d{9}$'", name="ck_tw_tax_declarations_tax_reg_no"
        ),
        sa.CheckConstraint("previous_offset_tax >= 0", name="ck_tw_tax_declarations_prev_offset"),
        sa.CheckConstraint(
            "output_taxable_sales >= 0 AND output_zero_rated_sales >= 0 AND "
            "output_exempt_sales >= 0 AND output_allowance_sales >= 0 AND "
            "output_tax >= 0 AND output_allowance_tax >= 0 AND "
            "input_deductible_goods_amount >= 0 AND input_deductible_assets_amount >= 0 AND "
            "input_deductible_allowance_amount >= 0 AND input_deductible_tax >= 0 AND "
            "input_allowance_tax >= 0",
            name="ck_tw_tax_declarations_buckets_nonneg",
        ),
        sa.CheckConstraint("net_tax_payable >= 0", name="ck_tw_tax_declarations_net_payable"),
        sa.CheckConstraint(
            "carry_forward_offset_tax >= 0", name="ck_tw_tax_declarations_carry_forward"
        ),
        sa.CheckConstraint(
            "(status = 'FINALIZED') = (finalized_at IS NOT NULL)",
            name="ck_tw_tax_declarations_finalized_consistency",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "company_id", "roc_year_month", name="uq_tw_tax_declarations_company_ym"
        ),
    )
    op.create_index(
        op.f("ix_tw_tax_declarations_company_id"),
        "tw_tax_declarations",
        ["company_id"],
        unique=False,
    )

    op.create_table(
        "tw_report_account_mappings",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column(
            "standard",
            _enum_col("tw_report_standard", ("EAS", "T_IFRS")),
            nullable=False,
        ),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("statement_line_code", sa.String(length=64), nullable=False),
        sa.Column("display_name_zh", sa.String(length=128), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="100", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            "length(btrim(statement_line_code)) > 0",
            name="ck_tw_report_mappings_line_code_nonempty",
        ),
        sa.CheckConstraint(
            "length(btrim(display_name_zh)) > 0",
            name="ck_tw_report_mappings_display_name_nonempty",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "company_id", "standard", "account_id", name="uq_tw_report_mappings_company_std_acct"
        ),
    )
    op.create_index(
        op.f("ix_tw_report_account_mappings_company_id"),
        "tw_report_account_mappings",
        ["company_id"],
        unique=False,
    )


def upgrade() -> None:
    bind = op.get_bind()
    for enum_name, enum_values in _ENUM_SPECS:
        postgresql.ENUM(*enum_values, name=enum_name).create(bind, checkfirst=True)

    permissions_table = sa.table(
        "permissions",
        sa.column("code", sa.String),
        sa.column("description", sa.String),
    )
    role_permissions_table = sa.table(
        "role_permissions",
        sa.column("role_code", sa.String),
        sa.column("permission_code", sa.String),
    )
    op.bulk_insert(permissions_table, PERMISSIONS_CATALOG)
    op.bulk_insert(
        role_permissions_table,
        [{"role_code": "admin", "permission_code": item["code"]} for item in PERMISSIONS_CATALOG],
    )

    _create_tw_einvoice_core_tables()
    _create_tw_einvoice_detail_tables()
    _create_tw_tax_and_reports_tables()

    for table_name in NEW_RLS_TENANT_TABLES:
        op.execute(
            sa.text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table_name} TO mini_erp_app")
        )
        op.execute(sa.text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
        op.execute(
            sa.text(
                f"CREATE POLICY tenant_isolation_policy ON {table_name} "
                "FOR ALL "
                "USING (company_id = app_current_company_id()) "
                "WITH CHECK (company_id = app_current_company_id())"
            )
        )


def downgrade() -> None:
    for table_name in reversed(NEW_RLS_TENANT_TABLES):
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_policy ON {table_name}"))
        op.execute(sa.text(f"ALTER TABLE {table_name} NO FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {table_name} DISABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"REVOKE ALL ON TABLE {table_name} FROM mini_erp_app"))
        op.drop_table(table_name)

    op.execute(
        sa.text(
            "DELETE FROM company_plugins "
            "WHERE plugin_name IN ('tw_einvoice', 'tw_tax', 'tw_reports')"
        )
    )

    role_permissions_table = sa.table(
        "role_permissions",
        sa.column("role_code", sa.String),
        sa.column("permission_code", sa.String),
    )
    permissions_table = sa.table(
        "permissions",
        sa.column("code", sa.String),
    )
    codes = [item["code"] for item in PERMISSIONS_CATALOG]
    op.execute(
        role_permissions_table.delete().where(role_permissions_table.c.permission_code.in_(codes))
    )
    op.execute(permissions_table.delete().where(permissions_table.c.code.in_(codes)))

    bind = op.get_bind()
    for enum_name, _ in reversed(_ENUM_SPECS):
        sa.Enum(name=enum_name).drop(bind, checkfirst=True)
