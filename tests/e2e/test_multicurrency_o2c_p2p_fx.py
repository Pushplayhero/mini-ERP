"""End-to-end multi-currency O2C, P2P, GR/IR FX clearing, residual dust, and rebuild tests."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.cli import rebuild_ap_balances, rebuild_ar_balances
from app.core.tenancy import company_context
from app.modules.masterdata.models import ExchangeRate
from tests._auth_helpers import setup_company_with_admin
from tests.conftest import company_headers
from tests.ledger._helpers import create_period


async def _seed_chart(client: AsyncClient, company_id: uuid.UUID) -> None:
    specs = [
        ("1000", "Cash", "asset", False),
        ("1100", "Accounts Receivable", "asset", True),
        ("1300", "Inventory", "asset", False),
        ("2000", "Accounts Payable", "liability", True),
        ("2110", "Accrued Purchases", "liability", True),
        ("4000", "Sales Revenue", "revenue", False),
        ("5000", "COGS", "expense", False),
        ("7130", "Realized FX Gain", "revenue", False),
        ("7135", "Unrealized FX Gain", "revenue", False),
        ("7530", "Realized FX Loss", "expense", False),
        ("7535", "Unrealized FX Loss", "expense", False),
    ]
    for code, name, acct_type, is_control in specs:
        r = await client.post(
            "/api/v1/accounts",
            json={"code": code, "name": name, "type": acct_type, "is_control": is_control},
            headers=company_headers(company_id),
        )
        assert r.status_code == 201, r.text


async def _tb(client: AsyncClient, company_id: uuid.UUID) -> dict[str, Decimal]:
    r = await client.get("/api/v1/reports/trial-balance", headers=company_headers(company_id))
    assert r.status_code == 200, r.text
    return {
        row["account_code"]: Decimal(row["total_debit"]) - Decimal(row["total_credit"])
        for row in r.json()
    }


async def _upsert_rate(
    db_session: AsyncSession,
    from_currency: str,
    to_currency: str,
    rate: Decimal,
    rate_date: date,
) -> None:
    stmt = (
        pg_insert(ExchangeRate)
        .values(
            from_currency_code=from_currency,
            to_currency_code=to_currency,
            rate=rate,
            rate_date=rate_date,
        )
        .on_conflict_do_update(
            index_elements=["from_currency_code", "to_currency_code", "rate_date"],
            set_={"rate": rate},
        )
    )
    await db_session.execute(stmt)
    await db_session.commit()


@pytest.mark.asyncio
async def test_e2e_p2p_foreign_currency_gr_ir_fx_clearing_and_settlement(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    auth = await setup_company_with_admin(client, code="FXP2P1")
    cid = auth.company_id
    headers = company_headers(cid)
    await _seed_chart(client, cid)
    await create_period(client, cid, 2026, 6)
    await create_period(client, cid, 2026, 7)
    await create_period(client, cid, 2026, 12)
    await _upsert_rate(db_session, "USD", "TWD", Decimal("30.0000000000"), date(2026, 6, 10))

    uom_id = (await client.get("/api/v1/uom", headers=headers)).json()[0]["id"]
    sup = (
        await client.post(
            "/api/v1/suppliers",
            json={"code": "USD-SUP", "name": "US Vendor", "currency_code": "USD"},
            headers=headers,
        )
    ).json()
    prod = (
        await client.post(
            "/api/v1/products",
            json={
                "sku": "IMP-01",
                "name": "Imported IC",
                "uom_id": uom_id,
                "list_price": "10",
                "standard_cost": "0",
            },
            headers=headers,
        )
    ).json()

    po = (
        await client.post(
            "/api/v1/purchase-orders",
            json={
                "supplier_id": sup["id"],
                "lines": [{"product_id": prod["id"], "qty": "10", "unit_cost": "10"}],
            },
            headers=headers,
        )
    ).json()
    assert (
        await client.post(f"/api/v1/purchase-orders/{po['id']}/confirm", headers=headers)
    ).status_code == 200

    # 1. Receive PO @ explicit rate 30.00 -> 1300 Inv = 3000, 2110 GR/IR = -3000
    recv = await client.post(
        f"/api/v1/purchase-orders/{po['id']}/receive",
        json={"exchange_rate": "30.00", "rate_date": "2026-06-10"},
        headers=headers,
    )
    assert recv.status_code == 200, recv.text
    assert Decimal(recv.json()["received_functional_total"]) == Decimal("3000.000000")

    # Backdate received_at for clean June bill test (under tenant RLS context)
    with company_context(cid):
        await db_session.execute(
            text("UPDATE purchase_orders SET received_at = :ts WHERE id = :oid"),
            {"ts": datetime(2026, 6, 10, tzinfo=UTC), "oid": uuid.UUID(po["id"])},
        )
        await db_session.commit()

    cost_rows = (
        await client.get(
            "/api/v1/costing/summaries",
            params={"product_id": prod["id"]},
            headers=headers,
        )
    ).json()
    assert len(cost_rows) == 1
    assert Decimal(cost_rows[0]["total_cost_value"]) == Decimal("3000.000000")
    assert Decimal(cost_rows[0]["moving_avg_cost"]) == Decimal("300.000000")

    # 2. Bill PO @ 31.00 -> 2110 cleared (0), 2000 AP = -3100, 7530 FX Loss = +100
    bill = await client.post(
        "/api/v1/payables/bills",
        json={
            "order_id": po["id"],
            "supplier_invoice_no": "US-INV-001",
            "bill_date": "2026-06-15",
            "exchange_rate": "31.00",
            "rate_date": "2026-06-15",
        },
        headers=headers,
    )
    assert bill.status_code == 201, bill.text
    bill_data = bill.json()
    assert Decimal(bill_data["receipt_functional_total"]) == Decimal("3000.000000")
    assert Decimal(bill_data["functional_total"]) == Decimal("3100.000000")

    tb_after_bill = await _tb(client, cid)
    assert tb_after_bill["1300"] == Decimal("3000.000000")
    assert tb_after_bill["2110"] == Decimal("0.000000")
    assert tb_after_bill["2000"] == Decimal("-3100.000000")
    assert tb_after_bill["7530"] == Decimal("100.000000")

    # AP aging matches GL 2000 exactly in functional currency and exposes txn_net_total
    ap_aging = (await client.get("/api/v1/payables/reports/ap-aging", headers=headers)).json()
    assert len(ap_aging) == 1
    assert Decimal(ap_aging[0]["net_total"]) == Decimal("3100.000000")
    assert ap_aging[0]["txn_currency_code"] == "USD"
    assert Decimal(ap_aging[0]["txn_net_total"]) == Decimal("100.000000")

    # 3. Pay supplier @ 29.50 (2950 TWD) & allocate -> 7130 FX Gain = -150, 2000 AP = 0
    vpay = await client.post(
        "/api/v1/payables/payments",
        json={
            "supplier_id": sup["id"],
            "external_ref": "FX-APAY-1",
            "amount": "100",
            "paid_at": "2026-07-05T00:00:00Z",
            "exchange_rate": "29.50",
            "rate_date": "2026-07-05",
            "allocation_date": "2026-07-05",
            "allocations": [{"bill_id": bill_data["id"], "amount": "100"}],
        },
        headers=headers,
    )
    assert vpay.status_code == 201, vpay.text

    tb_final = await _tb(client, cid)
    assert tb_final["2000"] == Decimal("0.000000")
    assert tb_final["2110"] == Decimal("0.000000")
    assert tb_final["1000"] == Decimal("-2950.000000")
    assert tb_final["7530"] == Decimal("100.000000")
    assert tb_final["7130"] == Decimal("-150.000000")

    # Aging empty once fully settled
    ap_aging_final = (await client.get("/api/v1/payables/reports/ap-aging", headers=headers)).json()
    assert ap_aging_final == []

    # Simulate consistent PARTIAL drift and verify rebuild_ap_balances restores PAID + exact totals
    with company_context(cid):
        await db_session.execute(
            text(
                "UPDATE vendor_bills "
                "SET status = 'PARTIAL', settled_amount = 1.000000, "
                "    functional_settled_amount = 1.000000 "
                "WHERE id = :bid"
            ),
            {"bid": uuid.UUID(bill_data["id"])},
        )
        await db_session.commit()
    summary = await rebuild_ap_balances.rebuild_ap_balances()
    assert summary.bills_updated >= 1
    bill_after = (
        await client.get(f"/api/v1/payables/bills/{bill_data['id']}", headers=headers)
    ).json()
    assert bill_after["status"] == "paid"
    assert Decimal(bill_after["functional_settled_amount"]) == Decimal("3100.000000")


@pytest.mark.asyncio
async def test_e2e_ar_partial_settlement_residual_exhaustion_and_rebuild(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    auth = await setup_company_with_admin(client, code="FXARDUST")
    cid = auth.company_id
    headers = company_headers(cid)
    await _seed_chart(client, cid)
    await create_period(client, cid, 2026, 6)
    await create_period(client, cid, 2026, 7)

    await _upsert_rate(db_session, "USD", "TWD", Decimal("30.3333330000"), date(2026, 6, 1))

    uom_id = (await client.get("/api/v1/uom", headers=headers)).json()[0]["id"]
    cust = (
        await client.post(
            "/api/v1/customers",
            json={"code": "DUST-C", "name": "Residual Test Buyer", "currency_code": "USD"},
            headers=headers,
        )
    ).json()
    prod = (
        await client.post(
            "/api/v1/products",
            json={
                "sku": "DUST-P",
                "name": "Dust Item",
                "uom_id": uom_id,
                "list_price": "100",
                "standard_cost": "0",
            },
            headers=headers,
        )
    ).json()
    assert (
        await client.post(
            "/api/v1/inventory/adjustments",
            json={"product_id": prod["id"], "qty_delta": "10", "reason": "initial stock"},
            headers=headers,
        )
    ).status_code == 201
    order = (
        await client.post(
            "/api/v1/sales-orders",
            json={
                "customer_id": cust["id"],
                "lines": [{"product_id": prod["id"], "qty": "1", "unit_price": "100"}],
            },
            headers=headers,
        )
    ).json()
    await client.post(f"/api/v1/sales-orders/{order['id']}/confirm", headers=headers)
    await client.post(f"/api/v1/sales-orders/{order['id']}/ship", headers=headers)
    with company_context(cid):
        await db_session.execute(
            text("UPDATE sales_orders SET shipped_at = :ts WHERE id = :oid"),
            {"ts": datetime(2026, 6, 1, tzinfo=UTC), "oid": uuid.UUID(order["id"])},
        )
        await db_session.commit()

    inv = (
        await client.post(
            "/api/v1/receivables/invoices",
            json={"order_id": order["id"], "invoice_date": "2026-06-01"},
            headers=headers,
        )
    ).json()
    assert Decimal(inv["functional_total"]) == Decimal("3033.333300")

    pay = (
        await client.post(
            "/api/v1/receivables/payments",
            json={
                "customer_id": cust["id"],
                "external_ref": "DUST-PAY-1",
                "amount": "100",
                "received_at": "2026-06-15T00:00:00Z",
                "exchange_rate": "30.777777",
                "rate_date": "2026-06-15",
            },
            headers=headers,
        )
    ).json()

    for idx, tranche in enumerate(("33.33", "33.33", "33.34"), start=1):
        resp = await client.post(
            f"/api/v1/receivables/payments/{pay['id']}/allocations",
            json={
                "request_ref": f"DUST-ALLOC-{idx}",
                "allocation_date": "2026-06-20",
                "allocations": [{"invoice_id": inv["id"], "amount": tranche}],
            },
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    tb = await _tb(client, cid)
    assert tb["1100"] == Decimal("0.000000")
    inv_done = (
        await client.get(f"/api/v1/receivables/invoices/{inv['id']}", headers=headers)
    ).json()
    assert inv_done["status"] == "paid"
    assert Decimal(inv_done["functional_settled_amount"]) == Decimal("3033.333300")

    # Simulate consistent PARTIAL drift and verify rebuild_ar_balances restores PAID + exact totals
    with company_context(cid):
        await db_session.execute(
            text(
                "UPDATE invoices "
                "SET status = 'PARTIAL', settled_amount = 0.000001, "
                "    functional_settled_amount = 0.000001 "
                "WHERE id = :iid"
            ),
            {"iid": uuid.UUID(inv["id"])},
        )
        await db_session.commit()
    summary = await rebuild_ar_balances.rebuild_ar_balances()
    assert summary.invoices_updated >= 1
    inv_rebuilt = (
        await client.get(f"/api/v1/receivables/invoices/{inv['id']}", headers=headers)
    ).json()
    assert inv_rebuilt["status"] == "paid"
    assert Decimal(inv_rebuilt["functional_settled_amount"]) == Decimal("3033.333300")
