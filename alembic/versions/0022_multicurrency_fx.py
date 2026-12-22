"""multicurrency_fx: Phase 5B multi-currency settlement and FX revaluation (ADR-021)

Revision ID: a6b7c8d9e0f1
Revises: f5a6b7c8d9e0
Create Date: 2026-12-22 11:20:00.000000

Adds:
- Hardening CHECK constraints and lookup index on `exchange_rates`
- FX snapshot & functional-currency columns (backfilled safely) on:
  `purchase_orders`, `invoices`, `payments`, `payment_allocations`,
  `vendor_bills`, `vendor_payments`, `vendor_payment_allocations`
- Forced-RLS tenant-scoped tables `fx_revaluation_runs` & `fx_revaluation_lines`
  (`55 -> 57` forced-RLS tables)
- Permissions `ledger.fx_revaluation.read` & `ledger.fx_revaluation.run`
  (`102 -> 104` total permissions), granted to `admin`
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a6b7c8d9e0f1"
down_revision: str | None = "f5a6b7c8d9e0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSIONS_CATALOG: list[dict[str, str]] = [
    {
        "code": "ledger.fx_revaluation.read",
        "description": "Preview and inspect period-end FX revaluation runs and lines.",
    },
    {
        "code": "ledger.fx_revaluation.run",
        "description": "Post period-end FX revaluation journal entries and auto-reversals.",
    },
]

_NEW_RLS_TABLES: tuple[str, ...] = ("fx_revaluation_runs", "fx_revaluation_lines")


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. Seed RBAC permissions (102 -> 104)
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # 2. exchange_rates constraints + composite lookup index
    # ------------------------------------------------------------------
    op.create_check_constraint(
        "ck_exchange_rates_rate_positive",
        "exchange_rates",
        "rate > 0",
    )
    op.create_check_constraint(
        "ck_exchange_rates_distinct_currencies",
        "exchange_rates",
        "from_currency_code <> to_currency_code",
    )
    op.create_index(
        "ix_exchange_rates_pair_date",
        "exchange_rates",
        ["from_currency_code", "to_currency_code", sa.text("rate_date DESC")],
        unique=False,
    )

    # ------------------------------------------------------------------
    # 3. purchase_orders FX receipt snapshot columns
    # ------------------------------------------------------------------
    op.add_column(
        "purchase_orders",
        sa.Column("received_exchange_rate", sa.Numeric(20, 10), nullable=True),
    )
    op.add_column(
        "purchase_orders",
        sa.Column("received_rate_date", sa.Date(), nullable=True),
    )
    op.add_column(
        "purchase_orders",
        sa.Column("received_functional_total", sa.Numeric(20, 6), nullable=True),
    )
    op.execute(
        sa.text(
            """
            UPDATE purchase_orders
               SET received_exchange_rate = 1,
                   received_rate_date = (received_at AT TIME ZONE 'UTC')::date,
                   received_functional_total = total
             WHERE status::text = 'RECEIVED'
               AND received_at IS NOT NULL
            """
        )
    )
    op.create_check_constraint(
        "ck_purchase_orders_received_fx_snapshot",
        "purchase_orders",
        "status::text != 'RECEIVED' OR ("
        "received_exchange_rate IS NOT NULL AND received_exchange_rate > 0 "
        "AND received_rate_date IS NOT NULL "
        "AND received_functional_total IS NOT NULL AND received_functional_total >= 0"
        ")",
    )

    _upgrade_receivables_fx()
    _upgrade_payables_fx()
    _upgrade_revaluation_tables()


def _upgrade_receivables_fx() -> None:
    # ------------------------------------------------------------------
    # 4. receivables: invoices, payments, payment_allocations
    # ------------------------------------------------------------------
    op.add_column(
        "invoices",
        sa.Column("exchange_rate", sa.Numeric(20, 10), server_default=sa.text("1"), nullable=False),
    )
    op.add_column("invoices", sa.Column("rate_date", sa.Date(), nullable=True))
    op.add_column("invoices", sa.Column("functional_total", sa.Numeric(20, 6), nullable=True))
    op.add_column(
        "invoices",
        sa.Column(
            "functional_settled_amount",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE invoices
               SET rate_date = invoice_date,
                   functional_total = total,
                   functional_settled_amount = settled_amount
            """
        )
    )
    op.alter_column("invoices", "rate_date", nullable=False)
    op.alter_column("invoices", "functional_total", nullable=False)
    op.create_check_constraint(
        "ck_invoices_exchange_rate_positive", "invoices", "exchange_rate > 0"
    )
    op.create_check_constraint(
        "ck_invoices_functional_total_positive", "invoices", "functional_total > 0"
    )
    op.create_check_constraint(
        "ck_invoices_functional_settled_bounds",
        "invoices",
        "functional_settled_amount >= 0 AND functional_settled_amount <= functional_total",
    )
    op.create_check_constraint(
        "ck_invoices_status_functional_settled_consistency",
        "invoices",
        "(status::text = 'OPEN' AND functional_settled_amount = 0) "
        "OR (status::text = 'PARTIAL' AND functional_settled_amount > 0 "
        "    AND functional_settled_amount < functional_total) "
        "OR (status::text = 'PAID' AND functional_settled_amount = functional_total) "
        "OR (status::text = 'VOIDED' AND functional_settled_amount = 0)",
    )

    op.add_column(
        "payments",
        sa.Column("exchange_rate", sa.Numeric(20, 10), server_default=sa.text("1"), nullable=False),
    )
    op.add_column("payments", sa.Column("rate_date", sa.Date(), nullable=True))
    op.add_column("payments", sa.Column("functional_amount", sa.Numeric(20, 6), nullable=True))
    op.add_column(
        "payments",
        sa.Column(
            "functional_allocated_amount",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE payments
               SET rate_date = (received_at AT TIME ZONE 'UTC')::date,
                   functional_amount = amount,
                   functional_allocated_amount = allocated_amount
            """
        )
    )
    op.alter_column("payments", "rate_date", nullable=False)
    op.alter_column("payments", "functional_amount", nullable=False)
    op.create_check_constraint(
        "ck_payments_exchange_rate_positive", "payments", "exchange_rate > 0"
    )
    op.create_check_constraint(
        "ck_payments_functional_amount_positive", "payments", "functional_amount > 0"
    )
    op.create_check_constraint(
        "ck_payments_functional_allocated_bounds",
        "payments",
        "functional_allocated_amount >= 0 AND functional_allocated_amount <= functional_amount",
    )
    op.create_check_constraint(
        "ck_payments_voided_zero_functional_allocated",
        "payments",
        "status::text != 'VOIDED' OR functional_allocated_amount = 0",
    )

    op.add_column(
        "payment_allocations",
        sa.Column("allocation_date", sa.Date(), nullable=True),
    )
    op.add_column(
        "payment_allocations",
        sa.Column("invoice_functional_amount", sa.Numeric(20, 6), nullable=True),
    )
    op.add_column(
        "payment_allocations",
        sa.Column("payment_functional_amount", sa.Numeric(20, 6), nullable=True),
    )
    op.add_column(
        "payment_allocations",
        sa.Column(
            "realized_fx_gain_loss",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE payment_allocations
               SET allocation_date = (created_at AT TIME ZONE 'UTC')::date,
                   invoice_functional_amount = amount,
                   payment_functional_amount = amount,
                   realized_fx_gain_loss = 0
            """
        )
    )
    op.alter_column("payment_allocations", "allocation_date", nullable=False)
    op.alter_column("payment_allocations", "invoice_functional_amount", nullable=False)
    op.alter_column("payment_allocations", "payment_functional_amount", nullable=False)
    op.create_check_constraint(
        "ck_payment_allocations_fn_positive",
        "payment_allocations",
        "invoice_functional_amount > 0 AND payment_functional_amount > 0",
    )
    op.create_check_constraint(
        "ck_payment_allocations_fx_identity",
        "payment_allocations",
        "realized_fx_gain_loss = payment_functional_amount - invoice_functional_amount",
    )


