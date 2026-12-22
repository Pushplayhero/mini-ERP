"""Explicit assertion that `alembic upgrade head` produced the expected schema.

The session-scoped `_run_migrations` autouse fixture in conftest.py already
runs `alembic upgrade head` before any test executes (so if it failed, the
whole suite would fail at collection/setup time) — this test additionally
asserts the resulting schema shape, so a silent "upgrade ran but created
nothing" failure mode is also caught.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Explicit "state immediately before migration N ran" revision ids, used by
# the per-migration round-trip/backfill tests below instead of a relative
# `command.downgrade(cfg, "-1")`. A relative "-1" step only means "before
# migration N" while N is still `head` — it silently stops meaning that the
# moment any later migration is appended (exactly what happened when Slice
# A's migration 0009 landed: "-1" started meaning "undo 0009 only", leaving
# 0005/0008's own schema/constraints in place and breaking these tests' setup
# — Codex diff review caught one of the four call sites still pointed at the
# wrong migration's pre-state after the first fix pass). Explicit revision
# ids are robust to any number of future migrations landing after either.
_BEFORE_MIGRATION_0005 = "a2f5d8e91c47"  # 0005's own down_revision (0004's revision id)
_BEFORE_MIGRATION_0008 = "c7d2e6f1a840"  # 0008's own down_revision (0007's revision id)
_BEFORE_MIGRATION_0011 = "e7b8c9d0a1f2"  # 0011's own down_revision (0010's revision id)
_BEFORE_MIGRATION_0012 = "b4c5d6e7f8a1"  # 0012's own down_revision (0011's revision id)
_BEFORE_MIGRATION_0013 = "c5d6e7f8a1b2"  # 0013's own down_revision (0012's revision id)
_BEFORE_MIGRATION_0014 = "d6e7f8a1b2c3"  # 0014's own down_revision (0013's revision id)
_BEFORE_MIGRATION_0015 = "e7f8a1b2c3d4"  # 0015's own down_revision (0014's revision id)
_BEFORE_MIGRATION_0016 = "f8a1b2c3d4e5"  # 0016's own down_revision (0015's revision id)
_BEFORE_MIGRATION_0017 = "a9b1c2d3e4f5"  # 0017's own down_revision (0016's revision id)
_BEFORE_MIGRATION_0018 = "b1c2d3e4f5a6"  # 0018's own down_revision (0017's revision id)
_BEFORE_MIGRATION_0019 = "c2d3e4f5a6b7"  # 0019's own down_revision (0018's revision id)
_BEFORE_MIGRATION_0020 = "d3e4f5a6b7c8"  # 0020's own down_revision (0019's revision id)
_BEFORE_MIGRATION_0021 = "e4f5a6b7c8d9"  # 0021's own down_revision (0020's revision id)
_BEFORE_MIGRATION_0022 = "f5a6b7c8d9e0"  # 0022's own down_revision (0021's revision id)

EXPECTED_TABLES = {
    "companies",
    "customers",
    "suppliers",
    "products",
    "accounts",
    "uom",
    "uom_conversions",
    "currencies",
    "exchange_rates",
    "outbox",
    # ADR-007 / migration 0005 (diff-review fix: these were missing from
    # this assertion even though the migration that creates them is the one
    # CURRENT_ISSUES.md flagged as under-tested).
    "stock_moves",
    "stock_summary",
    # ADR-008 / migration 0008.
    "invoices",
    "payments",
    "payment_allocation_commands",
    "payment_allocations",
    "receivables_sequences",
    # ADR-009 / WEEK9 Slice A / migration 0009.
    "users",
    "roles",
    "permissions",
    "role_permissions",
    "user_company_roles",
    "sessions",
    # ADR-010 / WEEK10 Slice B / migration 0011.
    "company_plugins",
    # ADR-011 / WEEK11 Slice A / migration 0012.
    "custom_field_definitions",
    # ADR-012 / WEEK12 Slice A / migration 0013.
    "workflow_definitions",
    "workflow_steps",
    "workflow_instances",
    "workflow_approval_logs",
    # ADR-013 / WEEK13 Slice A / migration 0014.
    "webhook_endpoints",
    "integration_outbox_receipts",
    "webhook_deliveries",
    "integration_batch_jobs",
    # ADR-014 / WEEK14 / migration 0015.
    "purchase_sequences",
    "purchase_orders",
    "purchase_order_lines",
    # ADR-015 / WEEK15 / migration 0016.
    "payables_sequences",
    "vendor_bills",
    "vendor_payments",
    "vendor_payment_allocation_commands",
    "vendor_payment_allocations",
    # ADR-016 / WEEK16 / migration 0017.
    "costing_sequences",
    "product_cost_summaries",
    "cost_moves",
    "cost_adjustments",
    # ADR-017 / WEEK17 / migration 0018.
    "mrp_sequences",
    "boms",
    "bom_lines",
    "work_orders",
    "work_order_lines",
    "work_order_transactions",
    # ADR-019 / Phase 4 Taiwan localization / migration 0020.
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
    # ADR-020 / Phase 5A platform audit / migration 0021.
    "audit_logs",
    "alembic_version",
}


@pytest.mark.asyncio
async def test_upgrade_head_creates_expected_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )

    missing = EXPECTED_TABLES - table_names
    assert not missing, f"alembic upgrade head did not create expected tables: {missing}"


@pytest.mark.asyncio
async def test_money_and_quantity_columns_are_numeric_20_6(db_engine: AsyncEngine) -> None:
    """master-plan §10.1: amount/quantity columns must be NUMERIC(20, 6)."""

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        cols = {c["name"]: c for c in inspector.get_columns("customers")}
        return cols["credit_limit"]["type"]

    async with db_engine.connect() as conn:
        numeric_type = await conn.run_sync(_inspect)

    assert numeric_type.precision == 20
    assert numeric_type.scale == 6


@pytest.mark.asyncio
async def test_migration_0005_schema_matches_adr_007(db_engine: AsyncEngine) -> None:
    """Diff-review test-coverage fix: assert the specific objects ADR-007 /
    migration 0005 commits to, not just "the tables exist" — the unique
    partial index (Decision 4), both CHECK constraints (Decision 2's
    `on_hand >= 0` backstop and the diff-review fix's `standard_cost >= 0`
    backstop), the new `products.standard_cost` column, and the `SHIPPED`
    enum value (order lifecycle update).
    """

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        product_cols = {c["name"] for c in inspector.get_columns("products")}
        product_checks = {c["name"] for c in inspector.get_check_constraints("products")}
        stock_moves_checks = {c["name"] for c in inspector.get_check_constraints("stock_moves")}
        stock_summary_checks = {c["name"] for c in inspector.get_check_constraints("stock_summary")}
        stock_moves_indexes = {ix["name"]: ix for ix in inspector.get_indexes("stock_moves")}
        return (
            product_cols,
            product_checks,
            stock_moves_checks,
            stock_summary_checks,
            stock_moves_indexes,
        )

    async with db_engine.connect() as conn:
        (
            product_cols,
            product_checks,
            stock_moves_checks,
            stock_summary_checks,
            stock_moves_indexes,
        ) = await conn.run_sync(_inspect)

        enum_values = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'sales_order_status'"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert "standard_cost" in product_cols
    assert "ck_products_standard_cost_nonneg" in product_checks
    assert "ck_stock_moves_qty_delta_nonzero" in stock_moves_checks
    assert "ck_stock_summary_on_hand_nonneg" in stock_summary_checks
    assert "uq_stock_moves_source" in stock_moves_indexes
    assert stock_moves_indexes["uq_stock_moves_source"]["unique"] is True
    assert "SHIPPED" in enum_values


@pytest.mark.asyncio
async def test_migration_0005_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Diff-review test-coverage fix (R3, flagged as missing in
    CURRENT_ISSUES.md item 2): prove `alembic upgrade head` ->
    `downgrade -1` -> `upgrade head` again — the exact operational sequence
    R3's guarded `ALTER TYPE ... ADD VALUE 'SHIPPED'` exists to survive.
    `downgrade()` never removes the enum label (Postgres can't, without a
    disruptive type rebuild — see the migration's own `downgrade()`
    docstring), so re-running the guarded `ADD VALUE` against a type that
    already carries the label must not raise `DuplicateObjectError`.
    """
    from alembic import command
    from alembic.config import Config

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    # `_clean_tenant_tables` (conftest, autouse) has already truncated every
    # tenant-scoped table for this test, so the tables migration 0005 drops
    # on downgrade are empty — no FK/data-loss concerns from the round-trip.
    #
    # Dispose the pooled AsyncEngine before and after touching schema
    # directly: asyncpg caches per-connection type/statement info, and a
    # pooled connection that survived across the DDL round-trip could hold
    # a stale OID for the recreated `stock_move_type` enum.
    #
    # `command.downgrade`/`command.upgrade` are synchronous and internally
    # call `asyncio.run(...)` (see `alembic/env.py`'s `run_migrations_online`)
    # — that raises if invoked from inside an already-running loop, which
    # this test function is (pytest-asyncio). Run them in a worker thread,
    # which has no running loop of its own, exactly like `_run_migrations`
    # in conftest.py gets away with calling them directly only because it
    # is a *sync* session-scoped fixture that runs before any test's loop
    # exists.
    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0005)
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()

    def _inspect(sync_conn: Connection) -> set[str]:
        return set(inspect(sync_conn).get_table_names())

    async with engine.connect() as conn:
        table_names = await conn.run_sync(_inspect)
        enum_values = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'sales_order_status'"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert {"stock_moves", "stock_summary"} <= table_names
    assert "SHIPPED" in enum_values


