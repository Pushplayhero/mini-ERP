"""Tests for Slice 3: `tw_tax` Taiwan VAT ledger, GL reclass & 401 filing (ADR-019)."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests._auth_helpers import setup_company_with_admin
from tests.ledger._helpers import create_account, create_current_posting_periods, create_period
from tests.payables._helpers import issue_bill, void_bill
from tests.purchase._helpers import confirm_order as confirm_po
from tests.purchase._helpers import create_draft_order as create_draft_po
from tests.purchase._helpers import create_product, create_supplier, receive_order
from tests.purchase._helpers import order_line as po_order_line
from tests.sales._helpers import confirm_order as confirm_so
from tests.sales._helpers import create_draft_order as create_draft_so
from tests.sales._helpers import order_line as so_order_line
from tests.sales._helpers import ship_order


def _current_roc_ym(ref: dt.date | None = None) -> str:
    d = ref or dt.date.today()
    even_month = d.month if d.month % 2 == 0 else d.month + 1
    return f"{d.year - 1911:03d}{even_month:02d}"


async def _enable_plugin(
    client: AsyncClient,
    name: str,
    headers: dict[str, str],
    *,
    config: dict[str, object] | None = None,
) -> None:
    payload: dict[str, object] = {"is_enabled": True}
    if config is not None:
        payload["config"] = config
    resp = await client.patch(f"/api/v1/plugins/{name}", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_enabled"] is True


async def _setup_coa_and_tax_fields(
    client: AsyncClient, company_id: uuid.UUID, headers: dict[str, str]
) -> None:
    for entity_type in ("customer", "supplier"):
        cf = await client.post(
            "/api/v1/custom-fields",
            json={
                "entity_type": entity_type,
                "field_key": "tax_id",
                "label": "Unified Business No",
                "field_type": "TEXT",
                "is_required": False,
            },
            headers=headers,
        )
        assert cf.status_code == 201, cf.text

    for code, name, acct_type in (
        ("1000", "Cash", "asset"),
        ("1100", "Accounts Receivable", "asset"),
        ("1260", "Input VAT", "asset"),
        ("1300", "Inventory", "asset"),
        ("2000", "Accounts Payable", "liability"),
        ("2110", "Accrued Purchases", "liability"),
        ("2204", "Output VAT", "liability"),
        ("4000", "Revenue", "revenue"),
        ("5000", "COGS", "expense"),
        ("5110", "Purchase Price Variance", "expense"),
    ):
        await create_account(client, company_id, code, name, acct_type)
    await create_current_posting_periods(client, company_id)


async def _get_tb_map(client: AsyncClient, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    resp = await client.get("/api/v1/reports/trial-balance", headers=headers)
    assert resp.status_code == 200, resp.text
    return {row["account_code"]: row for row in resp.json()}


async def _setup_einvoice_seller_and_track(
    client: AsyncClient, headers: dict[str, str], *, roc_ym: str, prefix: str = "TX"
) -> None:
    gw = await client.put(
        "/api/v1/tw/einvoice/gateway-config",
        json={
            "seller_tax_id": "24536806",
            "seller_name": "Formosa Tax Corp.",
            "seller_address": "No. 10, Taipei",
            "gateway_mode": "mock_vac",
        },
        headers=headers,
    )
    assert gw.status_code == 200, gw.text
    tr = await client.post(
        "/api/v1/tw/einvoice/tracks",
        json={"roc_year_month": roc_ym, "track_prefix": prefix, "start_no": 1, "end_no": 50},
        headers=headers,
    )
    assert tr.status_code == 201, tr.text


async def _issue_ar_invoice(
    client: AsyncClient,
    company_id: uuid.UUID,
    headers: dict[str, str],
    customer_id: uuid.UUID | str,
    product_id: uuid.UUID,
    *,
    unit_price: str,
) -> dict[str, Any]:
    order = await create_draft_so(
        client,
        company_id,
        uuid.UUID(str(customer_id)),
        [so_order_line(product_id, "1", unit_price=unit_price)],
    )
    assert (await confirm_so(client, company_id, order["id"])).status_code == 200
    assert (await ship_order(client, company_id, order["id"])).status_code == 200
    inv = await client.post(
        "/api/v1/receivables/invoices",
        json={"order_id": order["id"]},
        headers=headers,
    )
    assert inv.status_code == 201, inv.text
    return dict(inv.json())


@pytest.mark.asyncio
async def test_tw_tax_tenant_gating_and_outbox_replay_compatibility(
    client: AsyncClient, db_engine: AsyncEngine
) -> None:
    from app.cli.replay_outbox import replay_outbox

    co = await setup_company_with_admin(client, code="TAX1")

    r_disabled = await client.get("/api/v1/tw/tax/vouchers", headers=co.headers)
    assert r_disabled.status_code == 403
    assert "disabled" in r_disabled.json()["detail"]

    await _enable_plugin(
        client,
        "tw_tax",
        co.headers,
        config={"seller_tax_id": "24536806", "tax_registration_no": "123456789"},
    )
    await _setup_coa_and_tax_fields(client, co.company_id, co.headers)

    # Simulate an un-dispatched outbox event without HTTP request / ActorContext
    cust_resp = await client.post(
        "/api/v1/customers",
        json={"code": "OUT-C1", "name": "Replay Buyer", "currency_code": "TWD"},
        headers=co.headers,
    )
    assert cust_resp.status_code == 201
    prod = await create_product(client, co.company_id, "RPL-SKU", list_price="1050")
    await client.post(
        "/api/v1/inventory/adjustments",
        json={"product_id": str(prod), "qty_delta": "5", "reason": "seed"},
        headers=co.headers,
    )
    ar_inv = await _issue_ar_invoice(
        client, co.company_id, co.headers, cust_resp.json()["id"], prod, unit_price="1050"
    )
    orig_vouchers = (await client.get("/api/v1/tw/tax/vouchers", headers=co.headers)).json()
    orig_je_id = orig_vouchers[0]["vat_journal_entry_id"]
    assert orig_je_id is not None

    # Delete VAT voucher & mark outbox event un-dispatched to verify replay_outbox runs w/o actor
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM tw_tax_vouchers"))
        await conn.execute(
            text(
                "UPDATE outbox SET dispatched_at = NULL "
                "WHERE event_type = 'receivables.invoice_issued' "
                "AND (payload->>'source_id') = :src_id"
            ),
            {"src_id": ar_inv["id"]},
        )

    summary = await replay_outbox()
    assert summary.failed == 0
    assert summary.succeeded >= 1

    vouchers = (await client.get("/api/v1/tw/tax/vouchers", headers=co.headers)).json()
    assert len(vouchers) == 1
    assert vouchers[0]["source_type"] == "receivables.invoice"
    assert vouchers[0]["vat_journal_entry_id"] == orig_je_id
    assert Decimal(vouchers[0]["tax_amount"]) == Decimal("50.000000")


@pytest.mark.asyncio
async def test_tw_tax_ar_einvoice_allowance_void_and_gl_lifecycle(
    client: AsyncClient,
) -> None:
    co = await setup_company_with_admin(client, code="TAX2")
    co_other = await setup_company_with_admin(client, code="TAX2B")
    await _enable_plugin(
        client,
        "tw_tax",
        co.headers,
        config={"seller_tax_id": "24536806", "tax_registration_no": "987654321"},
    )
    await _enable_plugin(client, "tw_einvoice", co.headers)
    await _enable_plugin(client, "tw_tax", co_other.headers)
    await _setup_coa_and_tax_fields(client, co.company_id, co.headers)
    await _setup_einvoice_seller_and_track(client, co.headers, roc_ym=_current_roc_ym())

    prod = await create_product(client, co.company_id, "TX-ITEM", list_price="1050")
    await client.post(
        "/api/v1/inventory/adjustments",
        json={"product_id": str(prod), "qty_delta": "10", "reason": "init"},
        headers=co.headers,
    )
    cust_id = (
        await client.post(
            "/api/v1/customers",
            json={
                "code": "B2B-TAX",
                "name": "Buyer Corp",
                "currency_code": "TWD",
                "custom_data": {"tax_id": "04595257"},
            },
            headers=co.headers,
        )
    ).json()["id"]

    ar1 = await _issue_ar_invoice(
        client, co.company_id, co.headers, cust_id, prod, unit_price="1050"
    )
    v_list = (await client.get("/api/v1/tw/tax/vouchers", headers=co.headers)).json()
    assert len(v_list) == 1
    assert v_list[0]["direction"] == "output"
    assert Decimal(v_list[0]["sales_amount"]) == Decimal("1000.000000")
    assert Decimal(v_list[0]["tax_amount"]) == Decimal("50.000000")

    tb1 = await _get_tb_map(client, co.headers)
    assert Decimal(tb1["2204"]["total_credit"]) == Decimal("50.000000")
    assert Decimal(tb1["2204"]["total_debit"]) == Decimal("0.000000")

    # Cross-tenant cannot view vouchers
    assert (await client.get("/api/v1/tw/tax/vouchers", headers=co_other.headers)).json() == []

    # Link tw_einvoice -> enriches existing AR voucher without duplicating VAT or voucher row
    einv1 = (
        await client.post(
            "/api/v1/tw/einvoice/documents",
            json={"receivables_invoice_id": ar1["id"]},
            headers=co.headers,
        )
    ).json()
    v_after_einv = (await client.get("/api/v1/tw/tax/vouchers", headers=co.headers)).json()
    assert len(v_after_einv) == 1
    assert v_after_einv[0]["gui_number"] == einv1["gui_number"]
    tb_link = await _get_tb_map(client, co.headers)
    assert Decimal(tb_link["2204"]["total_credit"]) == Decimal("50.000000")

    # Allowance -> format 33 voucher + reverses 10 on 2204
    alw = (
        await client.post(
            f"/api/v1/tw/einvoice/documents/{einv1['id']}/allowances",
            json={
                "reason": "Allowance rebate",
                "lines": [
                    {"description": "Rebate", "qty": "1", "unit_price": "200", "amount": "200"}
                ],
            },
            headers=co.headers,
        )
    ).json()
    assert Decimal(alw["tax_amount"]) == Decimal("10.000000")
    tb_alw = await _get_tb_map(client, co.headers)
    assert Decimal(tb_alw["2204"]["total_debit"]) == Decimal("10.000000")

    # Void allowance, void e-invoice, then void AR invoice -> 2204 drains cleanly to net 0
    assert (
        await client.post(
            f"/api/v1/tw/einvoice/allowances/{alw['id']}/void",
            json={"reason": "Void alw"},
            headers=co.headers,
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/tw/einvoice/documents/{einv1['id']}/void",
            json={"reason": "Void einv"},
            headers=co.headers,
        )
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/receivables/invoices/{ar1['id']}/void", headers=co.headers)
    ).status_code == 200

    tb_void_all = await _get_tb_map(client, co.headers)
    assert Decimal(tb_void_all["2204"]["total_credit"]) == Decimal(
        tb_void_all["2204"]["total_debit"]
    )

    # Zero-rated e-invoice linked to taxable AR adjusts 2204 down by the 50 VAT delta
    ar2 = await _issue_ar_invoice(
        client, co.company_id, co.headers, cust_id, prod, unit_price="1050"
    )
    einv2_resp = await client.post(
        "/api/v1/tw/einvoice/documents",
        json={"receivables_invoice_id": ar2["id"], "tax_type": "zero_rated"},
        headers=co.headers,
    )
    assert einv2_resp.status_code == 201, einv2_resp.text
    tb_zero = await _get_tb_map(client, co.headers)
    assert Decimal(tb_zero["2204"]["total_credit"]) == Decimal(tb_zero["2204"]["total_debit"])


@pytest.mark.asyncio
async def test_tw_tax_ap_bill_deduction_reclass_401_carry_forward_and_media_txt(
    client: AsyncClient,
) -> None:
    co = await setup_company_with_admin(client, code="TAX3")
    await _enable_plugin(
        client,
        "tw_tax",
        co.headers,
        config={"seller_tax_id": "24536806", "tax_registration_no": "123456789"},
    )
    await _setup_coa_and_tax_fields(client, co.company_id, co.headers)
    await create_period(client, co.company_id, 2025, 1)
    await create_period(client, co.company_id, 2025, 3)

    sup_id = await create_supplier(client, co.company_id, "SUPTAX")
    assert (
        await client.patch(
            f"/api/v1/suppliers/{sup_id}",
            json={"custom_data": {"tax_id": "04595257"}},
            headers=co.headers,
        )
    ).status_code == 200
    prod_id = await create_product(client, co.company_id, "AP-SKU", standard_cost="2100")

    async def _receive_and_bill(gui: str) -> dict[str, Any]:
        po = await create_draft_po(
            client, co.company_id, sup_id, [po_order_line(prod_id, "1", unit_cost="2100")]
        )
        assert (await confirm_po(client, co.company_id, po["id"])).status_code == 200
        assert (await receive_order(client, co.company_id, po["id"])).status_code == 200
        res = await issue_bill(client, co.company_id, po["id"], supplier_invoice_no=gui)
        assert res.status_code == 201, res.text
        return dict(res.json())

    bill1 = await _receive_and_bill("XY12345678")
    v_in = (
        await client.get(
            "/api/v1/tw/tax/vouchers", params={"direction": "input"}, headers=co.headers
        )
    ).json()
    assert len(v_in) == 1
    assert v_in[0]["format_code"] == "25"
    assert v_in[0]["gui_number"] == "XY12345678"
    assert v_in[0]["deduction_code"] == "1"
    assert Decimal(v_in[0]["sales_amount"]) == Decimal("2000.000000")
    assert Decimal(v_in[0]["tax_amount"]) == Decimal("100.000000")

    tb1 = await _get_tb_map(client, co.headers)
    assert Decimal(tb1["1260"]["total_debit"]) == Decimal("100.000000")

    # Reclassify to non-deductible ('3') -> posts reversal JE draining 1260 back to 0
    patch_resp = await client.patch(
        f"/api/v1/tw/tax/vouchers/{v_in[0]['id']}",
        json={"deduction_code": "3"},
        headers=co.headers,
    )
    assert patch_resp.status_code == 200, patch_resp.text
    assert patch_resp.json()["deduction_code"] == "3"
    tb_reclass = await _get_tb_map(client, co.headers)
    assert Decimal(tb_reclass["1260"]["total_debit"]) == Decimal(tb_reclass["1260"]["total_credit"])

    # Bill void keeps voucher clean & default deduction='3' skips 1260
    assert (await void_bill(client, co.company_id, bill1["id"])).status_code == 200
    await _enable_plugin(
        client,
        "tw_tax",
        co.headers,
        config={
            "seller_tax_id": "24536806",
            "tax_registration_no": "123456789",
            "default_input_deduction_code": "3",
        },
    )
    await _receive_and_bill("XY12345679")
    tb_nonded = await _get_tb_map(client, co.headers)
    assert Decimal(tb_nonded["1260"]["total_debit"]) == Decimal("100.000000")
    assert Decimal(tb_nonded["1260"]["total_credit"]) == Decimal("100.000000")

    # Exercise 2 consecutive closed periods: 11402 (excess input -> carry-forward 50) & 11404
    await _exercise_401_carry_forward_and_media_txt(client, co.headers)


async def _exercise_401_carry_forward_and_media_txt(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    for payload in (
        {
            "direction": "output",
            "voucher_date": "2025-01-15",
            "format_code": "35",
            "tax_type": "taxable",
            "gui_number": "ZZ00000010",
            "counterparty_tax_id": "04595257",
            "counterparty_name": "Customer A",
            "sales_amount": "1000",
            "post_vat_journal": True,
        },
        {
            "direction": "input",
            "voucher_date": "2025-01-20",
            "format_code": "28",
            "tax_type": "taxable",
            "deduction_code": "1",
            "other_cert_no": "IMP20250101",
            "counterparty_name": "Taipei Customs",
            "sales_amount": "2000",
            "post_vat_journal": True,
        },
        {
            "direction": "input",
            "voucher_date": "2025-01-22",
            "format_code": "21",
            "tax_type": "taxable",
            "deduction_code": "4",
            "gui_number": "AA99999999",
            "counterparty_tax_id": "04595257",
            "counterparty_name": "Dining Entertainment",
            "sales_amount": "500",
            "post_vat_journal": False,
        },
    ):
        r = await client.post("/api/v1/tw/tax/vouchers", json=payload, headers=headers)
        assert r.status_code == 201, r.text

    p1 = (await client.get("/api/v1/tw/tax/declarations/11402", headers=headers)).json()
    assert Decimal(p1["output_tax"]) == Decimal("50.000000")
    assert Decimal(p1["input_deductible_tax"]) == Decimal("100.000000")
    assert Decimal(p1["input_nondeductible_tax"]) == Decimal("25.000000")
    assert Decimal(p1["net_tax_payable"]) == Decimal("0.000000")
    assert Decimal(p1["carry_forward_offset_tax"]) == Decimal("50.000000")
    assert p1["media_record_count"] == 3

    fin = await client.post("/api/v1/tw/tax/declarations/11402/finalize", json={}, headers=headers)
    assert fin.status_code == 201, fin.text
    assert fin.json()["status"] == "finalized"

    # Period lock blocks further vouchers in finalized 11402
    locked = await client.post(
        "/api/v1/tw/tax/vouchers",
        json={
            "direction": "output",
            "voucher_date": "2025-02-01",
            "format_code": "35",
            "counterparty_name": "Late",
            "sales_amount": "100",
        },
        headers=headers,
    )
    assert locked.status_code == 409

    # 81-byte CRLF ASCII media TXT export check
    txt_resp = await client.get("/api/v1/tw/tax/declarations/11402/media-txt", headers=headers)
    assert txt_resp.status_code == 200
    assert b"\r\n" in txt_resp.content
    lines = txt_resp.content.decode("ascii").splitlines()
    assert len(lines) == 3
    for line in lines:
        assert len(line.encode("ascii")) == 81
    assert lines[0][:2] == "21" or lines[0][:2] == "28" or lines[0][:2] == "35"
    assert all(ln[2:11] == "123456789" and ln[18:23] == "11401" for ln in lines)

    # Next period 11404 consumes prior period carry-forward 50 against 150 output tax -> payable 100
    r_p2 = await client.post(
        "/api/v1/tw/tax/vouchers",
        json={
            "direction": "output",
            "voucher_date": "2025-03-10",
            "format_code": "35",
            "gui_number": "BB00000001",
            "counterparty_name": "Customer B",
            "sales_amount": "3000",
        },
        headers=headers,
    )
    assert r_p2.status_code == 201
    p2 = (await client.get("/api/v1/tw/tax/declarations/11404", headers=headers)).json()
    assert Decimal(p2["previous_offset_tax"]) == Decimal("50.000000")
    assert Decimal(p2["output_tax"]) == Decimal("150.000000")
    assert Decimal(p2["net_tax_payable"]) == Decimal("100.000000")
    assert Decimal(p2["carry_forward_offset_tax"]) == Decimal("0.000000")

    # 11404 is NOT finalized yet -> 11406 must NOT skip 11404 to steal 11402's 50 credit!
    p3 = (await client.get("/api/v1/tw/tax/declarations/11406", headers=headers)).json()
    assert Decimal(p3["previous_offset_tax"]) == Decimal("0.000000")
    fin_11406 = await client.post(
        "/api/v1/tw/tax/declarations/11406/finalize", json={}, headers=headers
    )
    assert fin_11406.status_code == 201
    # Out-of-order finalization of earlier 11404 is rejected once 11406 is finalized
    fin_11404_late = await client.post(
        "/api/v1/tw/tax/declarations/11404/finalize", json={}, headers=headers
    )
    assert fin_11404_late.status_code == 409


async def _exercise_manual_allowances_and_void_gl(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    # Manual input allowance (format 23) CREDITS 1260; voiding it restores 1260 to net 0
    in_alw = (
        await client.post(
            "/api/v1/tw/tax/vouchers",
            json={
                "direction": "input",
                "voucher_date": "2025-01-18",
                "format_code": "23",
                "deduction_code": "1",
                "other_cert_no": "INALW001",
                "counterparty_name": "Supplier Rebate",
                "sales_amount": "400",
                "post_vat_journal": True,
            },
            headers=headers,
        )
    ).json()
    tb_in = await _get_tb_map(client, headers)
    assert Decimal(tb_in["1260"]["total_credit"]) - Decimal(
        tb_in["1260"]["total_debit"]
    ) == Decimal("20.000000")
    v_void_in = await client.post(
        f"/api/v1/tw/tax/vouchers/{in_alw['id']}/void",
        json={"reason": "Cancel input allowance"},
        headers=headers,
    )
    assert v_void_in.status_code == 200
    tb_in_void = await _get_tb_map(client, headers)
    assert Decimal(tb_in_void["1260"]["total_credit"]) == Decimal(tb_in_void["1260"]["total_debit"])

    # Manual output allowance (format 33) DEBITS 2204; voiding it restores 2204
    out_alw = (
        await client.post(
            "/api/v1/tw/tax/vouchers",
            json={
                "direction": "output",
                "voucher_date": "2025-01-19",
                "format_code": "33",
                "other_cert_no": "OUTALW01",
                "counterparty_name": "Customer Rebate",
                "sales_amount": "600",
                "post_vat_journal": True,
            },
            headers=headers,
        )
    ).json()
    tb_out = await _get_tb_map(client, headers)
    assert Decimal(tb_out["2204"]["total_debit"]) - Decimal(
        tb_out["2204"]["total_credit"]
    ) == Decimal("30.000000")
    assert (
        await client.post(f"/api/v1/tw/tax/vouchers/{out_alw['id']}/void", headers=headers)
    ).status_code == 200
    tb_out_void = await _get_tb_map(client, headers)
    assert Decimal(tb_out_void["2204"]["total_debit"]) == Decimal(
        tb_out_void["2204"]["total_credit"]
    )


@pytest.mark.asyncio
async def test_tw_tax_adversarial_reclass_toggle_replacement_gui_and_bltxt_rules(
    client: AsyncClient,
) -> None:
    co = await setup_company_with_admin(client, code="TAX4")
    # Control-account code in config is rejected (422)
    r_ctrl = await client.patch(
        "/api/v1/plugins/tw_tax",
        json={"is_enabled": True, "config": {"input_vat_account_code": "1100"}},
        headers=co.headers,
    )
    assert r_ctrl.status_code == 422

    await _enable_plugin(
        client,
        "tw_tax",
        co.headers,
        config={"seller_tax_id": "24536806", "tax_registration_no": "123456789"},
    )
    await _enable_plugin(client, "tw_einvoice", co.headers)
    await _setup_coa_and_tax_fields(client, co.company_id, co.headers)
    await create_period(client, co.company_id, 2025, 1)

    await _exercise_manual_allowances_and_void_gl(client, co.headers)

    # Non-ASCII other_cert_no is rejected (422)
    r_non_ascii = await client.post(
        "/api/v1/tw/tax/vouchers",
        json={
            "direction": "output",
            "voucher_date": "2025-01-15",
            "format_code": "35",
            "other_cert_no": "中文憑證",
            "counterparty_name": "Buyer",
            "sales_amount": "100",
        },
        headers=co.headers,
    )
    assert r_non_ascii.status_code == 422

    # Repeated deduction_code toggles (1 -> 3 -> 1 -> 3 -> 1) preserve exact 1260 net 100
    v_in = (
        await client.post(
            "/api/v1/tw/tax/vouchers",
            json={
                "direction": "input",
                "voucher_date": "2025-01-20",
                "format_code": "21",
                "deduction_code": "1",
                "gui_number": "MN00000001",
                "counterparty_tax_id": "04595257",
                "counterparty_name": "Vendor Toggle",
                "sales_amount": "2000",
                "post_vat_journal": True,
            },
            headers=co.headers,
        )
    ).json()
    for code in ("3", "1", "3", "1"):
        r_tog = await client.patch(
            f"/api/v1/tw/tax/vouchers/{v_in['id']}",
            json={"deduction_code": code},
            headers=co.headers,
        )
        assert r_tog.status_code == 200
    assert r_tog.json()["reclass_seq"] == 4
    tb_tog = await _get_tb_map(client, co.headers)
    assert Decimal(tb_tog["1260"]["total_debit"]) - Decimal(
        tb_tog["1260"]["total_credit"]
    ) == Decimal("100.000000")

    # Void manual input voucher -> omitted from BLTXT (unlike voided output GUI)
    assert (
        await client.post(f"/api/v1/tw/tax/vouchers/{v_in['id']}/void", headers=co.headers)
    ).status_code == 200

    # AR invoice -> E-invoice #1 -> void E-invoice #1 -> replacement E-invoice #2
    cur_ym = _current_roc_ym()
    await _setup_einvoice_seller_and_track(client, co.headers, roc_ym=cur_ym, prefix="RP")
    prod = await create_product(client, co.company_id, "RP-SKU", list_price="1050")
    await client.post(
        "/api/v1/inventory/adjustments",
        json={"product_id": str(prod), "qty_delta": "5", "reason": "seed"},
        headers=co.headers,
    )
    cust_id = (
        await client.post(
            "/api/v1/customers",
            json={
                "code": "RP-CUST",
                "name": "Replace Buyer",
                "currency_code": "TWD",
                "custom_data": {"tax_id": "04595257"},
            },
            headers=co.headers,
        )
    ).json()["id"]
    ar_inv = await _issue_ar_invoice(
        client, co.company_id, co.headers, cust_id, prod, unit_price="1050"
    )
    e1 = (
        await client.post(
            "/api/v1/tw/einvoice/documents",
            json={"receivables_invoice_id": ar_inv["id"]},
            headers=co.headers,
        )
    ).json()
    assert (
        await client.post(
            f"/api/v1/tw/einvoice/documents/{e1['id']}/void",
            json={"reason": "Typo on GUI"},
            headers=co.headers,
        )
    ).status_code == 200
    # After voiding GUI #1 (before replacement), 2204 is net 0
    tb_mid = await _get_tb_map(client, co.headers)
    assert Decimal(tb_mid["2204"]["total_credit"]) == Decimal(tb_mid["2204"]["total_debit"])

    # Issue replacement GUI #2 on the same AR invoice -> 2204 becomes net Cr 50 again!
    e2 = (
        await client.post(
            "/api/v1/tw/einvoice/documents",
            json={"receivables_invoice_id": ar_inv["id"]},
            headers=co.headers,
        )
    ).json()
    assert e2["gui_number"] == "RP00000002"
    tb_rep = await _get_tb_map(client, co.headers)
    assert Decimal(tb_rep["2204"]["total_credit"]) - Decimal(
        tb_rep["2204"]["total_debit"]
    ) == Decimal("50.000000")

    # BLTXT for cur_ym contains 'F' with 8-space buyer BAN for RP00000001 + '1' for RP00000002
    bltxt = (
        await client.get(f"/api/v1/tw/tax/declarations/{cur_ym}/media-txt", headers=co.headers)
    ).text.splitlines()
    void_line = next(ln for ln in bltxt if "RP00000001" in ln)
    live_line = next(ln for ln in bltxt if "RP00000002" in ln)
    assert void_line[61] == "F"
    assert void_line[23:31] == " " * 8
    assert live_line[61] == "1"
    assert live_line[23:31] == "04595257"

    # Voided input voucher MN00000001 in 11402 is NOT emitted in 11402 BLTXT
    bltxt_11402 = (
        await client.get("/api/v1/tw/tax/declarations/11402/media-txt", headers=co.headers)
    ).text
    assert "MN00000001" not in bltxt_11402
