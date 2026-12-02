"""DB-level immutability, tamper-detection, and lock-free concurrency tests for `platform.audit`."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import app.main  # noqa: F401
from app.core.authorization import ActorContext, actor_context
from app.core.tenancy import company_context
from app.modules.masterdata import service as masterdata_service
from app.modules.masterdata.schemas import CustomerCreate
from app.platform.audit import service as audit_service
from tests._auth_helpers import setup_company_with_admin


@pytest.mark.asyncio
async def test_audit_logs_immutable_privileges_trigger_and_tamper_detection(
    client: AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
) -> None:
    co = await setup_company_with_admin(client, code="AUDIMM")
    cust_resp = await client.post(
        "/api/v1/customers",
        json={"code": "IMM-01", "name": "Immutable Check", "currency_code": "TWD"},
        headers=co.headers,
    )
    assert cust_resp.status_code == 201

    logs = (
        await client.get(
            "/api/v1/audit/logs",
            params={"entity_type": "customer"},
            headers=co.headers,
        )
    ).json()["items"]
    assert len(logs) == 1
    log_id = uuid.UUID(logs[0]["id"])

    # 1. Runtime role `mini_erp_app` cannot UPDATE or DELETE `audit_logs`
    with company_context(co.company_id):
        with pytest.raises(DBAPIError):
            await db_session.execute(
                text("UPDATE audit_logs SET action = 'FORGED' WHERE id = :id"),
                {"id": str(log_id)},
            )
        await db_session.rollback()

        with pytest.raises(DBAPIError):
            await db_session.execute(
                text("DELETE FROM audit_logs WHERE id = :id"),
                {"id": str(log_id)},
            )
        await db_session.rollback()

    # 2. Even table-owner / superuser Core connection is blocked by trg_audit_logs_immutable
    async with db_engine.begin() as owner_conn:
        with pytest.raises(DBAPIError, match="append-only and immutable"):
            await owner_conn.execute(
                text("UPDATE audit_logs SET action = 'FORGED' WHERE id = :id"),
                {"id": str(log_id)},
            )
    async with db_engine.begin() as owner_conn:
        with pytest.raises(DBAPIError, match="append-only and immutable"):
            await owner_conn.execute(
                text("DELETE FROM audit_logs WHERE id = :id"),
                {"id": str(log_id)},
            )

    # 3. Simulated trigger-bypass storage corruption is caught by verify_company_audit_integrity
    async with db_engine.begin() as owner_conn:
        await owner_conn.execute(
            text("ALTER TABLE audit_logs DISABLE TRIGGER trg_audit_logs_immutable")
        )
        try:
            await owner_conn.execute(
                text(
                    "UPDATE audit_logs "
                    "SET after_state = jsonb_set(after_state, '{name}', '\"TAMPERED\"') "
                    "WHERE id = :id"
                ),
                {"id": str(log_id)},
            )
        finally:
            await owner_conn.execute(
                text("ALTER TABLE audit_logs ENABLE TRIGGER trg_audit_logs_immutable")
            )

    actor = ActorContext(user_id=uuid.uuid4(), permission_codes=frozenset({"platform.audit.read"}))
    with company_context(co.company_id), actor_context(actor):
        report = await audit_service.verify_company_audit_integrity(db_session)
        assert report.is_valid is False
        assert report.corrupted_ids == [log_id]

    api_row = (await client.get(f"/api/v1/audit/logs/{log_id}", headers=co.headers)).json()
    assert api_row["hash_verified"] is False


@pytest.mark.asyncio
async def test_concurrent_same_tenant_writes_audit_cleanly_without_deadlocks(
    client: AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
) -> None:
    co = await setup_company_with_admin(client, code="AUDCONC")
    session_factory = async_sessionmaker(db_engine, expire_on_commit=False)
    actor = ActorContext(
        user_id=uuid.uuid4(),
        permission_codes=frozenset({"masterdata.customer.create", "platform.audit.read"}),
    )

    async def _create_one(idx: int) -> uuid.UUID:
        async with session_factory() as s:
            with company_context(co.company_id), actor_context(actor):
                row = await masterdata_service.create_customer(
                    s,
                    CustomerCreate(
                        code=f"CONC-{idx:02d}",
                        name=f"Concurrent Co {idx}",
                        credit_limit=Decimal("100"),
                        currency_code="TWD",
                    ),
                )
                return row.id

    created_ids = await asyncio.gather(*[_create_one(i) for i in range(6)])
    assert len(set(created_ids)) == 6

    with company_context(co.company_id), actor_context(actor):
        logs = await audit_service.list_audit_logs(db_session, entity_type="customer")
        assert logs.total == 6
        report = await audit_service.verify_company_audit_integrity(db_session)
        assert report.is_valid is True
        assert report.corrupted_ids == []


@pytest.mark.asyncio
async def test_sync_standard_cost_uses_for_no_key_update_no_deadlock_with_stock_move_fk(
    client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    """H-1: `sync_standard_cost` (`FOR NO KEY UPDATE`) does not deadlock with `stock_moves` FK."""
    from sqlalchemy import select

    from app.modules.costing import service as costing_service
    from app.modules.costing.models import ProductCostSummary
    from app.modules.inventory.models import StockMove, StockMoveType
    from app.modules.masterdata.models import Product, Uom

    co = await setup_company_with_admin(client, code="AUDDLK")
    actor = ActorContext(
        user_id=uuid.uuid4(),
        permission_codes=frozenset({"costing.adjustment.create", "platform.audit.read"}),
    )
    session_factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async with session_factory() as setup_s:
        with company_context(co.company_id), actor_context(actor):
            uom = (await setup_s.scalars(select(Uom).where(Uom.code == "EA"))).first()
            assert uom is not None
            prod = Product(
                company_id=co.company_id,
                sku="DLK-P1",
                name="Deadlock Probe Product",
                uom_id=uom.id,
                list_price=Decimal("100.000000"),
                standard_cost=Decimal("40.000000"),
            )
            setup_s.add(prod)
            await setup_s.flush()
            setup_s.add(
                ProductCostSummary(
                    company_id=co.company_id,
                    product_id=prod.id,
                    tracked_qty=Decimal("10.000000"),
                    total_cost_value=Decimal("550.000000"),
                    moving_avg_cost=Decimal("55.000000"),
                )
            )
            await setup_s.commit()
            prod_id = prod.id

    # Reproduce exact AB-BA schedule:
    # Tx B inserts into stock_moves (acquires FOR KEY SHARE on products(prod_id)) and waits;
    # Tx A runs sync_standard_cost (acquires FOR UPDATE on product_cost_summaries, then
    # FOR NO KEY UPDATE on products(prod_id) — MUST NOT block on Tx B's FOR KEY SHARE!).
    tx_b_locked = asyncio.Event()
    tx_a_done = asyncio.Event()

    async def _tx_b() -> None:
        async with session_factory() as s_b:
            with company_context(co.company_id), actor_context(actor):
                s_b.add(
                    StockMove(
                        company_id=co.company_id,
                        product_id=prod_id,
                        qty_delta=Decimal("1.000000"),
                        move_type=StockMoveType.RECEIPT,
                        source_type="deadlock_probe",
                        source_id=uuid.uuid4(),
                    )
                )
                await s_b.flush()
                tx_b_locked.set()
                await asyncio.wait_for(tx_a_done.wait(), timeout=5.0)
                await s_b.commit()

    async def _tx_a() -> None:
        await asyncio.wait_for(tx_b_locked.wait(), timeout=5.0)
        async with session_factory() as s_a:
            with company_context(co.company_id), actor_context(actor):
                await costing_service.sync_standard_cost(s_a, prod_id)
                await s_a.commit()
        tx_a_done.set()

    await asyncio.gather(_tx_b(), _tx_a())