@pytest.mark.asyncio
async def test_migration_0008_schema_matches_adr_008(db_engine: AsyncEngine) -> None:
    """Assert the specific objects ADR-008 / migration 0008 commits to:

    `sales_orders.shipped_at` + its state-conditional CHECK, `accounts
    .is_control`, `customers.payment_terms_days` + its bounded CHECK, and
    the `uq_invoices_order_live` partial unique index (Decision 1).
    """

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        sales_order_cols = {c["name"] for c in inspector.get_columns("sales_orders")}
        sales_order_checks = {c["name"] for c in inspector.get_check_constraints("sales_orders")}
        account_cols = {c["name"] for c in inspector.get_columns("accounts")}
        customer_cols = {c["name"] for c in inspector.get_columns("customers")}
        customer_checks = {c["name"] for c in inspector.get_check_constraints("customers")}
        invoice_indexes = {ix["name"]: ix for ix in inspector.get_indexes("invoices")}
        return (
            sales_order_cols,
            sales_order_checks,
            account_cols,
            customer_cols,
            customer_checks,
            invoice_indexes,
        )

    async with db_engine.connect() as conn:
        (
            sales_order_cols,
            sales_order_checks,
            account_cols,
            customer_cols,
            customer_checks,
            invoice_indexes,
        ) = await conn.run_sync(_inspect)

    assert "shipped_at" in sales_order_cols
    assert "ck_sales_orders_shipped_has_shipped_at" in sales_order_checks
    assert "is_control" in account_cols
    assert "payment_terms_days" in customer_cols
    assert "ck_customers_payment_terms_days_range" in customer_checks
    assert "uq_invoices_order_live" in invoice_indexes
    assert invoice_indexes["uq_invoices_order_live"]["unique"] is True


@pytest.mark.asyncio
async def test_migration_0008_shipped_at_backfill_on_populated_database(
    db_engine: AsyncEngine,
) -> None:
    """R17's populated-upgrade test: a `SHIPPED` order that predates

    migration 0008 (no `shipped_at` column at all) must have `shipped_at`
    correctly backfilled from its own `sales.goods_shipped` outbox payload
    when the migration runs — not just work against a from-empty database
    (which every other test in this suite already exercises via the
    session-scoped `_run_migrations` fixture).

    Downgrades to before 0008 (dropping `shipped_at` and the receivables
    tables entirely), inserts a company/customer/product/SHIPPED-order/
    outbox-row by raw SQL (the schema at that point has no ORM mapping for
    the pre-0008 shape), then upgrades back to head and asserts the
    backfill produced the exact `shipped_at` the outbox payload carried.
    """
    from alembic import command
    from alembic.config import Config

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0008)
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()

    company_id = "11111111-1111-1111-1111-111111111111"
    customer_id = "22222222-2222-2222-2222-222222222222"
    product_id = "33333333-3333-3333-3333-333333333333"
    order_id = "44444444-4444-4444-4444-444444444444"
    outbox_id = "55555555-5555-5555-5555-555555555555"
    shipped_at_iso = "2026-08-01T03:04:05+00:00"

    async with engine.begin() as conn:
        uom_row = (await conn.execute(text("SELECT id FROM uom WHERE code = 'EA' LIMIT 1"))).first()
        assert uom_row is not None, "expected the autouse _seed_reference_data fixture to have run"
        uom_id = str(uom_row[0])

        await conn.execute(
            text(
                "INSERT INTO companies (id, code, name, functional_currency_code, is_active) "
                "VALUES (:id, 'BKFCO', 'Backfill Co', 'TWD', true)"
            ),
            {"id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO customers (id, code, name, currency_code, is_active, company_id) "
                "VALUES (:id, 'BKFCUST', 'Backfill Customer', 'TWD', true, :company_id)"
            ),
            {"id": customer_id, "company_id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO products (id, sku, name, uom_id, is_active, company_id) "
                "VALUES (:id, 'BKF-SKU', 'Backfill Widget', :uom_id, true, :company_id)"
            ),
            {"id": product_id, "uom_id": uom_id, "company_id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO sales_orders "
                "(id, company_id, order_no, customer_id, status, currency_code, "
                "snapshot_customer_code, snapshot_customer_name) "
                "VALUES (:id, :company_id, 'SO-BACKFILL-1', :customer_id, 'SHIPPED', 'TWD', "
                "'BKFCUST', 'Backfill Customer')"
            ),
            {"id": order_id, "company_id": company_id, "customer_id": customer_id},
        )
        await conn.execute(
            text(
                "INSERT INTO outbox (id, event_type, payload) "
                "VALUES (:id, 'sales.goods_shipped', "
                "CAST(:payload AS JSONB))"
            ),
            {
                "id": outbox_id,
                "payload": (
                    f'{{"company_id": "{company_id}", "source_id": "{order_id}", '
                    f'"order_no": "SO-BACKFILL-1", "lines": [], "total_cost": "0", '
                    f'"shipped_at": "{shipped_at_iso}"}}'
                ),
            },
        )

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT shipped_at FROM sales_orders WHERE id = :id"), {"id": order_id}
        )
        row = result.first()

    assert row is not None
    assert (
        row[0] is not None
    ), "migration 0008 must backfill shipped_at for a pre-existing SHIPPED order"
    assert row[0].isoformat() == "2026-08-01T03:04:05+00:00"


@pytest.mark.asyncio
async def test_migration_0008_shipped_at_backfill_rejects_zero_matching_outbox_events(
    db_engine: AsyncEngine,
) -> None:
    """Codex diff review (2026-08-15, second pass, finding 4) regression guard.

    The first fix-verification pass confirmed the preflight's SQL is
    correct for both the zero-match and multi-match cases (`LEFT JOIN ...
    HAVING count(ob.id) <> 1`), but pointed out test coverage only actually
    exercised the multi-match half — leaving a `LEFT JOIN` -> `INNER JOIN`
    regression free to pass every test in the suite (an `INNER JOIN` would
    just silently drop the zero-match order out of the preflight result
    entirely, since there is no source row to join against). This test
    forces a SHIPPED order with NO matching `sales.goods_shipped` outbox
    row — plus one *irrelevant* outbox row (right event_type, wrong
    `source_id`) to prove the `ON` clause's `source_id` match is doing real
    filtering, not just "any goods_shipped event in the table counts" —
    and asserts the migration's *preflight* raises (matching its own
    message), not just the redundant post-backfill backstop.
    """
    from alembic import command
    from alembic.config import Config

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0008)
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()

    company_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    customer_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    product_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    order_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    other_order_id = "12121212-1212-1212-1212-121212121212"
    decoy_outbox_id = "13131313-1313-1313-1313-131313131313"
    real_outbox_id = "14141414-1414-1414-1414-141414141414"

    async with engine.begin() as conn:
        uom_row = (await conn.execute(text("SELECT id FROM uom WHERE code = 'EA' LIMIT 1"))).first()
        assert uom_row is not None, "expected the autouse _seed_reference_data fixture to have run"
        uom_id = str(uom_row[0])

        await conn.execute(
            text(
                "INSERT INTO companies (id, code, name, functional_currency_code, is_active) "
                "VALUES (:id, 'ZEROCO', 'Zero-Match Backfill Co', 'TWD', true)"
            ),
            {"id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO customers (id, code, name, currency_code, is_active, company_id) "
                "VALUES (:id, 'ZEROCUST', 'Zero-Match Customer', 'TWD', true, :company_id)"
            ),
            {"id": customer_id, "company_id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO products (id, sku, name, uom_id, is_active, company_id) "
                "VALUES (:id, 'ZERO-SKU', 'Zero-Match Widget', :uom_id, true, :company_id)"
            ),
            {"id": product_id, "uom_id": uom_id, "company_id": company_id},
        )
        # The SHIPPED order under test — deliberately given NO matching
        # outbox row.
        await conn.execute(
            text(
                "INSERT INTO sales_orders "
                "(id, company_id, order_no, customer_id, status, currency_code, "
                "snapshot_customer_code, snapshot_customer_name) "
                "VALUES (:id, :company_id, 'SO-ZEROBACKFILL-1', :customer_id, 'SHIPPED', 'TWD', "
                "'ZEROCUST', 'Zero-Match Customer')"
            ),
            {"id": order_id, "company_id": company_id, "customer_id": customer_id},
        )
        # Decoy: a real `sales.goods_shipped` event, but for a DIFFERENT
        # order — proves the preflight's `ON ... source_id = so.id::text`
        # actually filters, rather than any goods_shipped row satisfying
        # the join.
        await conn.execute(
            text(
                "INSERT INTO outbox (id, event_type, payload) "
                "VALUES (:id, 'sales.goods_shipped', CAST(:payload AS JSONB))"
            ),
            {
                "id": decoy_outbox_id,
                "payload": (
                    f'{{"company_id": "{company_id}", "source_id": "{other_order_id}", '
                    f'"order_no": "SO-UNRELATED", "lines": [], "total_cost": "0", '
                    f'"shipped_at": "2026-08-01T00:00:00+00:00"}}'
                ),
            },
        )

    await core_db.dispose_engine()
    try:
        with pytest.raises(Exception, match="do not have exactly one matching"):
            await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    # Restore: insert the real matching outbox row so a clean `upgrade
    # head` can proceed, leaving the shared `db_engine` at head for every
    # other test in the suite.
    engine = core_db.get_engine()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO outbox (id, event_type, payload) "
                "VALUES (:id, 'sales.goods_shipped', CAST(:payload AS JSONB))"
            ),
            {
                "id": real_outbox_id,
                "payload": (
                    f'{{"company_id": "{company_id}", "source_id": "{order_id}", '
                    f'"order_no": "SO-ZEROBACKFILL-1", "lines": [], "total_cost": "0", '
                    f'"shipped_at": "2026-08-01T00:00:00+00:00"}}'
                ),
            },
        )

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()