def _upgrade_payables_fx() -> None:
    # ------------------------------------------------------------------
    # 5. payables: vendor_bills, vendor_payments, vendor_payment_allocations
    # ------------------------------------------------------------------
    op.add_column(
        "vendor_bills",
        sa.Column("exchange_rate", sa.Numeric(20, 10), server_default=sa.text("1"), nullable=False),
    )
    op.add_column("vendor_bills", sa.Column("rate_date", sa.Date(), nullable=True))
    op.add_column("vendor_bills", sa.Column("functional_total", sa.Numeric(20, 6), nullable=True))
    op.add_column(
        "vendor_bills",
        sa.Column("receipt_functional_total", sa.Numeric(20, 6), nullable=True),
    )
    op.add_column(
        "vendor_bills",
        sa.Column(
            "functional_settled_amount",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE vendor_bills
               SET rate_date = bill_date,
                   functional_total = total,
                   receipt_functional_total = total,
                   functional_settled_amount = settled_amount
            """
        )
    )
    op.alter_column("vendor_bills", "rate_date", nullable=False)
    op.alter_column("vendor_bills", "functional_total", nullable=False)
    op.alter_column("vendor_bills", "receipt_functional_total", nullable=False)
    op.create_check_constraint(
        "ck_vendor_bills_exchange_rate_positive", "vendor_bills", "exchange_rate > 0"
    )
    op.create_check_constraint(
        "ck_vendor_bills_functional_total_positive", "vendor_bills", "functional_total > 0"
    )
    op.create_check_constraint(
        "ck_vendor_bills_receipt_functional_total_positive",
        "vendor_bills",
        "receipt_functional_total > 0",
    )
    op.create_check_constraint(
        "ck_vendor_bills_functional_settled_bounds",
        "vendor_bills",
        "functional_settled_amount >= 0 AND functional_settled_amount <= functional_total",
    )
    op.create_check_constraint(
        "ck_vendor_bills_status_functional_settled_consistency",
        "vendor_bills",
        "(status::text = 'OPEN' AND functional_settled_amount = 0) "
        "OR (status::text = 'PARTIAL' AND functional_settled_amount > 0 "
        "    AND functional_settled_amount < functional_total) "
        "OR (status::text = 'PAID' AND functional_settled_amount = functional_total) "
        "OR (status::text = 'VOIDED' AND functional_settled_amount = 0)",
    )

    op.add_column(
        "vendor_payments",
        sa.Column("exchange_rate", sa.Numeric(20, 10), server_default=sa.text("1"), nullable=False),
    )
    op.add_column("vendor_payments", sa.Column("rate_date", sa.Date(), nullable=True))
    op.add_column(
        "vendor_payments", sa.Column("functional_amount", sa.Numeric(20, 6), nullable=True)
    )
    op.add_column(
        "vendor_payments",
        sa.Column(
            "functional_allocated_amount",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE vendor_payments
               SET rate_date = (paid_at AT TIME ZONE 'UTC')::date,
                   functional_amount = amount,
                   functional_allocated_amount = allocated_amount
            """
        )
    )
    op.alter_column("vendor_payments", "rate_date", nullable=False)
    op.alter_column("vendor_payments", "functional_amount", nullable=False)
    op.create_check_constraint(
        "ck_vendor_payments_exchange_rate_positive", "vendor_payments", "exchange_rate > 0"
    )
    op.create_check_constraint(
        "ck_vendor_payments_functional_amount_positive",
        "vendor_payments",
        "functional_amount > 0",
    )
    op.create_check_constraint(
        "ck_vendor_payments_functional_allocated_bounds",
        "vendor_payments",
        "functional_allocated_amount >= 0 AND functional_allocated_amount <= functional_amount",
    )
    op.create_check_constraint(
        "ck_vendor_payments_voided_zero_functional_allocated",
        "vendor_payments",
        "status::text != 'VOIDED' OR functional_allocated_amount = 0",
    )

    op.add_column(
        "vendor_payment_allocations",
        sa.Column("allocation_date", sa.Date(), nullable=True),
    )
    op.add_column(
        "vendor_payment_allocations",
        sa.Column("bill_functional_amount", sa.Numeric(20, 6), nullable=True),
    )
    op.add_column(
        "vendor_payment_allocations",
        sa.Column("payment_functional_amount", sa.Numeric(20, 6), nullable=True),
    )
    op.add_column(
        "vendor_payment_allocations",
        sa.Column(
            "realized_fx_gain_loss",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE vendor_payment_allocations
               SET allocation_date = (created_at AT TIME ZONE 'UTC')::date,
                   bill_functional_amount = amount,
                   payment_functional_amount = amount,
                   realized_fx_gain_loss = 0
            """
        )
    )
    op.alter_column("vendor_payment_allocations", "allocation_date", nullable=False)
    op.alter_column("vendor_payment_allocations", "bill_functional_amount", nullable=False)
    op.alter_column("vendor_payment_allocations", "payment_functional_amount", nullable=False)
    op.create_check_constraint(
        "ck_vendor_payment_allocations_fn_positive",
        "vendor_payment_allocations",
        "bill_functional_amount > 0 AND payment_functional_amount > 0",
    )
    op.create_check_constraint(
        "ck_vendor_payment_allocations_fx_identity",
        "vendor_payment_allocations",
        "realized_fx_gain_loss = bill_functional_amount - payment_functional_amount",
    )


def _upgrade_revaluation_tables() -> None:
    # ------------------------------------------------------------------
    # 6. fx_revaluation_runs & fx_revaluation_lines (forced RLS: 55 -> 57)
    # ------------------------------------------------------------------
    op.create_table(
        "fx_revaluation_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("run_no", sa.String(length=32), nullable=False),
        sa.Column("period_id", sa.UUID(), nullable=False),
        sa.Column("as_of_date", sa.Date(), nullable=False),
        sa.Column("functional_currency_code", sa.String(length=3), nullable=False),
        sa.Column(
            "status", sa.String(length=16), server_default=sa.text("'POSTED'"), nullable=False
        ),
        sa.Column("auto_reverse", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("journal_entry_id", sa.UUID(), nullable=False),
        sa.Column("reversal_journal_entry_id", sa.UUID(), nullable=True),
        sa.Column("reversal_date", sa.Date(), nullable=True),
        sa.Column(
            "total_unrealized_gain",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "total_unrealized_loss",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "net_unrealized_gain_loss",
            sa.Numeric(20, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.CheckConstraint("status IN ('POSTED')", name="ck_fx_revaluation_runs_status"),
        sa.CheckConstraint(
            "total_unrealized_gain >= 0 AND total_unrealized_loss >= 0",
            name="ck_fx_revaluation_runs_totals_nonneg",
        ),
        sa.CheckConstraint(
            "net_unrealized_gain_loss = total_unrealized_gain - total_unrealized_loss",
            name="ck_fx_revaluation_runs_net_identity",
        ),
        sa.CheckConstraint(
            "auto_reverse = (reversal_journal_entry_id IS NOT NULL AND reversal_date IS NOT NULL)",
            name="ck_fx_revaluation_runs_auto_reverse_consistency",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["period_id"], ["accounting_periods.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["functional_currency_code"], ["currencies.code"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["journal_entry_id"], ["journal_entries.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["reversal_journal_entry_id"], ["journal_entries.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_id", "run_no", name="uq_fx_revaluation_runs_company_run_no"),
        sa.UniqueConstraint(
            "company_id", "period_id", name="uq_fx_revaluation_runs_company_period"
        ),
    )
    op.create_index(
        "ix_fx_revaluation_runs_company_id", "fx_revaluation_runs", ["company_id"], unique=False
    )

    op.create_table(
        "fx_revaluation_lines",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("source_subledger", sa.String(length=16), nullable=False),
        sa.Column("source_document_id", sa.UUID(), nullable=False),
        sa.Column("source_document_no", sa.String(length=32), nullable=False),
        sa.Column("partner_id", sa.UUID(), nullable=False),
        sa.Column("control_account_code", sa.String(length=32), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False),
        sa.Column("open_txn_amount", sa.Numeric(20, 6), nullable=False),
        sa.Column("book_functional_amount", sa.Numeric(20, 6), nullable=False),
        sa.Column("closing_rate", sa.Numeric(20, 10), nullable=False),
        sa.Column("closing_rate_date", sa.Date(), nullable=False),
        sa.Column("revalued_functional_amount", sa.Numeric(20, 6), nullable=False),
        sa.Column("unrealized_gain_loss", sa.Numeric(20, 6), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source_subledger IN ('ar_invoice', 'ar_payment', 'ap_bill', 'ap_payment')",
            name="ck_fx_revaluation_lines_source_subledger",
        ),
        sa.CheckConstraint(
            "control_account_code IN ('1100', '2000')",
            name="ck_fx_revaluation_lines_control_account",
        ),
        sa.CheckConstraint(
            "open_txn_amount > 0 AND closing_rate > 0",
            name="ck_fx_revaluation_lines_positive_inputs",
        ),
        sa.CheckConstraint(
            "(source_subledger IN ('ar_invoice', 'ap_payment') "
            " AND unrealized_gain_loss = revalued_functional_amount - book_functional_amount) "
            "OR (source_subledger IN ('ar_payment', 'ap_bill') "
            " AND unrealized_gain_loss = book_functional_amount - revalued_functional_amount)",
            name="ck_fx_revaluation_lines_gain_loss_sign",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["run_id"], ["fx_revaluation_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["currency_code"], ["currencies.code"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "line_no", name="uq_fx_revaluation_lines_run_line_no"),
    )
    op.create_index(
        "ix_fx_revaluation_lines_company_id", "fx_revaluation_lines", ["company_id"], unique=False
    )
    op.create_index(
        "ix_fx_revaluation_lines_run_id", "fx_revaluation_lines", ["run_id"], unique=False
    )

    for tbl in _NEW_RLS_TABLES:
        op.execute(sa.text(f"REVOKE ALL ON TABLE {tbl} FROM mini_erp_app"))
        op.execute(sa.text(f"GRANT SELECT, INSERT ON TABLE {tbl} TO mini_erp_app"))
        op.execute(sa.text(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY"))
        op.execute(
            sa.text(
                f"CREATE POLICY tenant_isolation_policy ON {tbl} "
                "FOR ALL "
                "USING (company_id = app_current_company_id()) "
                "WITH CHECK (company_id = app_current_company_id())"
            )
        )


def downgrade() -> None:
    for tbl in reversed(_NEW_RLS_TABLES):
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_policy ON {tbl}"))
        op.execute(sa.text(f"ALTER TABLE {tbl} NO FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"REVOKE ALL ON TABLE {tbl} FROM mini_erp_app"))

    op.drop_index("ix_fx_revaluation_lines_run_id", table_name="fx_revaluation_lines")
    op.drop_index("ix_fx_revaluation_lines_company_id", table_name="fx_revaluation_lines")
    op.drop_table("fx_revaluation_lines")
    op.drop_index("ix_fx_revaluation_runs_company_id", table_name="fx_revaluation_runs")
    op.drop_table("fx_revaluation_runs")
    _downgrade_payables_fx()
    _downgrade_receivables_fx()
    _downgrade_po_and_er()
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


def _downgrade_payables_fx() -> None:
    # payables
    op.drop_constraint(
        "ck_vendor_payment_allocations_fx_identity", "vendor_payment_allocations", type_="check"
    )
    op.drop_constraint(
        "ck_vendor_payment_allocations_fn_positive", "vendor_payment_allocations", type_="check"
    )
    op.drop_column("vendor_payment_allocations", "realized_fx_gain_loss")
    op.drop_column("vendor_payment_allocations", "payment_functional_amount")
    op.drop_column("vendor_payment_allocations", "bill_functional_amount")
    op.drop_column("vendor_payment_allocations", "allocation_date")

    op.drop_constraint(
        "ck_vendor_payments_voided_zero_functional_allocated", "vendor_payments", type_="check"
    )
    op.drop_constraint(
        "ck_vendor_payments_functional_allocated_bounds", "vendor_payments", type_="check"
    )
    op.drop_constraint(
        "ck_vendor_payments_functional_amount_positive", "vendor_payments", type_="check"
    )
    op.drop_constraint(
        "ck_vendor_payments_exchange_rate_positive", "vendor_payments", type_="check"
    )
    op.drop_column("vendor_payments", "functional_allocated_amount")
    op.drop_column("vendor_payments", "functional_amount")
    op.drop_column("vendor_payments", "rate_date")
    op.drop_column("vendor_payments", "exchange_rate")

    op.drop_constraint(
        "ck_vendor_bills_status_functional_settled_consistency", "vendor_bills", type_="check"
    )
    op.drop_constraint("ck_vendor_bills_functional_settled_bounds", "vendor_bills", type_="check")
    op.drop_constraint(
        "ck_vendor_bills_receipt_functional_total_positive", "vendor_bills", type_="check"
    )
    op.drop_constraint("ck_vendor_bills_functional_total_positive", "vendor_bills", type_="check")
    op.drop_constraint("ck_vendor_bills_exchange_rate_positive", "vendor_bills", type_="check")
    op.drop_column("vendor_bills", "functional_settled_amount")
    op.drop_column("vendor_bills", "receipt_functional_total")
    op.drop_column("vendor_bills", "functional_total")
    op.drop_column("vendor_bills", "rate_date")
    op.drop_column("vendor_bills", "exchange_rate")


def _downgrade_receivables_fx() -> None:
    # receivables
    op.drop_constraint("ck_payment_allocations_fx_identity", "payment_allocations", type_="check")
    op.drop_constraint("ck_payment_allocations_fn_positive", "payment_allocations", type_="check")
    op.drop_column("payment_allocations", "realized_fx_gain_loss")
    op.drop_column("payment_allocations", "payment_functional_amount")
    op.drop_column("payment_allocations", "invoice_functional_amount")
    op.drop_column("payment_allocations", "allocation_date")

    op.drop_constraint("ck_payments_voided_zero_functional_allocated", "payments", type_="check")
    op.drop_constraint("ck_payments_functional_allocated_bounds", "payments", type_="check")
    op.drop_constraint("ck_payments_functional_amount_positive", "payments", type_="check")
    op.drop_constraint("ck_payments_exchange_rate_positive", "payments", type_="check")
    op.drop_column("payments", "functional_allocated_amount")
    op.drop_column("payments", "functional_amount")
    op.drop_column("payments", "rate_date")
    op.drop_column("payments", "exchange_rate")

    op.drop_constraint(
        "ck_invoices_status_functional_settled_consistency", "invoices", type_="check"
    )
    op.drop_constraint("ck_invoices_functional_settled_bounds", "invoices", type_="check")
    op.drop_constraint("ck_invoices_functional_total_positive", "invoices", type_="check")
    op.drop_constraint("ck_invoices_exchange_rate_positive", "invoices", type_="check")
    op.drop_column("invoices", "functional_settled_amount")
    op.drop_column("invoices", "functional_total")
    op.drop_column("invoices", "rate_date")
    op.drop_column("invoices", "exchange_rate")


def _downgrade_po_and_er() -> None:
    # purchase_orders
    op.drop_constraint("ck_purchase_orders_received_fx_snapshot", "purchase_orders", type_="check")
    op.drop_column("purchase_orders", "received_functional_total")
    op.drop_column("purchase_orders", "received_rate_date")
    op.drop_column("purchase_orders", "received_exchange_rate")

    # exchange_rates
    op.drop_index("ix_exchange_rates_pair_date", table_name="exchange_rates")
    op.drop_constraint("ck_exchange_rates_distinct_currencies", "exchange_rates", type_="check")
    op.drop_constraint("ck_exchange_rates_rate_positive", "exchange_rates", type_="check")
