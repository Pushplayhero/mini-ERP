"""Tests for dual-currency manual journal entries, FX rate API, and period-end revaluation."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenancy import company_context
from app.modules.masterdata.models import ExchangeRate
from app.platform.audit.capture import AUDITED_ORM_TABLES
from tests._auth_helpers import setup_company_with_admin
from tests.conftest import company_headers
from tests.ledger._helpers import create_account, create_period


async def _seed_fx_accounts(client: AsyncClient, company_id: uuid.UUID) -> dict[str, str]:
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
    out: dict[str, str] = {}
    for code, name, acct_type, is_control in specs:
        resp = await client.post(
            "/api/v1/accounts",
            json={"code": code, "name": name, "type": acct_type, "is_control": is_control},
            headers=company_headers(company_id),
        )
        assert resp.status_code == 201, resp.text
        out[code] = resp.json()["id"]
    return out


async def _get_tb_map(
    client: AsyncClient, company_id: uuid.UUID, period_id: str | None = None
) -> dict[str, Decimal]:
    params = {"period_id": period_id} if period_id else {}
    resp = await client.get(
        "/api/v1/reports/trial-balance",
        params=params,
        headers=company_headers(company_id),
    )
    assert resp.status_code == 200, resp.text
    out: dict[str, Decimal] = {}
    for row in resp.json():
        net = Decimal(row["total_debit"]) - Decimal(row["total_credit"])
        out[row["account_code"]] = net
    return out


@pytest.mark.asyncio
async def test_dual_currency_journal_entry_and_rate_resolve_api(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    auth = await setup_company_with_admin(client, code="FXJE01")
    cid = auth.company_id
    headers = company_headers(cid)
    cash = await create_account(client, cid, "1000", "Cash")
    rev = await create_account(client, cid, "4000", "Revenue", "revenue")
    await create_period(client, cid, 2026, 6)

    await _upsert_rate(db_session, "USD", "TWD", Decimal("31.5000000000"), date(2026, 6, 10))

    # Resolve API returns latest direct rate <= as_of_date
    r_ok = await client.get(
        "/api/v1/exchange-rates/resolve",
        params={"from_currency": "usd", "to_currency": "twd", "as_of_date": "2026-06-15"},
        headers=headers,
    )
    assert r_ok.status_code == 200, r_ok.text
    assert Decimal(r_ok.json()["rate"]) == Decimal("31.5")

    # Inverse direction fails closed with 422
    r_inv = await client.get(
        "/api/v1/exchange-rates/resolve",
        params={"from_currency": "TWD", "to_currency": "USD", "as_of_date": "2026-06-15"},
        headers=headers,
    )
    assert r_inv.status_code == 422

    # Mismatched txn * exchange_rate rejected 422
    bad_je = await client.post(
        "/api/v1/journal-entries",
        json={
            "entry_date": "2026-06-15",
            "lines": [
                {
                    "account_id": str(cash),
                    "currency_code": "USD",
                    "txn_debit": "100",
                    "debit": "3000",  # should be 3150!
                    "exchange_rate": "31.5",
                },
                {
                    "account_id": str(rev),
                    "currency_code": "TWD",
                    "txn_credit": "3000",
                    "credit": "3000",
                    "exchange_rate": "1",
                },
            ],
        },
        headers=headers,
    )
    assert bad_je.status_code == 422, bad_je.text

    # Valid dual-currency manual JE succeeds
    ok_je = await client.post(
        "/api/v1/journal-entries",
        json={
            "entry_date": "2026-06-15",
            "lines": [
                {
                    "account_id": str(cash),
                    "currency_code": "USD",
                    "txn_debit": "100",
                    "debit": "3150",
                    "exchange_rate": "31.5",
                },
                {
                    "account_id": str(rev),
                    "currency_code": "TWD",
                    "txn_credit": "3150",
                    "credit": "3150",
                    "exchange_rate": "1",
                },
            ],
        },
        headers=headers,
    )
    assert ok_je.status_code == 201, ok_je.text
    tb = await _get_tb_map(client, cid)
    assert tb["1000"] == Decimal("3150.000000")
    assert tb["4000"] == Decimal("-3150.000000")


async def _create_and_ship_usd_order(
    client: AsyncClient,
    db_session: AsyncSession,
    cid: uuid.UUID,
    *,
    shipped_at_dt: datetime,
) -> tuple[dict[str, str], dict[str, str]]:
    from sqlalchemy import text

    headers = company_headers(cid)
    uom_id = (await client.get("/api/v1/uom", headers=headers)).json()[0]["id"]
    cust = (
        await client.post(
            "/api/v1/customers",
            json={"code": "USD-C1", "name": "US Buyer", "currency_code": "USD"},
            headers=headers,
        )
    ).json()
    prod = (
        await client.post(
            "/api/v1/products",
            json={
                "sku": "FX-SKU-1",
                "name": "Export Widget",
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
    assert (
        await client.post(f"/api/v1/sales-orders/{order['id']}/confirm", headers=headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/sales-orders/{order['id']}/ship", headers=headers)
    ).status_code == 200
    with company_context(cid):
        await db_session.execute(
            text("UPDATE sales_orders SET shipped_at = :ts WHERE id = :oid"),
            {"ts": shipped_at_dt, "oid": uuid.UUID(order["id"])},
        )
        await db_session.commit()
    return cust, order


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


async def _seed_rates(db_session: AsyncSession) -> None:
    await _upsert_rate(db_session, "USD", "TWD", Decimal("30.0000000000"), date(2026, 6, 15))
    await _upsert_rate(db_session, "USD", "TWD", Decimal("31.0000000000"), date(2026, 6, 30))
    await _upsert_rate(db_session, "USD", "TWD", Decimal("31.5000000000"), date(2026, 7, 15))


@pytest.mark.asyncio
async def test_period_end_fx_revaluation_with_auto_reversal_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    assert "fx_revaluation_runs" in AUDITED_ORM_TABLES
    assert "fx_revaluation_lines" in AUDITED_ORM_TABLES

    auth_a = await setup_company_with_admin(client, code="FXRVA")
    auth_b = await setup_company_with_admin(client, code="FXRVB")
    cid = auth_a.company_id
    headers = company_headers(cid)
    await _seed_fx_accounts(client, cid)
    p_jun = (await create_period(client, cid, 2026, 6))["id"]
    p_jul = (await create_period(client, cid, 2026, 7))["id"]

    await _seed_rates(db_session)

    cust, order = await _create_and_ship_usd_order(
        client,
        db_session,
        cid,
        shipped_at_dt=datetime(2026, 6, 15, tzinfo=UTC),
    )

    # Partner currency cannot be mutated after orders exist (409)
    patch_ccy = await client.patch(
        f"/api/v1/customers/{cust['id']}",
        json={"currency_code": "TWD"},
        headers=headers,
    )
    assert patch_ccy.status_code == 409, patch_ccy.text

    inv = (
        await client.post(
            "/api/v1/receivables/invoices",
            json={"order_id": order["id"], "invoice_date": "2026-06-15"},
            headers=headers,
        )
    ).json()
    assert Decimal(inv["functional_total"]) == Decimal("3000.000000")

    # Settle in July (@31.50 -> 3150, realized FX gain = +150) BEFORE running June revaluation
    pay = await client.post(
        "/api/v1/receivables/payments",
        json={
            "customer_id": cust["id"],
            "external_ref": "FXRV-PAY-JUL",
            "amount": "100",
            "received_at": "2026-07-15T00:00:00Z",
            "allocation_date": "2026-07-15",
            "allocations": [{"invoice_id": inv["id"], "amount": "100"}],
        },
        headers=headers,
    )
    assert pay.status_code == 201, pay.text

    # Preview June revaluation as of 2026-06-30 -> July settlement MUST NOT hide open June balance!
    preview = await client.post(
        "/api/v1/fx-revaluations/preview",
        json={"period_id": p_jun},
        headers=headers,
    )
    assert preview.status_code == 200, preview.text
    p_data = preview.json()
    assert Decimal(p_data["total_unrealized_gain"]) == Decimal("100.000000")
    assert Decimal(p_data["total_unrealized_loss"]) == Decimal("0.000000")
    assert len(p_data["lines"]) == 1
    assert Decimal(p_data["lines"][0]["open_txn_amount"]) == Decimal("100.000000")

    # Post June revaluation with auto_reverse=True (posts Jun 30 JE + Jul 1 reversal JE)
    run_resp = await client.post(
        "/api/v1/fx-revaluations",
        json={"period_id": p_jun, "auto_reverse": True},
        headers=headers,
    )
    assert run_resp.status_code == 201, run_resp.text
    run_data = run_resp.json()
    assert run_data["reversal_date"] == "2026-07-01"
    assert run_data["reversal_journal_entry_id"] is not None

    # Duplicate revaluation for same period returns 409
    dup = await client.post(
        "/api/v1/fx-revaluations",
        json={"period_id": p_jun, "auto_reverse": True},
        headers=headers,
    )
    assert dup.status_code == 409

    # Cross-company read returns 404
    cross = await client.get(
        f"/api/v1/fx-revaluations/{run_data['id']}",
        headers=company_headers(auth_b.company_id),
    )
    assert cross.status_code == 404

    # June TB: 1100 AR = 3100, 7135 Unrealized FX Gain = -100
    tb_jun = await _get_tb_map(client, cid, p_jun)
    assert tb_jun["1100"] == Decimal("3100.000000")
    assert tb_jun["7135"] == Decimal("-100.000000")

    # July TB: 7135 reversed (+100), 7130 realized (-150), 1100 AR delta (-3100)
    tb_jul = await _get_tb_map(client, cid, p_jul)
    assert tb_jul["7135"] == Decimal("100.000000")
    assert tb_jul["7130"] == Decimal("-150.000000")

    # Cumulative TB across all periods: 1100 AR = 0, 7135 = 0, 7130 = -150, 1000 Cash = 3150
    tb_all = await _get_tb_map(client, cid)
    assert tb_all["1100"] == Decimal("0.000000")
    assert tb_all["7135"] == Decimal("0.000000")
    assert tb_all["7130"] == Decimal("-150.000000")
    assert tb_all["1000"] == Decimal("3150.000000")

    # Verify audit trail captured fx_revaluation_run and hash verification passes
    aud_resp = await client.get(
        "/api/v1/audit/logs",
        params={"entity_type": "fx_revaluation_run", "entity_id": run_data["id"]},
        headers=headers,
    )
    assert aud_resp.status_code == 200, aud_resp.text
    items = aud_resp.json()["items"]
    assert len(items) == 1
    assert items[0]["hash_verified"] is True