@pytest.mark.asyncio
async def test_migration_0008_shipped_at_backfill_rejects_duplicate_outbox_events(
    db_engine: AsyncEngine,
) -> None:
    """Codex diff review (2026-08-15, finding 4) regression guard.

    `UPDATE ... FROM` join semantics are unspecified when a target row
    matches more than one source row — if a shipped order ever had TWO
    matching `sales.goods_shipped` outbox payloads (a violation of the
    idempotent-posting invariant this backfill relies on), the pre-fix
    migration would silently pick one of them instead of raising: its only
    check was "is shipped_at still NULL after the UPDATE?", which a
    multi-match row would trivially pass. This test forces that scenario
    (two outbox rows for the same order, different `shipped_at` values) and
    asserts the migration's preflight check now raises *before* writing
    anything, rather than silently choosing a value.
    """
    from alembic import command
    from alembic.config import Config

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0008)
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()

    company_id = "66666666-6666-6666-6666-666666666666"
    customer_id = "77777777-7777-7777-7777-777777777777"
    product_id = "88888888-8888-8888-8888-888888888888"
    order_id = "99999999-9999-9999-9999-999999999999"
    outbox_id_1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    outbox_id_2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

    async with engine.begin() as conn:
        uom_row = (await conn.execute(text("SELECT id FROM uom WHERE code = 'EA' LIMIT 1"))).first()
        assert uom_row is not None, "expected the autouse _seed_reference_data fixture to have run"
        uom_id = str(uom_row[0])

        await conn.execute(
            text(
                "INSERT INTO companies (id, code, name, functional_currency_code, is_active) "
                "VALUES (:id, 'DUPCO', 'Duplicate Backfill Co', 'TWD', true)"
            ),
            {"id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO customers (id, code, name, currency_code, is_active, company_id) "
                "VALUES (:id, 'DUPCUST', 'Duplicate Customer', 'TWD', true, :company_id)"
            ),
            {"id": customer_id, "company_id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO products (id, sku, name, uom_id, is_active, company_id) "
                "VALUES (:id, 'DUP-SKU', 'Duplicate Widget', :uom_id, true, :company_id)"
            ),
            {"id": product_id, "uom_id": uom_id, "company_id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO sales_orders "
                "(id, company_id, order_no, customer_id, status, currency_code, "
                "snapshot_customer_code, snapshot_customer_name) "
                "VALUES (:id, :company_id, 'SO-DUPBACKFILL-1', :customer_id, 'SHIPPED', 'TWD', "
                "'DUPCUST', 'Duplicate Customer')"
            ),
            {"id": order_id, "company_id": company_id, "customer_id": customer_id},
        )
        for outbox_id, shipped_at_iso in (
            (outbox_id_1, "2026-08-01T03:04:05+00:00"),
            (outbox_id_2, "2026-08-02T03:04:05+00:00"),
        ):
            await conn.execute(
                text(
                    "INSERT INTO outbox (id, event_type, payload) "
                    "VALUES (:id, 'sales.goods_shipped', CAST(:payload AS JSONB))"
                ),
                {
                    "id": outbox_id,
                    "payload": (
                        f'{{"company_id": "{company_id}", "source_id": "{order_id}", '
                        f'"order_no": "SO-DUPBACKFILL-1", "lines": [], "total_cost": "0", '
                        f'"shipped_at": "{shipped_at_iso}"}}'
                    ),
                },
            )

    await core_db.dispose_engine()
    try:
        with pytest.raises(Exception, match="do not have exactly one matching"):
            await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    # Restore: delete the duplicate outbox row so a clean `upgrade head` can
    # proceed, leaving the shared `db_engine` at head for every other test
    # in the suite — same contract the backfill test above relies on.
    engine = core_db.get_engine()
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM outbox WHERE id = :id"), {"id": outbox_id_2})

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()


@pytest.mark.asyncio
async def test_migration_0010_and_0011_seed_permissions_and_grant_all_to_admin(
    db_engine: AsyncEngine,
) -> None:
    """ADR-009 / ADR-010 / ADR-011: seeds the full permission catalog (45 -> 49)
    and grants every permission to the 'admin' role.
    """
    async with db_engine.connect() as conn:
        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        # 1 (0009) + 44 (0010) + 2 (0011) + 2 (customfield in 0012)
        # + 3 (workflow in 0013) + 3 (integration in 0014)
        # + 10 (purchase/supplier in 0015) + 8 (payables in 0016)
        # + 6 (costing in 0017) + 11 (mrp in 0018) + 11 (taiwan localization in 0020)
        # + 1 (platform.audit in 0021) + 2 (ledger.fx_revaluation in 0022)
        # + 3 (platform.i18n in 0023) = 107
        assert (
            perm_count == 107
        ), f"expected exactly 107 permissions in total catalog, got {perm_count}"

        admin_grants = await conn.scalar(
            text("SELECT COUNT(*) FROM role_permissions WHERE role_code = 'admin'")
        )
        assert (
            admin_grants == 107
        ), f"expected admin role to have all 107 permissions, got {admin_grants}"


@pytest.mark.asyncio
async def test_migration_0011_schema_matches_adr_010(db_engine: AsyncEngine) -> None:
    """Assert migration 0011 creates company_plugins table and constraints."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        cols = {c["name"]: c for c in inspector.get_columns("company_plugins")}
        fks = inspector.get_foreign_keys("company_plugins")
        uqs = inspector.get_unique_constraints("company_plugins")
        indexes = inspector.get_indexes("company_plugins")
        return cols, fks, uqs, indexes

    async with db_engine.connect() as conn:
        cols, fks, uqs, indexes = await conn.run_sync(_inspect)

        # Permissions check
        seeded_perms = (
            (
                await conn.execute(
                    text(
                        "SELECT code FROM permissions "
                        "WHERE code IN ('platform.plugin.read', 'platform.plugin.manage')"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert "id" in cols
    assert "company_id" in cols
    assert "plugin_name" in cols
    assert "is_enabled" in cols
    assert "config" in cols
    assert "created_at" in cols
    assert "updated_at" in cols
    assert "created_by" in cols
    assert "updated_by" in cols

    # FK constraint check
    company_fk = next((fk for fk in fks if fk["referred_table"] == "companies"), None)
    assert company_fk is not None
    assert company_fk["options"].get("ondelete") == "RESTRICT"

    # Unique constraint check
    assert any(uq["name"] == "uq_company_plugins_company_plugin" for uq in uqs)

    # Index check
    assert any(ix["name"] == "ix_company_plugins_company_id" for ix in indexes)

    assert set(seeded_perms) == {"platform.plugin.read", "platform.plugin.manage"}


@pytest.mark.asyncio
async def test_migration_0011_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0011 drops company_plugins and 2 permissions,
    and upgrade head restores them cleanly.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0011)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert "company_plugins" not in table_names

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 45

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert "company_plugins" in table_names

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0012_schema_matches_adr_011(db_engine: AsyncEngine) -> None:
    """Assert migration 0012 creates custom_field_definitions table and constraints."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        cols = {c["name"]: c for c in inspector.get_columns("custom_field_definitions")}
        fks = inspector.get_foreign_keys("custom_field_definitions")
        uqs = inspector.get_unique_constraints("custom_field_definitions")
        indexes = inspector.get_indexes("custom_field_definitions")
        check_constraints = inspector.get_check_constraints("custom_field_definitions")
        return cols, fks, uqs, indexes, check_constraints

    async with db_engine.connect() as conn:
        cols, fks, uqs, indexes, check_constraints = await conn.run_sync(_inspect)

        seeded_perms = (
            (
                await conn.execute(
                    text(
                        "SELECT code FROM permissions "
                        "WHERE code IN ('platform.customfield.read', 'platform.customfield.manage')"
                    )
                )
            )
            .scalars()
            .all()
        )

    expected_cols = {
        "id",
        "company_id",
        "entity_type",
        "field_key",
        "field_type",
        "label",
        "is_required",
        "is_active",
        "default_value",
        "validation_rules",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    assert expected_cols.issubset(cols.keys())

    # FK constraint check: company_id -> companies(id) ON DELETE RESTRICT
    company_fk = next((fk for fk in fks if fk["referred_table"] == "companies"), None)
    assert company_fk is not None
    assert company_fk["options"].get("ondelete") == "RESTRICT"

    # Unique constraint check: (company_id, entity_type, field_key)
    assert any(uq["name"] == "uq_custom_field_company_entity_key" for uq in uqs)

    # Index check: (company_id, entity_type)
    assert any(ix["name"] == "ix_custom_field_definitions_company_entity" for ix in indexes)

    # Check constraints (defense-in-depth at PostgreSQL DDL layer)
    ck_names = {ck["name"] for ck in check_constraints}
    expected_cks = {
        "ck_custom_field_key_format",
        "ck_custom_field_entity_type_valid",
        "ck_custom_field_type_valid",
        "ck_custom_field_validation_rules_is_object",
        "ck_custom_field_label_nonempty",
    }
    assert expected_cks.issubset(ck_names)

    # Permissions check
    assert set(seeded_perms) == {"platform.customfield.read", "platform.customfield.manage"}


@pytest.mark.asyncio
async def test_migration_0012_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0012 drops custom_field_definitions and 2 permissions,
    and upgrade head restores them cleanly.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0012)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert "custom_field_definitions" not in table_names

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 47

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert "custom_field_definitions" in table_names

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0013_schema_matches_adr_012(db_engine: AsyncEngine) -> None:  # noqa: PLR0915
    """Assert migration 0013 creates 4 workflow tables with constraints and indexes."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)

        def table_info(tbl: str) -> dict[str, Any]:
            return {
                "cols": {c["name"]: c for c in inspector.get_columns(tbl)},
                "fks": inspector.get_foreign_keys(tbl),
                "uqs": inspector.get_unique_constraints(tbl),
                "indexes": inspector.get_indexes(tbl),
                "checks": inspector.get_check_constraints(tbl),
            }

        return {
            "defs": table_info("workflow_definitions"),
            "steps": table_info("workflow_steps"),
            "insts": table_info("workflow_instances"),
            "logs": table_info("workflow_approval_logs"),
        }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded_perms = (
            (
                await conn.execute(
                    text(
                        "SELECT code FROM permissions "
                        "WHERE code IN ("
                        "'platform.workflow.read', "
                        "'platform.workflow.manage', "
                        "'platform.workflow.approve'"
                        ")"
                    )
                )
            )
            .scalars()
            .all()
        )

    # 1. workflow_definitions
    defs = schema["defs"]
    expected_defs_cols = {
        "id",
        "company_id",
        "entity_type",
        "transition",
        "name",
        "description",
        "is_active",
        "allow_self_approval",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    assert expected_defs_cols.issubset(defs["cols"].keys())
    assert any(uq["name"] == "uq_workflow_def_company_id" for uq in defs["uqs"])
    assert any(uq["name"] == "uq_workflow_def_company_entity_transition" for uq in defs["uqs"])
    defs_checks = {ck["name"] for ck in defs["checks"]}
    assert "ck_workflow_def_entity_transition_valid" in defs_checks
    assert "ck_workflow_def_name_nonempty" in defs_checks

    # 2. workflow_steps
    steps = schema["steps"]
    expected_steps_cols = {
        "id",
        "company_id",
        "definition_id",
        "step_order",
        "step_name",
        "min_amount",
        "required_permission",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    assert expected_steps_cols.issubset(steps["cols"].keys())
    assert steps["cols"]["min_amount"]["type"].precision == 20
    assert steps["cols"]["min_amount"]["type"].scale == 6
    assert any(fk["name"] == "fk_workflow_step_company_def" for fk in steps["fks"])
    assert any(uq["name"] == "uq_workflow_step_def_order" for uq in steps["uqs"])
    steps_checks = {ck["name"] for ck in steps["checks"]}
    assert "ck_workflow_step_order_positive" in steps_checks
    assert "ck_workflow_step_min_amount_nonnegative" in steps_checks
    assert "ck_workflow_step_name_nonempty" in steps_checks

    # 3. workflow_instances
    insts = schema["insts"]
    expected_insts_cols = {
        "id",
        "company_id",
        "definition_id",
        "entity_type",
        "entity_id",
        "transition",
        "status",
        "target_amount",
        "current_step_order",
        "steps_snapshot",
        "requested_by",
        "consumed_at",
        "consumed_by",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    assert expected_insts_cols.issubset(insts["cols"].keys())
    assert insts["cols"]["target_amount"]["type"].precision == 20
    assert insts["cols"]["target_amount"]["type"].scale == 6
    assert any(fk["name"] == "fk_workflow_instance_company_def" for fk in insts["fks"])
    assert any(uq["name"] == "uq_workflow_instance_company_id" for uq in insts["uqs"])
    insts_checks = {ck["name"] for ck in insts["checks"]}
    assert "ck_workflow_instance_entity_transition_valid" in insts_checks
    assert "ck_workflow_instance_status_valid" in insts_checks
    assert "ck_workflow_instance_target_amount_nonnegative" in insts_checks
    assert "ck_workflow_instance_steps_snapshot_is_array" in insts_checks
    assert "ck_workflow_instance_pending_has_step" in insts_checks
    assert "ck_workflow_instance_consumed_timestamp" in insts_checks
    assert any(
        ix["name"] == "uq_workflow_instance_active" and ix["unique"] is True
        for ix in insts["indexes"]
    )
    assert any(ix["name"] == "ix_workflow_instances_lookup" for ix in insts["indexes"])

    # 4. workflow_approval_logs
    logs = schema["logs"]
    expected_logs_cols = {
        "id",
        "company_id",
        "instance_id",
        "step_order",
        "step_name",
        "decision",
        "actor_id",
        "comment",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    assert expected_logs_cols.issubset(logs["cols"].keys())
    assert any(fk["name"] == "fk_workflow_log_company_instance" for fk in logs["fks"])
    assert any(uq["name"] == "uq_workflow_log_instance_step" for uq in logs["uqs"])
    logs_checks = {ck["name"] for ck in logs["checks"]}
    assert "ck_workflow_log_step_order_positive" in logs_checks
    assert "ck_workflow_log_step_name_nonempty" in logs_checks
    assert "ck_workflow_log_decision_valid" in logs_checks

    # 5. Seeded permissions
    assert set(seeded_perms) == {
        "platform.workflow.read",
        "platform.workflow.manage",
        "platform.workflow.approve",
    }


@pytest.mark.asyncio
async def test_migration_0013_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0013 drops 4 tables (even when populated with
    steps referencing seeded workflow permissions) and 3 permissions, and upgrade head
    restores them cleanly.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    workflow_tables = {
        "workflow_definitions",
        "workflow_steps",
        "workflow_instances",
        "workflow_approval_logs",
    }

    company_id = "91919191-9191-9191-9191-919191919191"
    def_id = "92929292-9292-9292-9292-929292929292"
    step_id = "93939393-9393-9393-9393-939393939393"
    inst_id = "94949494-9494-9494-9494-949494949494"
    log_id = "95959595-9595-9595-9595-959595959595"
    entity_id = "96969696-9696-9696-9696-969696969696"
    actor_id = "97979797-9797-9797-9797-979797979797"

    # Populate all 4 tables (including workflow_steps referencing 'platform.workflow.approve')
    # to prove downgrade() drops tables in safe FK dependency order before deleting permissions.
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO companies (id, code, name, functional_currency_code, is_active) "
                "VALUES (:id, 'WFCO', 'Workflow Test Co', 'TWD', true)"
            ),
            {"id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO workflow_definitions "
                "(id, company_id, entity_type, transition, name) "
                "VALUES (:id, :company_id, 'sales_order', 'confirm', 'SO Confirm Flow')"
            ),
            {"id": def_id, "company_id": company_id},
        )
        await conn.execute(
            text(
                "INSERT INTO workflow_steps "
                "(id, company_id, definition_id, step_order, step_name, min_amount, "
                "required_permission) "
                "VALUES (:id, :company_id, :def_id, 1, 'Step 1', 100.000000, "
                "'platform.workflow.approve')"
            ),
            {"id": step_id, "company_id": company_id, "def_id": def_id},
        )
        await conn.execute(
            text(
                "INSERT INTO workflow_instances "
                "(id, company_id, definition_id, entity_type, entity_id, transition, status, "
                "target_amount, current_step_order, steps_snapshot, requested_by) "
                "VALUES (:id, :company_id, :def_id, 'sales_order', :entity_id, 'confirm', "
                "'PENDING', "
                "500.000000, 1, '[]'::jsonb, :actor_id)"
            ),
            {
                "id": inst_id,
                "company_id": company_id,
                "def_id": def_id,
                "entity_id": entity_id,
                "actor_id": actor_id,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO workflow_approval_logs "
                "(id, company_id, instance_id, step_order, step_name, decision, actor_id) "
                "VALUES (:id, :company_id, :inst_id, 1, 'Step 1', 'APPROVE', :actor_id)"
            ),
            {"id": log_id, "company_id": company_id, "inst_id": inst_id, "actor_id": actor_id},
        )

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0013)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert not (workflow_tables & table_names)

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 49

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert workflow_tables.issubset(table_names)

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0014_schema_matches_adr_013(db_engine: AsyncEngine) -> None:
    """Assert migration 0014 creates 4 integration tables with constraints and indexes."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)

        def table_info(tbl: str) -> dict[str, Any]:
            return {
                "cols": {c["name"]: c for c in inspector.get_columns(tbl)},
                "fks": inspector.get_foreign_keys(tbl),
                "uqs": inspector.get_unique_constraints(tbl),
                "indexes": inspector.get_indexes(tbl),
                "checks": inspector.get_check_constraints(tbl),
            }

        return {
            "endpoints": table_info("webhook_endpoints"),
            "receipts": table_info("integration_outbox_receipts"),
            "deliveries": table_info("webhook_deliveries"),
            "jobs": table_info("integration_batch_jobs"),
        }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded_perms = (
            (
                await conn.execute(
                    text(
                        "SELECT code FROM permissions "
                        "WHERE code IN ("
                        "'platform.integration.read', "
                        "'platform.integration.manage', "
                        "'platform.integration.import'"
                        ")"
                    )
                )
            )
            .scalars()
            .all()
        )

    # 1. Permissions
    assert set(seeded_perms) == {
        "platform.integration.read",
        "platform.integration.manage",
        "platform.integration.import",
    }

    # 2. webhook_endpoints
    ep = schema["endpoints"]
    expected_ep_cols = {
        "id",
        "company_id",
        "name",
        "url",
        "signing_secret",
        "previous_signing_secret",
        "previous_secret_expires_at",
        "secret_prefix",
        "event_types",
        "is_active",
        "timeout_seconds",
        "max_attempts",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    assert expected_ep_cols.issubset(ep["cols"].keys())
    assert any(uq["name"] == "uq_webhook_endpoints_company_id" for uq in ep["uqs"])
    assert any(uq["name"] == "uq_webhook_endpoints_company_name" for uq in ep["uqs"])
    ep_checks = {ck["name"] for ck in ep["checks"]}
    assert "ck_webhook_endpoints_name_nonempty" in ep_checks
    assert "ck_webhook_endpoints_url_nonempty" in ep_checks
    assert "ck_webhook_endpoints_timeout" in ep_checks
    assert "ck_webhook_endpoints_max_attempts" in ep_checks

    # 3. integration_outbox_receipts
    rc = schema["receipts"]
    assert {"outbox_id", "processed_at"}.issubset(rc["cols"].keys())
    assert any(fk["referred_table"] == "outbox" for fk in rc["fks"])

    # 4. webhook_deliveries
    deliv = schema["deliveries"]
    expected_deliv_cols = {
        "id",
        "company_id",
        "endpoint_id",
        "outbox_event_id",
        "event_type",
        "payload",
        "status",
        "attempts",
        "max_attempts",
        "next_attempt_at",
        "lease_until",
        "last_http_status",
        "last_error",
        "delivered_at",
        "created_at",
        "updated_at",
    }
    assert expected_deliv_cols.issubset(deliv["cols"].keys())
    assert any(uq["name"] == "uq_webhook_deliveries_idempotency" for uq in deliv["uqs"])
    assert any(
        fk["referred_table"] == "webhook_endpoints"
        and set(fk["constrained_columns"]) == {"company_id", "endpoint_id"}
        for fk in deliv["fks"]
    )
    assert any(
        fk["referred_table"] == "outbox" and fk["constrained_columns"] == ["outbox_event_id"]
        for fk in deliv["fks"]
    )
    assert any(idx["name"] == "ix_webhook_deliveries_due" for idx in deliv["indexes"])
    assert any(idx["name"] == "ix_webhook_deliveries_endpoint" for idx in deliv["indexes"])
    deliv_checks = {ck["name"] for ck in deliv["checks"]}
    assert "ck_webhook_deliveries_status" in deliv_checks

    # 5. integration_batch_jobs
    jobs = schema["jobs"]
    expected_jobs_cols = {
        "id",
        "company_id",
        "job_type",
        "entity_type",
        "format",
        "status",
        "dry_run",
        "total_rows",
        "succeeded_rows",
        "failed_rows",
        "error_summary",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
    }
    assert expected_jobs_cols.issubset(jobs["cols"].keys())
    jobs_checks = {ck["name"] for ck in jobs["checks"]}
    assert "ck_integration_batch_jobs_type" in jobs_checks
    assert "ck_integration_batch_jobs_format" in jobs_checks
    assert "ck_integration_batch_jobs_status" in jobs_checks


@pytest.mark.asyncio
async def test_migration_0014_idempotent_downgrade_and_upgrade(
    db_engine: AsyncEngine,
) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0014 drops 4 tables and 3 permissions,
    and upgrade re-creates them cleanly.
    """
    import uuid

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    integration_tables = {
        "webhook_endpoints",
        "integration_outbox_receipts",
        "webhook_deliveries",
        "integration_batch_jobs",
    }

    company_id = uuid.uuid4()
    endpoint_id = uuid.uuid4()
    outbox_id = uuid.uuid4()
    delivery_id = uuid.uuid4()
    job_id = uuid.uuid4()

    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO companies (id, code, name, functional_currency_code, is_active) "
                "VALUES (:id, :code, :name, 'TWD', true)"
            ),
            {"id": company_id, "code": f"C_{company_id.hex[:6]}", "name": "Integration Co"},
        )
        await conn.execute(
            text(
                "INSERT INTO outbox (id, event_type, payload, occurred_at) "
                "VALUES (:id, 'sales.order_confirmed', "
                f'\'{{"company_id":"{company_id}"}}\'::jsonb, now())'
            ),
            {"id": outbox_id},
        )
        await conn.execute(
            text(
                "INSERT INTO webhook_endpoints "
                "(id, company_id, name, url, signing_secret, secret_prefix, event_types) "
                "VALUES (:id, :company_id, 'Test Webhook', 'https://example.com/wh', "
                "'whsec_secret', 'whsec_sec', '[\"sales.order_confirmed\"]'::jsonb)"
            ),
            {"id": endpoint_id, "company_id": company_id},
        )
        await conn.execute(
            text("INSERT INTO integration_outbox_receipts (outbox_id) VALUES (:outbox_id)"),
            {"outbox_id": outbox_id},
        )
        await conn.execute(
            text(
                "INSERT INTO webhook_deliveries "
                "(id, company_id, endpoint_id, outbox_event_id, event_type, payload, status) "
                "VALUES (:id, :company_id, :endpoint_id, :outbox_event_id, "
                "'sales.order_confirmed', '{}'::jsonb, 'PENDING')"
            ),
            {
                "id": delivery_id,
                "company_id": company_id,
                "endpoint_id": endpoint_id,
                "outbox_event_id": outbox_id,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO integration_batch_jobs "
                "(id, company_id, job_type, entity_type, format, status) "
                "VALUES (:id, :company_id, 'IMPORT', 'customer', 'CSV', 'COMPLETED')"
            ),
            {"id": job_id, "company_id": company_id},
        )

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0014)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert not (integration_tables & table_names)

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 52

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert integration_tables.issubset(table_names)

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0015_schema_matches_adr_014(db_engine: AsyncEngine) -> None:
    """Assert migration 0015 creates supplier/purchase tables, constraints, and enum value."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)

        def table_info(tbl: str) -> dict[str, Any]:
            return {
                "cols": {c["name"]: c for c in inspector.get_columns(tbl)},
                "fks": inspector.get_foreign_keys(tbl),
                "uqs": inspector.get_unique_constraints(tbl),
                "indexes": inspector.get_indexes(tbl),
                "checks": inspector.get_check_constraints(tbl),
            }

        return {
            "suppliers": table_info("suppliers"),
            "purchase_sequences": table_info("purchase_sequences"),
            "purchase_orders": table_info("purchase_orders"),
            "purchase_order_lines": table_info("purchase_order_lines"),
        }

    expected_new_perms = {
        "masterdata.supplier.create",
        "masterdata.supplier.read",
        "masterdata.supplier.update",
        "masterdata.supplier.delete",
        "purchase.order.create",
        "purchase.order.read",
        "purchase.order.update",
        "purchase.order.confirm",
        "purchase.order.cancel",
        "purchase.order.receive",
    }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded_perms = (
            (
                await conn.execute(
                    text("SELECT code FROM permissions WHERE code = ANY(:codes)"),
                    {"codes": list(expected_new_perms)},
                )
            )
            .scalars()
            .all()
        )
        stock_move_types = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'stock_move_type'"
                    )
                )
            )
            .scalars()
            .all()
        )
        po_statuses = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'purchase_order_status'"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert set(seeded_perms) == expected_new_perms
    assert "RECEIPT" in stock_move_types
    assert set(po_statuses) == {"DRAFT", "CONFIRMED", "CANCELLED", "RECEIVED"}

    sup = schema["suppliers"]
    assert {
        "id",
        "company_id",
        "code",
        "name",
        "currency_code",
        "payment_terms_days",
        "is_active",
        "custom_data",
        "created_at",
        "updated_at",
    }.issubset(sup["cols"].keys())
    assert any(uq["name"] == "uq_suppliers_company_code" for uq in sup["uqs"])
    assert any(ck["name"] == "ck_suppliers_payment_terms_days_range" for ck in sup["checks"])

    po = schema["purchase_orders"]
    assert {
        "id",
        "company_id",
        "order_no",
        "supplier_id",
        "status",
        "currency_code",
        "total",
        "snapshot_supplier_code",
        "snapshot_supplier_name",
        "confirmed_at",
        "cancelled_at",
        "received_at",
        "custom_data",
    }.issubset(po["cols"].keys())
    assert any(uq["name"] == "uq_purchase_orders_company_order_no" for uq in po["uqs"])
    po_checks = {ck["name"] for ck in po["checks"]}
    assert {
        "ck_purchase_orders_total_nonneg",
        "ck_purchase_orders_confirmed_has_snapshot",
        "ck_purchase_orders_received_has_received_at",
    }.issubset(po_checks)

    pol = schema["purchase_order_lines"]
    assert {
        "id",
        "company_id",
        "order_id",
        "line_no",
        "product_id",
        "qty",
        "uom_id",
        "unit_cost",
        "unit_cost_is_override",
        "snapshot_sku",
        "snapshot_product_name",
        "amount",
    }.issubset(pol["cols"].keys())
    assert any(uq["name"] == "uq_purchase_order_lines_order_line_no" for uq in pol["uqs"])
    pol_checks = {ck["name"] for ck in pol["checks"]}
    assert {
        "ck_purchase_order_lines_qty_positive",
        "ck_purchase_order_lines_unit_cost_nonneg",
        "ck_purchase_order_lines_amount_nonneg",
    }.issubset(pol_checks)


@pytest.mark.asyncio
async def test_migration_0015_downgrade_upgrade_cycle_is_safe(
    db_engine: AsyncEngine,
) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0015 drops purchase/supplier tables & 10 perms,
    and upgrade head restores them cleanly (including guarded ADD VALUE 'RECEIPT').
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    new_tables = {
        "suppliers",
        "purchase_sequences",
        "purchase_orders",
        "purchase_order_lines",
    }

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0015)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert not (new_tables & table_names)

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 55

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert new_tables.issubset(table_names)

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0016_schema_matches_adr_015(db_engine: AsyncEngine) -> None:
    """Assert migration 0016 creates payables tables, constraints, partial indexes & 8 perms."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)

        def table_info(tbl: str) -> dict[str, Any]:
            return {
                "cols": {c["name"]: c for c in inspector.get_columns(tbl)},
                "fks": inspector.get_foreign_keys(tbl),
                "uqs": inspector.get_unique_constraints(tbl),
                "indexes": inspector.get_indexes(tbl),
                "checks": inspector.get_check_constraints(tbl),
            }

        return {
            "payables_sequences": table_info("payables_sequences"),
            "vendor_bills": table_info("vendor_bills"),
            "vendor_payments": table_info("vendor_payments"),
            "vendor_payment_allocation_commands": table_info("vendor_payment_allocation_commands"),
            "vendor_payment_allocations": table_info("vendor_payment_allocations"),
        }

    expected_new_perms = {
        "payables.bill.create",
        "payables.bill.read",
        "payables.bill.void",
        "payables.payment.create",
        "payables.payment.read",
        "payables.payment.void",
        "payables.payment.allocate",
        "payables.report.read",
    }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded_perms = (
            (
                await conn.execute(
                    text("SELECT code FROM permissions WHERE code = ANY(:codes)"),
                    {"codes": list(expected_new_perms)},
                )
            )
            .scalars()
            .all()
        )
        bill_statuses = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'vendor_bill_status'"
                    )
                )
            )
            .scalars()
            .all()
        )
        pay_statuses = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'vendor_payment_status'"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert set(seeded_perms) == expected_new_perms
    assert set(bill_statuses) == {"OPEN", "PARTIAL", "PAID", "VOIDED"}
    assert set(pay_statuses) == {"ISSUED", "VOIDED"}

    vb = schema["vendor_bills"]
    assert {
        "id",
        "company_id",
        "bill_no",
        "order_id",
        "supplier_id",
        "supplier_invoice_no",
        "status",
        "currency_code",
        "order_received_at",
        "bill_date",
        "due_date",
        "total",
        "settled_amount",
        "snapshot_supplier_code",
        "snapshot_supplier_name",
        "voided_at",
        "custom_data",
    }.issubset(vb["cols"].keys())
    assert any(uq["name"] == "uq_vendor_bills_company_bill_no" for uq in vb["uqs"])
    vb_indexes = {idx["name"] for idx in vb["indexes"]}
    assert {
        "uq_vendor_bills_order_live",
        "uq_vendor_bills_supplier_invoice_no_live",
    }.issubset(vb_indexes)
    vb_checks = {ck["name"] for ck in vb["checks"]}
    assert {
        "ck_vendor_bills_total_positive",
        "ck_vendor_bills_settled_amount_bounds",
        "ck_vendor_bills_status_settled_amount_consistency",
        "ck_vendor_bills_voided_at_consistency",
        "ck_vendor_bills_due_date_after_bill_date",
        "ck_vendor_bills_bill_date_after_receipt",
        "ck_vendor_bills_invoice_no_nonempty",
    }.issubset(vb_checks)

    vp = schema["vendor_payments"]
    assert {
        "id",
        "company_id",
        "payment_no",
        "supplier_id",
        "status",
        "external_ref",
        "currency_code",
        "amount",
        "allocated_amount",
        "paid_at",
        "voided_at",
        "custom_data",
    }.issubset(vp["cols"].keys())
    vp_uqs = {uq["name"] for uq in vp["uqs"]}
    assert {
        "uq_vendor_payments_company_payment_no",
        "uq_vendor_payments_company_external_ref",
    }.issubset(vp_uqs)
    vp_checks = {ck["name"] for ck in vp["checks"]}
    assert {
        "ck_vendor_payments_amount_positive",
        "ck_vendor_payments_allocated_amount_bounds",
        "ck_vendor_payments_voided_zero_allocated",
        "ck_vendor_payments_voided_at_consistency",
    }.issubset(vp_checks)

    cmd = schema["vendor_payment_allocation_commands"]
    assert any(
        uq["name"] == "uq_vendor_payment_alloc_cmds_payment_request_ref" for uq in cmd["uqs"]
    )

    alloc = schema["vendor_payment_allocations"]
    assert any(
        ck["name"] == "ck_vendor_payment_allocations_amount_positive" for ck in alloc["checks"]
    )


@pytest.mark.asyncio
async def test_migration_0016_downgrade_upgrade_cycle_is_safe(
    db_engine: AsyncEngine,
) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0016 drops payables tables/8 perms

    and upgrade restores cleanly.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    payables_tables = {
        "payables_sequences",
        "vendor_bills",
        "vendor_payments",
        "vendor_payment_allocation_commands",
        "vendor_payment_allocations",
    }

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0016)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert not (payables_tables & table_names)

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 65

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert payables_tables.issubset(table_names)

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0017_schema_matches_adr_016(db_engine: AsyncEngine) -> None:
    """Assert migration 0017 creates costing tables, constraints, enums & 6 perms."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)

        def table_info(tbl: str) -> dict[str, Any]:
            return {
                "cols": {c["name"]: c for c in inspector.get_columns(tbl)},
                "fks": inspector.get_foreign_keys(tbl),
                "uqs": inspector.get_unique_constraints(tbl),
                "indexes": inspector.get_indexes(tbl),
                "checks": inspector.get_check_constraints(tbl),
            }

        return {
            "costing_sequences": table_info("costing_sequences"),
            "product_cost_summaries": table_info("product_cost_summaries"),
            "cost_moves": table_info("cost_moves"),
            "cost_adjustments": table_info("cost_adjustments"),
        }

    expected_new_perms = {
        "costing.summary.read",
        "costing.move.read",
        "costing.adjustment.create",
        "costing.adjustment.read",
        "costing.adjustment.void",
        "costing.report.read",
    }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded_perms = (
            (
                await conn.execute(
                    text("SELECT code FROM permissions WHERE code = ANY(:codes)"),
                    {"codes": list(expected_new_perms)},
                )
            )
            .scalars()
            .all()
        )
        move_types = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'cost_move_type'"
                    )
                )
            )
            .scalars()
            .all()
        )
        adj_types = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'cost_adjustment_type'"
                    )
                )
            )
            .scalars()
            .all()
        )
        adj_statuses = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'cost_adjustment_status'"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert set(seeded_perms) == expected_new_perms
    assert {"RECEIPT", "SHIPMENT", "LANDED_COST", "PPV", "REVALUATION"}.issubset(set(move_types))
    assert set(adj_types) == {"LANDED_COST", "PPV", "REVALUATION"}
    assert set(adj_statuses) == {"POSTED", "VOIDED"}

    pcs = schema["product_cost_summaries"]
    assert {
        "company_id",
        "product_id",
        "tracked_qty",
        "total_cost_value",
        "moving_avg_cost",
    }.issubset(pcs["cols"].keys())
    pcs_checks = {ck["name"] for ck in pcs["checks"]}
    assert {
        "ck_product_cost_summaries_qty_nonneg",
        "ck_product_cost_summaries_value_nonneg",
        "ck_product_cost_summaries_avg_cost_nonneg",
        "ck_product_cost_summaries_zero_qty_zero_value",
    }.issubset(pcs_checks)

    cm = schema["cost_moves"]
    assert {
        "id",
        "company_id",
        "product_id",
        "move_type",
        "qty_delta",
        "value_delta",
        "unit_cost",
        "resulting_qty",
        "resulting_value",
        "resulting_avg_cost",
        "source_type",
        "source_id",
    }.issubset(cm["cols"].keys())
    cm_indexes = {idx["name"] for idx in cm["indexes"]}
    assert "uq_cost_moves_source" in cm_indexes
    cm_checks = {ck["name"] for ck in cm["checks"]}
    assert {
        "ck_cost_moves_unit_cost_nonneg",
        "ck_cost_moves_resulting_qty_nonneg",
        "ck_cost_moves_resulting_value_nonneg",
        "ck_cost_moves_resulting_avg_cost_nonneg",
    }.issubset(cm_checks)

    ca = schema["cost_adjustments"]
    assert {
        "id",
        "company_id",
        "adjustment_no",
        "adjustment_type",
        "status",
        "product_id",
        "order_id",
        "amount",
        "adjustment_date",
        "reason",
        "voided_at",
        "custom_data",
    }.issubset(ca["cols"].keys())
    assert any(uq["name"] == "uq_cost_adjustments_company_no" for uq in ca["uqs"])
    ca_checks = {ck["name"] for ck in ca["checks"]}
    assert {
        "ck_cost_adjustments_amount_nonzero",
        "ck_cost_adjustments_landed_cost_positive",
        "ck_cost_adjustments_po_required",
        "ck_cost_adjustments_reason_nonempty",
        "ck_cost_adjustments_voided_at_consistency",
    }.issubset(ca_checks)


@pytest.mark.asyncio
async def test_migration_0017_downgrade_upgrade_cycle_is_safe(
    db_engine: AsyncEngine,
) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0017 drops costing tables/6 perms."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    costing_tables = {
        "costing_sequences",
        "product_cost_summaries",
        "cost_moves",
        "cost_adjustments",
    }

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0017)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert not (costing_tables & table_names)

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 73

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert costing_tables.issubset(table_names)

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0018_schema_matches_adr_017(db_engine: AsyncEngine) -> None:
    """Assert migration 0018 creates MRP tables, constraints, enums & 11 perms."""
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)

        def table_info(tbl: str) -> dict[str, Any]:
            return {
                "cols": {c["name"]: c for c in inspector.get_columns(tbl)},
                "fks": inspector.get_foreign_keys(tbl),
                "uqs": inspector.get_unique_constraints(tbl),
                "indexes": inspector.get_indexes(tbl),
                "checks": inspector.get_check_constraints(tbl),
            }

        return {
            "mrp_sequences": table_info("mrp_sequences"),
            "boms": table_info("boms"),
            "bom_lines": table_info("bom_lines"),
            "work_orders": table_info("work_orders"),
            "work_order_lines": table_info("work_order_lines"),
            "work_order_transactions": table_info("work_order_transactions"),
        }

    expected_new_perms = {
        "mrp.bom.create",
        "mrp.bom.read",
        "mrp.bom.update",
        "mrp.work_order.create",
        "mrp.work_order.read",
        "mrp.work_order.update",
        "mrp.work_order.confirm",
        "mrp.work_order.cancel",
        "mrp.work_order.issue",
        "mrp.work_order.receive",
        "mrp.plan.read",
    }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded_perms = (
            (
                await conn.execute(
                    text("SELECT code FROM permissions WHERE code = ANY(:codes)"),
                    {"codes": list(expected_new_perms)},
                )
            )
            .scalars()
            .all()
        )
        wo_statuses = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'work_order_status'"
                    )
                )
            )
            .scalars()
            .all()
        )
        tx_types = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'work_order_tx_type'"
                    )
                )
            )
            .scalars()
            .all()
        )
        stock_types = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'stock_move_type'"
                    )
                )
            )
            .scalars()
            .all()
        )
        cost_types = (
            (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'cost_move_type'"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert set(seeded_perms) == expected_new_perms
    assert set(wo_statuses) == {"DRAFT", "CONFIRMED", "IN_PROGRESS", "COMPLETED", "CANCELLED"}
    assert set(tx_types) == {"MATERIAL_ISSUE", "MATERIAL_RETURN", "PRODUCTION_RECEIPT"}
    for val in ("PRODUCTION_ISSUE", "PRODUCTION_RETURN", "PRODUCTION_RECEIPT"):
        assert val in stock_types
        assert val in cost_types

    boms = schema["boms"]
    assert {"id", "company_id", "code", "product_id", "uom_id", "output_qty", "is_active"}.issubset(
        boms["cols"].keys()
    )
    assert any(idx["name"] == "uq_boms_company_product_active" for idx in boms["indexes"])
    assert {"ck_boms_output_qty_positive", "ck_boms_code_nonempty"}.issubset(
        {ck["name"] for ck in boms["checks"]}
    )

    wo = schema["work_orders"]
    assert {
        "id",
        "company_id",
        "wo_no",
        "bom_id",
        "product_id",
        "status",
        "planned_qty",
        "completed_qty",
        "wip_balance",
        "snapshot_sku",
        "snapshot_product_name",
    }.issubset(wo["cols"].keys())
    assert {
        "ck_work_orders_planned_qty_positive",
        "ck_work_orders_completed_qty_bounds",
        "ck_work_orders_wip_balance_nonneg",
        "ck_work_orders_completed_zero_wip",
        "ck_work_orders_cancelled_clean",
        "ck_work_orders_confirmed_has_snapshot",
    }.issubset({ck["name"] for ck in wo["checks"]})

    wtx = schema["work_order_transactions"]
    assert any(uq["name"] == "uq_work_order_tx_wo_request_ref" for uq in wtx["uqs"])


@pytest.mark.asyncio
async def test_migration_0018_downgrade_upgrade_cycle_is_safe(
    db_engine: AsyncEngine,
) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0018 drops MRP tables/11 perms."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    mrp_tables = {
        "mrp_sequences",
        "boms",
        "bom_lines",
        "work_orders",
        "work_order_lines",
        "work_order_transactions",
    }

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0018)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert not (mrp_tables & table_names)

            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 79

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert mrp_tables.issubset(table_names)

        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107


@pytest.mark.asyncio
async def test_migration_0019_schema_and_rls_matches_adr_018(
    db_engine: AsyncEngine,
) -> None:
    """Verify 0019 staging hardening widens webhook secrets, enhances sessions,
    creates mini_erp_app + GUC helpers, and enables + forces RLS on all 44 tenant tables.
    """
    from sqlalchemy import inspect

    expected_rls_tables = {
        "accounting_periods",
        "accounts",
        "bom_lines",
        "boms",
        "company_plugins",
        "cost_adjustments",
        "cost_moves",
        "costing_sequences",
        "custom_field_definitions",
        "customers",
        "integration_batch_jobs",
        "invoices",
        "journal_entries",
        "journal_lines",
        "ledger_sequences",
        "mrp_sequences",
        "payables_sequences",
        "payment_allocation_commands",
        "payment_allocations",
        "payments",
        "product_cost_summaries",
        "products",
        "purchase_order_lines",
        "purchase_orders",
        "purchase_sequences",
        "receivables_sequences",
        "sales_order_lines",
        "sales_orders",
        "sales_sequences",
        "stock_moves",
        "stock_summary",
        "suppliers",
        "vendor_bills",
        "vendor_payment_allocation_commands",
        "vendor_payment_allocations",
        "vendor_payments",
        "webhook_endpoints",
        "work_order_lines",
        "work_order_transactions",
        "work_orders",
        "workflow_approval_logs",
        "workflow_definitions",
        "workflow_instances",
        "workflow_steps",
    }
    expected_non_rls_tables = {
        "alembic_version",
        "companies",
        "currencies",
        "exchange_rates",
        "integration_outbox_receipts",
        "outbox",
        "permissions",
        "role_permissions",
        "roles",
        "sessions",
        "uom",
        "uom_conversions",
        "user_company_roles",
        "users",
        "webhook_deliveries",
    }
    assert len(expected_rls_tables) == 44

    def _inspect(
        sync_conn: Connection,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        insp = inspect(sync_conn)
        ep_cols = {c["name"]: c for c in insp.get_columns("webhook_endpoints")}
        sess_cols = {c["name"]: c for c in insp.get_columns("sessions")}
        sess_indexes = [dict(idx) for idx in insp.get_indexes("sessions")]
        return ep_cols, sess_cols, sess_indexes

    async with db_engine.connect() as conn:
        ep_cols, sess_cols, sess_indexes = await conn.run_sync(_inspect)

        assert getattr(ep_cols["signing_secret"]["type"], "length", None) == 512
        assert getattr(ep_cols["previous_signing_secret"]["type"], "length", None) == 512

        assert {"last_active_at", "ip_address", "user_agent"}.issubset(sess_cols.keys())
        assert sess_cols["last_active_at"]["nullable"] is False
        assert sess_cols["ip_address"]["nullable"] is True
        assert getattr(sess_cols["ip_address"]["type"], "length", None) == 64
        assert sess_cols["user_agent"]["nullable"] is True
        assert getattr(sess_cols["user_agent"]["type"], "length", None) == 255
        assert any(
            idx["name"] == "ix_sessions_user_id_expires_at"
            and idx["column_names"] == ["user_id", "expires_at"]
            for idx in sess_indexes
        )

        role_row = (
            await conn.execute(
                text(
                    "SELECT rolsuper, rolbypassrls, rolcanlogin "
                    "FROM pg_roles WHERE rolname = 'mini_erp_app'"
                )
            )
        ).one()
        assert role_row == (False, False, False)

        fn_names = set(
            (
                await conn.execute(
                    text(
                        "SELECT proname FROM pg_proc "
                        "WHERE proname IN ('app_current_company_id', 'app_begin_rls_tx')"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert fn_names == {"app_current_company_id", "app_begin_rls_tx"}

        rls_rows = (
            await conn.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r'"
                )
            )
        ).all()
        rls_map = {name: (rls, force) for name, rls, force in rls_rows}
        assert set(rls_map.keys()) >= expected_rls_tables | expected_non_rls_tables
        for t in expected_rls_tables:
            assert rls_map[t] == (True, True), f"Expected RLS enabled+forced on {t}"
        for t in expected_non_rls_tables:
            assert rls_map[t] == (False, False), f"Expected no RLS on global/queue table {t}"


@pytest.mark.asyncio
async def test_migration_0019_downgrade_upgrade_cycle_is_safe(
    db_engine: AsyncEngine,
) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0019 removes RLS policies/helpers/session
    extensions and restores webhook column lengths, and upgrade head restores everything.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0019)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            rls_enabled = (
                await conn.execute(
                    text(
                        "SELECT c.relname FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                        "  AND (c.relrowsecurity OR c.relforcerowsecurity)"
                    )
                )
            ).all()
            assert rls_enabled == []

            policy_count = await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM pg_policies "
                    "WHERE schemaname = 'public' AND policyname = 'tenant_isolation_policy'"
                )
            )
            assert policy_count == 0

            fn_count = await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM pg_proc "
                    "WHERE proname IN ('app_current_company_id', 'app_begin_rls_tx')"
                )
            )
            assert fn_count == 0

            def _check_downgraded(sync_conn: Connection) -> tuple[set[str], int | None]:
                insp = inspect(sync_conn)
                sess_cols = {c["name"] for c in insp.get_columns("sessions")}
                ep_cols = {c["name"]: c for c in insp.get_columns("webhook_endpoints")}
                return sess_cols, getattr(ep_cols["signing_secret"]["type"], "length", None)

            sess_cols, secret_len = await conn.run_sync(_check_downgraded)
            assert not ({"last_active_at", "ip_address", "user_agent"} & sess_cols)
            assert secret_len == 255

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        forced_count = await conn.scalar(
            text(
                "SELECT COUNT(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                "  AND c.relrowsecurity AND c.relforcerowsecurity"
            )
        )
        assert forced_count == 58


@pytest.mark.asyncio
async def test_migration_0020_schema_and_rls_matches_adr_019(db_engine: AsyncEngine) -> None:
    """Assert migration 0020 creates all 10 Phase 4 localization tables with forced RLS."""
    from sqlalchemy import inspect

    phase4_tables = {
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
    }
    expected_new_perms = {
        "tw_einvoice.config.manage",
        "tw_einvoice.track.read",
        "tw_einvoice.track.manage",
        "tw_einvoice.document.read",
        "tw_einvoice.document.manage",
        "tw_tax.voucher.read",
        "tw_tax.voucher.manage",
        "tw_tax.declaration.read",
        "tw_tax.declaration.manage",
        "tw_reports.report.read",
        "tw_reports.mapping.manage",
    }

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        return {
            tbl: {
                "cols": {c["name"]: c for c in inspector.get_columns(tbl)},
                "uqs": {uq["name"] for uq in inspector.get_unique_constraints(tbl)},
                "indexes": {ix["name"] for ix in inspector.get_indexes(tbl)},
                "checks": {ck["name"] for ck in inspector.get_check_constraints(tbl)},
            }
            for tbl in phase4_tables
        }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded_perms = set(
            (
                await conn.execute(
                    text("SELECT code FROM permissions WHERE code = ANY(:codes)"),
                    {"codes": list(expected_new_perms)},
                )
            )
            .scalars()
            .all()
        )
        assert seeded_perms == expected_new_perms

        rls_rows = (
            await conn.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r'"
                )
            )
        ).all()
        rls_map = {name: (rls, force) for name, rls, force in rls_rows}
        for tbl in phase4_tables:
            assert rls_map[tbl] == (True, True), f"Expected RLS enabled+forced on {tbl}"
        assert sum(1 for v in rls_map.values() if v == (True, True)) == 58

    docs = schema["tw_einvoice_documents"]
    assert "uq_tw_einvoice_docs_ar_invoice_live" in docs["indexes"]
    assert "uq_tw_einvoice_docs_company_gui" in docs["uqs"]
    assert "void_reason" in schema["tw_einvoice_allowances"]["cols"]
    assert "reclass_seq" in schema["tw_tax_vouchers"]["cols"]
    assert "uq_tw_tax_vouchers_source_live" in schema["tw_tax_vouchers"]["indexes"]
    gw = schema["tw_einvoice_gateway_configs"]
    assert isinstance(gw["cols"]["encrypted_api_secret"]["type"], type(sa_text_type())) or str(
        gw["cols"]["encrypted_api_secret"]["type"]
    ).upper().startswith("TEXT")


def sa_text_type() -> Any:
    from sqlalchemy import Text

    return Text()


@pytest.mark.asyncio
async def test_migration_0020_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0020 cleanly removes all 10 tables, enums,
    and 11 perms, and upgrade head restores everything including forced RLS.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    phase4_tables = {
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
    }

    await core_db.dispose_engine()
    engine = core_db.get_engine()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO companies (id, code, name, functional_currency_code, is_active) "
                "VALUES ('aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee', 'DW20', 'Downgrade20', "
                "'TWD', true)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO company_plugins (id, company_id, plugin_name, is_enabled, config) "
                "VALUES ('11111111-bbbb-cccc-dddd-eeeeeeeeeeee', "
                "'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee', 'tw_tax', true, '{}'::jsonb)"
            )
        )

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0020)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert not (phase4_tables & table_names)
            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 90
            orphan_plugins = await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM company_plugins "
                    "WHERE plugin_name IN ('tw_einvoice', 'tw_tax', 'tw_reports')"
                )
            )
            assert orphan_plugins == 0

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert phase4_tables.issubset(table_names)
        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107
        forced_count = await conn.scalar(
            text(
                "SELECT COUNT(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                "  AND c.relrowsecurity AND c.relforcerowsecurity"
            )
        )
        assert forced_count == 58


@pytest.mark.asyncio
async def test_migration_0021_schema_rls_and_immutability_matches_adr_020(
    db_engine: AsyncEngine,
) -> None:
    """Verify migration 0021 creates audit_logs, immutability trigger, SELECT/INSERT grants,
    forced RLS (55 tables), and platform.audit.read (102 permissions).
    """
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        return {
            "cols": {c["name"]: c for c in inspector.get_columns("audit_logs")},
            "indexes": {ix["name"] for ix in inspector.get_indexes("audit_logs")},
            "checks": {ck["name"] for ck in inspector.get_check_constraints("audit_logs")},
            "fks": inspector.get_foreign_keys("audit_logs"),
        }

    async with db_engine.connect() as conn:
        schema = await conn.run_sync(_inspect)
        seeded = (
            await conn.execute(
                text("SELECT code FROM permissions WHERE code = 'platform.audit.read'")
            )
        ).scalar_one_or_none()
        assert seeded == "platform.audit.read"

        privs = {
            row[0]
            for row in (
                await conn.execute(
                    text(
                        "SELECT privilege_type FROM information_schema.role_table_grants "
                        "WHERE grantee = 'mini_erp_app' AND table_name = 'audit_logs'"
                    )
                )
            ).all()
        }
        assert privs == {"SELECT", "INSERT"}

        trg = (
            await conn.execute(
                text(
                    "SELECT tgname FROM pg_trigger "
                    "WHERE tgname = 'trg_audit_logs_immutable' "
                    "  AND tgrelid = 'audit_logs'::regclass"
                )
            )
        ).scalar_one_or_none()
        assert trg == "trg_audit_logs_immutable"

        rls = (
            await conn.execute(
                text(
                    "SELECT c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = 'audit_logs'"
                )
            )
        ).one()
        assert tuple(rls) == (True, True)

    expected_cols = {
        "id",
        "company_id",
        "occurred_at",
        "actor_id",
        "actor_is_system",
        "session_id",
        "ip_address",
        "user_agent",
        "request_id",
        "source",
        "action",
        "entity_type",
        "entity_id",
        "before_state",
        "after_state",
        "record_hash",
    }
    assert expected_cols.issubset(schema["cols"].keys())
    assert {
        "ix_audit_logs_company_occurred_at",
        "ix_audit_logs_company_entity",
        "ix_audit_logs_company_actor",
    }.issubset(schema["indexes"])
    assert {
        "ck_audit_logs_source_valid",
        "ck_audit_logs_action_nonempty",
        "ck_audit_logs_entity_type_nonempty",
        "ck_audit_logs_entity_id_nonempty",
        "ck_audit_logs_record_hash_hex64",
    }.issubset(schema["checks"])
    company_fk = next((fk for fk in schema["fks"] if fk["referred_table"] == "companies"), None)
    assert company_fk is not None
    assert company_fk["options"].get("ondelete") == "RESTRICT"


@pytest.mark.asyncio
async def test_migration_0021_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0021 removes audit_logs/trigger/perm and
    upgrade head restores forced RLS (55 tables) and permissions (102).
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0021)

        engine = core_db.get_engine()
        async with engine.connect() as conn:
            table_names = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert "audit_logs" not in table_names
            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 101
            forced_count = await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "  AND c.relrowsecurity AND c.relforcerowsecurity"
                )
            )
            assert forced_count == 54

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        assert "audit_logs" in table_names
        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107
        forced_count = await conn.scalar(
            text(
                "SELECT COUNT(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                "  AND c.relrowsecurity AND c.relforcerowsecurity"
            )
        )
        assert forced_count == 58


@pytest.mark.asyncio
async def test_migration_0022_schema_rls_and_constraints_matches_adr_021(
    db_engine: AsyncEngine,
) -> None:
    """Verify migration 0022 adds FX columns, fx_revaluation_* tables, CHECKs,
    SELECT/INSERT runtime grants, forced RLS (57 tables), and 104 permissions.
    """
    from sqlalchemy import inspect

    def _inspect(sync_conn: Connection) -> Any:
        inspector = inspect(sync_conn)
        return {
            "tables": set(inspector.get_table_names()),
            "er_checks": {ck["name"] for ck in inspector.get_check_constraints("exchange_rates")},
            "er_indexes": {ix["name"] for ix in inspector.get_indexes("exchange_rates")},
            "po_cols": {c["name"] for c in inspector.get_columns("purchase_orders")},
            "inv_cols": {c["name"] for c in inspector.get_columns("invoices")},
            "pa_cols": {c["name"] for c in inspector.get_columns("payment_allocations")},
            "bill_cols": {c["name"] for c in inspector.get_columns("vendor_bills")},
            "vpa_cols": {c["name"] for c in inspector.get_columns("vendor_payment_allocations")},
            "run_checks": {
                ck["name"] for ck in inspector.get_check_constraints("fx_revaluation_runs")
            },
            "line_checks": {
                ck["name"] for ck in inspector.get_check_constraints("fx_revaluation_lines")
            },
        }

    async with db_engine.connect() as conn:
        info = await conn.run_sync(_inspect)
        assert {"fx_revaluation_runs", "fx_revaluation_lines"}.issubset(info["tables"])
        assert {
            "ck_exchange_rates_rate_positive",
            "ck_exchange_rates_distinct_currencies",
        }.issubset(info["er_checks"])
        assert "ix_exchange_rates_pair_date" in info["er_indexes"]
        assert {
            "received_exchange_rate",
            "received_rate_date",
            "received_functional_total",
        }.issubset(info["po_cols"])
        assert {
            "exchange_rate",
            "rate_date",
            "functional_total",
            "functional_settled_amount",
        }.issubset(info["inv_cols"])
        assert {
            "allocation_date",
            "invoice_functional_amount",
            "payment_functional_amount",
            "realized_fx_gain_loss",
        }.issubset(info["pa_cols"])
        assert {
            "exchange_rate",
            "rate_date",
            "functional_total",
            "receipt_functional_total",
            "functional_settled_amount",
        }.issubset(info["bill_cols"])
        assert {
            "allocation_date",
            "bill_functional_amount",
            "payment_functional_amount",
            "realized_fx_gain_loss",
        }.issubset(info["vpa_cols"])
        assert "ck_fx_revaluation_runs_auto_reverse_consistency" in info["run_checks"]
        assert "ck_fx_revaluation_lines_gain_loss_sign" in info["line_checks"]

        for tbl in ("fx_revaluation_runs", "fx_revaluation_lines"):
            privs = {
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT privilege_type FROM information_schema.role_table_grants "
                            "WHERE grantee = 'mini_erp_app' AND table_name = :t"
                        ),
                        {"t": tbl},
                    )
                ).all()
            }
            assert privs == {"SELECT", "INSERT"}

        fx_perms = {
            row[0]
            for row in (
                await conn.execute(
                    text(
                        "SELECT code FROM permissions "
                        "WHERE code IN ('ledger.fx_revaluation.read', 'ledger.fx_revaluation.run')"
                    )
                )
            ).all()
        }
        assert fx_perms == {"ledger.fx_revaluation.read", "ledger.fx_revaluation.run"}


@pytest.mark.asyncio
async def test_migration_0022_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0022 removes FX revaluation tables/perms and
    upgrade head restores forced RLS (57 tables) and permissions (104).
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0022)
        engine = core_db.get_engine()
        async with engine.connect() as conn:
            tables = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert "fx_revaluation_runs" not in tables
            assert "fx_revaluation_lines" not in tables
            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 102
            forced_count = await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "  AND c.relrowsecurity AND c.relforcerowsecurity"
                )
            )
            assert forced_count == 55

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
        assert {"fx_revaluation_runs", "fx_revaluation_lines"}.issubset(tables)
        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107
        forced_count = await conn.scalar(
            text(
                "SELECT COUNT(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                "  AND c.relrowsecurity AND c.relforcerowsecurity"
            )
        )
        assert forced_count == 58


_BEFORE_MIGRATION_0023 = "a6b7c8d9e0f1"


@pytest.mark.asyncio
async def test_migration_0023_schema_rls_and_constraints_matches_adr_022(
    db_engine: AsyncEngine,
) -> None:
    """Verify migration 0023 adds translation tables, locale defaults, CHECKs,
    forced RLS (58 tables), and 107 permissions.
    """
    from sqlalchemy import inspect

    async with db_engine.connect() as conn:
        tables = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
        assert {"entity_translations", "global_translations"}.issubset(tables)

        comp_cols = await conn.run_sync(
            lambda sync_conn: {c["name"] for c in inspect(sync_conn).get_columns("companies")}
        )
        user_cols = await conn.run_sync(
            lambda sync_conn: {c["name"] for c in inspect(sync_conn).get_columns("users")}
        )
        assert "default_locale" in comp_cols
        assert "preferred_locale" in user_cols

        perm_codes = set((await conn.execute(text("SELECT code FROM permissions"))).scalars().all())
        assert {
            "platform.i18n.read",
            "platform.i18n.manage",
            "platform.i18n.global_manage",
        }.issubset(perm_codes)

        rls = (
            await conn.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = 'entity_translations'"
                )
            )
        ).one()
        assert (rls.relrowsecurity, rls.relforcerowsecurity) == (True, True)


@pytest.mark.asyncio
async def test_migration_0023_downgrade_upgrade_cycle_is_safe(db_engine: AsyncEngine) -> None:
    """Verify downgrade to _BEFORE_MIGRATION_0023 removes i18n tables/cols/perms and
    upgrade head restores forced RLS (58 tables) and permissions (107).
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from app.core import db as core_db

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    await core_db.dispose_engine()
    try:
        await asyncio.to_thread(command.downgrade, cfg, _BEFORE_MIGRATION_0023)
        engine = core_db.get_engine()
        async with engine.connect() as conn:
            tables = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )
            assert "entity_translations" not in tables
            assert "global_translations" not in tables
            perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
            assert perm_count == 104
            forced_count = await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "  AND c.relrowsecurity AND c.relforcerowsecurity"
                )
            )
            assert forced_count == 57

        await core_db.dispose_engine()
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        await core_db.dispose_engine()

    engine = core_db.get_engine()
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
        assert {"entity_translations", "global_translations"}.issubset(tables)
        perm_count = await conn.scalar(text("SELECT COUNT(*) FROM permissions"))
        assert perm_count == 107
        forced_count = await conn.scalar(
            text(
                "SELECT COUNT(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                "  AND c.relrowsecurity AND c.relforcerowsecurity"
            )
        )
        assert forced_count == 58
