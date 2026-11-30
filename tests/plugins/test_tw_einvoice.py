"""Tests for Slice 2: `tw_einvoice` Taiwan e-invoice plugin (ADR-019)."""

from __future__ import annotations

import asyncio
import datetime as dt
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests._auth_helpers import setup_company_with_admin
from tests.ledger._helpers import create_account, create_current_posting_periods
from tests.sales._helpers import (
    confirm_order,
    create_draft_order,
    create_product,
    order_line,
    ship_order,
)


async def _enable_tw_einvoice(
    client: AsyncClient, headers: dict[str, str], *, config: dict[str, object] | None = None
) -> None:
    payload: dict[str, object] = {"is_enabled": True}
    if config is not None:
        payload["config"] = config
    resp = await client.patch("/api/v1/plugins/tw_einvoice", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_enabled"] is True


async def _setup_seller_gateway(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    gateway_mode: str = "mock_vac",
    api_secret: str | None = "vac-secret-key-2026",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "seller_tax_id": "24536806",
        "seller_name": "Formosa Tech Corp.",
        "seller_address": "No. 1, Sec. 5, Xinyi Rd., Taipei",
        "gateway_mode": gateway_mode,
        "turnkey_routing_id": "TK-24536806",
        "api_endpoint": "https://vac.example.tw/mig40",
    }
    if api_secret is not None:
        payload["api_secret"] = api_secret
    resp = await client.put("/api/v1/tw/einvoice/gateway-config", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


async def _setup_shipped_ar_invoice(
    client: AsyncClient, company_id: object, headers: dict[str, str]
) -> dict[str, object]:
    import uuid

    cid = uuid.UUID(str(company_id))
    cf_resp = await client.post(
        "/api/v1/custom-fields",
        json={
            "entity_type": "customer",
            "field_key": "tax_id",
            "label": "Unified Business No",
            "field_type": "TEXT",
            "is_required": False,
        },
        headers=headers,
    )
    assert cf_resp.status_code == 201, cf_resp.text

    for code, name, t in (
        ("1000", "Cash", "asset"),
        ("1100", "Accounts Receivable", "asset"),
        ("1300", "Inventory", "asset"),
        ("4000", "Revenue", "revenue"),
        ("5000", "COGS", "expense"),
    ):
        await create_account(client, cid, code, name, t)
    await create_current_posting_periods(client, cid)

    prod = await create_product(client, cid, "TW-WIDGET", list_price="1050")
    await client.post(
        "/api/v1/inventory/adjustments",
        json={"product_id": str(prod), "qty_delta": "10", "reason": "initial"},
        headers=headers,
    )
    cust_resp = await client.post(
        "/api/v1/customers",
        json={
            "code": "B2B-01",
            "name": "Taipei Buyer Co.",
            "currency_code": "TWD",
            "custom_data": {"tax_id": "04595257"},
        },
        headers=headers,
    )
    assert cust_resp.status_code == 201, cust_resp.text
    cust_id = cust_resp.json()["id"]

    order = await create_draft_order(
        client,
        cid,
        cust_id,
        [order_line(prod, "1", unit_price="1050")],
    )
    assert (await confirm_order(client, cid, order["id"])).status_code == 200
    assert (await ship_order(client, cid, order["id"])).status_code == 200

    ar_inv_resp = await client.post(
        "/api/v1/receivables/invoices",
        json={"order_id": order["id"]},
        headers=headers,
    )
    assert ar_inv_resp.status_code == 201, ar_inv_resp.text
    return dict(ar_inv_resp.json())


@pytest.mark.asyncio
async def test_tw_einvoice_tenant_gating_and_encrypted_gateway_secret(
    client: AsyncClient, db_engine: AsyncEngine
) -> None:
    co = await setup_company_with_admin(client, code="EINV1")

    r_disabled = await client.get("/api/v1/tw/einvoice/tracks", headers=co.headers)
    assert r_disabled.status_code == 403
    assert "disabled" in r_disabled.json()["detail"]

    await _enable_tw_einvoice(client, co.headers)
    gw = await _setup_seller_gateway(client, co.headers, api_secret="super-secret-vac-token")
    assert gw["has_api_secret"] is True
    assert "api_secret" not in gw
    assert "encrypted_api_secret" not in gw

    async with db_engine.connect() as conn:
        raw_secret = (
            await conn.execute(text("SELECT encrypted_api_secret FROM tw_einvoice_gateway_configs"))
        ).scalar_one()
        assert isinstance(raw_secret, str)
        assert raw_secret.startswith("enc:v1:")
        assert "super-secret-vac-token" not in raw_secret

    await client.patch(
        "/api/v1/plugins/tw_einvoice",
        json={"config": {"strict_legacy_ban_mod10": True}},
        headers=co.headers,
    )
    r_bad_ban = await client.put(
        "/api/v1/tw/einvoice/gateway-config",
        json={
            "seller_tax_id": "00000005",
            "seller_name": "Mod5 Only Co",
            "gateway_mode": "turnkey_outbox",
        },
        headers=co.headers,
    )
    assert r_bad_ban.status_code == 422


@pytest.mark.asyncio
async def test_tw_einvoice_ar_link_mig40_xml_void_hook_and_allowances(
    client: AsyncClient,
) -> None:
    co = await setup_company_with_admin(client, code="EINV2")
    co_other = await setup_company_with_admin(client, code="EINV2B")
    await _enable_tw_einvoice(client, co.headers)
    await _enable_tw_einvoice(client, co_other.headers)
    await _setup_seller_gateway(client, co.headers, gateway_mode="mock_vac")

    ar_inv = await _setup_shipped_ar_invoice(client, co.company_id, co.headers)

    today = dt.date.today()
    even_month = today.month if today.month % 2 == 0 else today.month + 1
    roc_ym = f"{today.year - 1911:03d}{even_month:02d}"
    track_resp = await client.post(
        "/api/v1/tw/einvoice/tracks",
        json={"roc_year_month": roc_ym, "track_prefix": "AB", "start_no": 1, "end_no": 50},
        headers=co.headers,
    )
    assert track_resp.status_code == 201, track_resp.text
    assert track_resp.json()["remaining_count"] == 50

    overlap_resp = await client.post(
        "/api/v1/tw/einvoice/tracks",
        json={"roc_year_month": roc_ym, "track_prefix": "AB", "start_no": 25, "end_no": 75},
        headers=co.headers,
    )
    assert overlap_resp.status_code == 409

    einv_resp = await client.post(
        "/api/v1/tw/einvoice/documents",
        json={"receivables_invoice_id": ar_inv["id"]},
        headers=co.headers,
    )
    assert einv_resp.status_code == 201, einv_resp.text
    doc = einv_resp.json()
    assert doc["gui_number"] == "AB00000001"
    assert doc["buyer_tax_id"] == "04595257"
    assert Decimal(doc["sales_amount"]) == Decimal("1000.000000")
    assert Decimal(doc["tax_amount"]) == Decimal("50.000000")
    assert Decimal(doc["total_amount"]) == Decimal("1050.000000")
    assert doc["print_mark"] == "Y"

    assert (
        await client.post(
            "/api/v1/tw/einvoice/documents",
            json={"receivables_invoice_id": ar_inv["id"]},
            headers=co.headers,
        )
    ).status_code == 409

    assert (
        await client.get(f"/api/v1/tw/einvoice/documents/{doc['id']}", headers=co_other.headers)
    ).status_code == 404

    await _assert_xml_and_transmissions(client, doc["id"], co.headers)

    # Hook blocks AR void while active GUI document exists
    ar_void_blocked = await client.post(
        f"/api/v1/receivables/invoices/{ar_inv['id']}/void", headers=co.headers
    )
    assert ar_void_blocked.status_code == 409
    assert "AB00000001" in ar_void_blocked.json()["detail"]

    await _exercise_allowance_and_void_flow(client, doc["id"], str(ar_inv["id"]), co.headers)


async def _assert_xml_and_transmissions(
    client: AsyncClient, doc_id: str, headers: dict[str, str]
) -> None:
    xml_resp = await client.get(f"/api/v1/tw/einvoice/documents/{doc_id}/xml", headers=headers)
    assert xml_resp.status_code == 200
    root = ET.fromstring(xml_resp.text)
    assert root.tag == "{urn:GEINV:eInvoiceMessage:F0401:4.0}Invoice"
    assert root.findtext(".//{urn:GEINV:eInvoiceMessage:F0401:4.0}InvoiceNumber") == "AB00000001"
    assert root.findtext(".//{urn:GEINV:eInvoiceMessage:F0401:4.0}SalesAmount") == "1000"
    assert root.findtext(".//{urn:GEINV:eInvoiceMessage:F0401:4.0}TaxAmount") == "50"

    tx_list = (
        await client.get(f"/api/v1/tw/einvoice/documents/{doc_id}/transmissions", headers=headers)
    ).json()
    assert len(tx_list) == 1
    assert tx_list[0]["message_type"] == "F0401"
    assert tx_list[0]["status"] == "transmitted"
    assert tx_list[0]["gateway_ref"].startswith("MOCKVAC:F0401:")


async def _exercise_allowance_and_void_flow(
    client: AsyncClient, doc_id: str, ar_inv_id: str, headers: dict[str, str]
) -> None:
    alw_resp = await client.post(
        f"/api/v1/tw/einvoice/documents/{doc_id}/allowances",
        json={
            "reason": "Price rebate",
            "lines": [
                {"description": "Widget rebate", "qty": "1", "unit_price": "200", "amount": "200"}
            ],
        },
        headers=headers,
    )
    assert alw_resp.status_code == 201, alw_resp.text
    alw = alw_resp.json()
    assert Decimal(alw["sales_amount"]) == Decimal("200.000000")
    assert Decimal(alw["tax_amount"]) == Decimal("10.000000")

    over_alw = await client.post(
        f"/api/v1/tw/einvoice/documents/{doc_id}/allowances",
        json={
            "reason": "Too much",
            "lines": [{"description": "Excess", "qty": "1", "unit_price": "900", "amount": "900"}],
        },
        headers=headers,
    )
    assert over_alw.status_code == 409

    # Voiding e-invoice requires voiding active allowance first, then unlocks AR void
    assert (
        await client.post(
            f"/api/v1/tw/einvoice/documents/{doc_id}/void",
            json={"reason": "Void try"},
            headers=headers,
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/api/v1/tw/einvoice/allowances/{alw['id']}/void",
            json={"reason": "Void allowance first"},
            headers=headers,
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/tw/einvoice/documents/{doc_id}/void",
            json={"reason": "Customer canceled order"},
            headers=headers,
        )
    ).status_code == 200
    xml_void_resp = await client.get(f"/api/v1/tw/einvoice/documents/{doc_id}/xml", headers=headers)
    assert "F0501" in xml_void_resp.text
    assert (
        await client.post(f"/api/v1/receivables/invoices/{ar_inv_id}/void", headers=headers)
    ).status_code == 200


@pytest.mark.asyncio
async def test_tw_einvoice_concurrent_gapless_tracks_chronological_and_b2c_rules(
    client: AsyncClient,
) -> None:
    co = await setup_company_with_admin(client, code="EINV3")
    await _enable_tw_einvoice(client, co.headers)
    await _setup_seller_gateway(client, co.headers, gateway_mode="turnkey_outbox", api_secret=None)

    track_resp = await client.post(
        "/api/v1/tw/einvoice/tracks",
        json={"roc_year_month": "11502", "track_prefix": "CD", "start_no": 1, "end_no": 4},
        headers=co.headers,
    )
    assert track_resp.status_code == 201
    track_id = track_resp.json()["id"]

    async def _issue_one(idx: int) -> dict[str, object]:
        resp = await client.post(
            "/api/v1/tw/einvoice/documents",
            json={
                "track_id": track_id,
                "issued_date": "2026-01-20",
                "carrier_type": "mobile_barcode",
                "carrier_id": "/AB12+.-",
                "lines": [{"description": f"B2C Item {idx}", "qty": "1", "unit_price": "105"}],
            },
            headers=co.headers,
        )
        assert resp.status_code == 201, resp.text
        return dict(resp.json())

    results = await asyncio.gather(*[_issue_one(i) for i in range(4)])
    gui_numbers = sorted(str(r["gui_number"]) for r in results)
    assert gui_numbers == ["CD00000001", "CD00000002", "CD00000003", "CD00000004"]
    assert all(r["print_mark"] == "N" for r in results)

    exhausted = await client.post(
        "/api/v1/tw/einvoice/documents",
        json={
            "track_id": track_id,
            "issued_date": "2026-01-20",
            "lines": [{"description": "Over", "qty": "1", "unit_price": "105"}],
        },
        headers=co.headers,
    )
    assert exhausted.status_code == 409

    track2 = (
        await client.post(
            "/api/v1/tw/einvoice/tracks",
            json={"roc_year_month": "11502", "track_prefix": "EF", "start_no": 1, "end_no": 10},
            headers=co.headers,
        )
    ).json()
    ok_d = await client.post(
        "/api/v1/tw/einvoice/documents",
        json={
            "track_id": track2["id"],
            "issued_date": "2026-01-15",
            "carrier_type": "love_code",
            "love_code": "16888",
            "lines": [{"description": "Donate", "qty": "1", "unit_price": "210"}],
        },
        headers=co.headers,
    )
    assert ok_d.status_code == 201
    assert ok_d.json()["print_mark"] == "N"

    backdated = await client.post(
        "/api/v1/tw/einvoice/documents",
        json={
            "track_id": track2["id"],
            "issued_date": "2026-01-14",
            "lines": [{"description": "Backdate", "qty": "1", "unit_price": "105"}],
        },
        headers=co.headers,
    )
    assert backdated.status_code == 422

    b2b_donate = await client.post(
        "/api/v1/tw/einvoice/documents",
        json={
            "track_id": track2["id"],
            "issued_date": "2026-01-15",
            "buyer_tax_id": "24536806",
            "buyer_name": "Invalid",
            "carrier_type": "love_code",
            "love_code": "16888",
            "lines": [{"description": "Illegal", "qty": "1", "unit_price": "105"}],
        },
        headers=co.headers,
    )
    assert b2b_donate.status_code == 422


async def _assert_einvoice_input_and_ssrf_guards(
    client: AsyncClient, track_id: str, headers: dict[str, str]
) -> None:
    for bad_ep in (
        "http://169.254.169.254/latest/meta-data",
        "https://user:pass@vac.example.tw/mig40",
        "https://localhost/mig40",
    ):
        r_ssrf = await client.put(
            "/api/v1/tw/einvoice/gateway-config",
            json={
                "seller_tax_id": "24536806",
                "seller_name": "Formosa Tech",
                "gateway_mode": "mock_vac",
                "api_endpoint": bad_ep,
            },
            headers=headers,
        )
        assert r_ssrf.status_code == 422

    for bad_line in (
        {"description": "NaN Price", "qty": "1", "unit_price": "NaN"},
        {"description": "Overflow", "qty": "1", "unit_price": "100000000000000"},
        {"description": "NullByte\x00Bad", "qty": "1", "unit_price": "105"},
    ):
        r_bad = await client.post(
            "/api/v1/tw/einvoice/documents",
            json={"track_id": track_id, "issued_date": "2026-01-15", "lines": [bad_line]},
            headers=headers,
        )
        assert r_bad.status_code == 422

    for bad_b2c in (
        {"carrier_type": "paper_b2b"},
        {"print_mark": "N"},
    ):
        r_b2c = await client.post(
            "/api/v1/tw/einvoice/documents",
            json={
                "track_id": track_id,
                "issued_date": "2026-01-15",
                **bad_b2c,
                "lines": [{"description": "Item", "qty": "1", "unit_price": "105"}],
            },
            headers=headers,
        )
        assert r_b2c.status_code == 422


@pytest.mark.asyncio
async def test_tw_einvoice_adversarial_xml_rotation_multitrack_and_workflow_order(
    client: AsyncClient, db_engine: AsyncEngine
) -> None:
    co = await setup_company_with_admin(client, code="EINV4")
    await _enable_tw_einvoice(client, co.headers)
    await _setup_seller_gateway(client, co.headers, gateway_mode="mock_vac")

    # Rotate gateway secret cleanly via POST /gateway-config/rotate-secret
    rot = await client.post("/api/v1/tw/einvoice/gateway-config/rotate-secret", headers=co.headers)
    assert rot.status_code == 200
    assert rot.json()["has_api_secret"] is True

    t1 = (
        await client.post(
            "/api/v1/tw/einvoice/tracks",
            json={"roc_year_month": "11502", "track_prefix": "GH", "start_no": 1, "end_no": 10},
            headers=co.headers,
        )
    ).json()
    t2 = (
        await client.post(
            "/api/v1/tw/einvoice/tracks",
            json={"roc_year_month": "11502", "track_prefix": "JK", "start_no": 1, "end_no": 10},
            headers=co.headers,
        )
    ).json()
    await _assert_einvoice_input_and_ssrf_guards(client, t1["id"], co.headers)

    # Issue B2C on GH at 2026-01-20 -> F0401 must have TaxAmount=0 and gross SalesAmount=105
    b2c_doc = (
        await client.post(
            "/api/v1/tw/einvoice/documents",
            json={
                "track_id": t1["id"],
                "issued_date": "2026-01-20",
                "lines": [{"description": "B2C Coffee", "qty": "1", "unit_price": "105"}],
            },
            headers=co.headers,
        )
    ).json()
    b2c_xml = ET.fromstring(
        (
            await client.get(
                f"/api/v1/tw/einvoice/documents/{b2c_doc['id']}/xml", headers=co.headers
            )
        ).text
    )
    ns_f04 = "{urn:GEINV:eInvoiceMessage:F0401:4.0}"
    assert b2c_xml.findtext(f".//{ns_f04}SalesAmount") == "105"
    assert b2c_xml.findtext(f".//{ns_f04}TaxAmount") == "0"
    assert b2c_xml.findtext(f".//{ns_f04}FreeTaxSalesAmount") == "0"
    assert b2c_xml.findtext(f".//{ns_f04}ZeroTaxSalesAmount") == "0"

    # Multi-track auto-selection: 2026-01-18 precedes GH (2026-01-20), so JK is selected!
    auto_doc = (
        await client.post(
            "/api/v1/tw/einvoice/documents",
            json={
                "issued_date": "2026-01-18",
                "buyer_tax_id": "04595257",
                "buyer_name": "B2B Buyer",
                "lines": [{"description": "Service", "qty": "1", "unit_price": "1050"}],
            },
            headers=co.headers,
        )
    ).json()
    assert auto_doc["gui_number"] == "JK00000001"

    # Allowance G0401 & G0501 XML + transmissions + preserved original reason vs void_reason
    alw_resp = await client.post(
        f"/api/v1/tw/einvoice/documents/{auto_doc['id']}/allowances",
        json={
            "allowance_date": "2026-01-19",
            "reason": "Initial discount",
            "lines": [{"description": "Disc", "qty": "1", "unit_price": "100", "amount": "100"}],
        },
        headers=co.headers,
    )
    assert alw_resp.status_code == 201, alw_resp.text
    alw = alw_resp.json()
    g04_resp = await client.get(
        f"/api/v1/tw/einvoice/allowances/{alw['id']}/xml", headers=co.headers
    )
    assert g04_resp.status_code == 200
    assert (
        ET.fromstring(g04_resp.text).findtext(".//{urn:GEINV:eInvoiceMessage:G0401:4.0}TotalAmount")
        == "100"
    )

    alw_void = (
        await client.post(
            f"/api/v1/tw/einvoice/allowances/{alw['id']}/void",
            json={"reason": "Cancel discount"},
            headers=co.headers,
        )
    ).json()
    assert alw_void["reason"] == "Initial discount"
    assert alw_void["void_reason"] == "Cancel discount"
    g05_resp = await client.get(
        f"/api/v1/tw/einvoice/allowances/{alw['id']}/xml", headers=co.headers
    )
    assert "G0501" in g05_resp.text
    assert "Cancel discount" in g05_resp.text
    alw_txs = (
        await client.get(
            f"/api/v1/tw/einvoice/allowances/{alw['id']}/transmissions", headers=co.headers
        )
    ).json()
    assert [t["message_type"] for t in alw_txs] == ["G0401", "G0501"]

    # Corrupted encrypted_api_secret degrades gracefully to FAILED transmission (not 500)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE tw_einvoice_gateway_configs SET encrypted_api_secret = 'enc:v1:corrupted'"
                " WHERE company_id = :cid"
            ),
            {"cid": str(co.company_id)},
        )
    corrupted_issue = await client.post(
        "/api/v1/tw/einvoice/documents",
        json={
            "track_id": t2["id"],
            "issued_date": "2026-01-25",
            "lines": [{"description": "Resilient", "qty": "1", "unit_price": "105"}],
        },
        headers=co.headers,
    )
    assert corrupted_issue.status_code == 201
    c_txs = (
        await client.get(
            f"/api/v1/tw/einvoice/documents/{corrupted_issue.json()['id']}/transmissions",
            headers=co.headers,
        )
    ).json()
    assert c_txs[0]["status"] == "failed"

    # Workflow approval is NOT consumed when RECEIVABLES_INVOICE_VALIDATE_VOID blocks AR void
    await _setup_seller_gateway(client, co.headers, gateway_mode="turnkey_outbox", api_secret=None)
    ar_inv = await _setup_shipped_ar_invoice(client, co.company_id, co.headers)
    today = dt.date.today()
    cur_ym = (
        f"{today.year - 1911:03d}{(today.month if today.month % 2 == 0 else today.month + 1):02d}"
    )
    await client.post(
        "/api/v1/tw/einvoice/tracks",
        json={"roc_year_month": cur_ym, "track_prefix": "WF", "start_no": 1, "end_no": 10},
        headers=co.headers,
    )
    einv_wf = (
        await client.post(
            "/api/v1/tw/einvoice/documents",
            json={"receivables_invoice_id": ar_inv["id"]},
            headers=co.headers,
        )
    ).json()
    wf_def = await client.post(
        "/api/v1/workflows/definitions",
        json={
            "entity_type": "invoice",
            "transition": "void",
            "name": "AR Void Gate",
            "allow_self_approval": True,
            "steps": [
                {
                    "step_order": 1,
                    "step_name": "Approve",
                    "required_permission": "receivables.invoice.void",
                    "min_amount": "0",
                }
            ],
        },
        headers=co.headers,
    )
    assert wf_def.status_code == 201, wf_def.text
    wf_inst_resp = await client.post(
        "/api/v1/workflows/instances",
        json={"entity_type": "invoice", "transition": "void", "entity_id": ar_inv["id"]},
        headers=co.headers,
    )
    assert wf_inst_resp.status_code == 201, wf_inst_resp.text
    await _assert_workflow_approval_preserved_across_einv_block(
        client, wf_inst_resp.json()["id"], einv_wf["id"], str(ar_inv["id"]), co.headers, co.headers
    )


async def _assert_workflow_approval_preserved_across_einv_block(
    client: AsyncClient,
    wf_inst_id: str,
    einv_id: str,
    ar_inv_id: str,
    approver_headers: dict[str, str],
    owner_headers: dict[str, str],
) -> None:
    assert (
        await client.post(
            f"/api/v1/workflows/instances/{wf_inst_id}/approve",
            json={"comment": "ok"},
            headers=approver_headers,
        )
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/receivables/invoices/{ar_inv_id}/void", headers=owner_headers)
    ).status_code == 409
    assert (
        await client.post(
            f"/api/v1/tw/einvoice/documents/{einv_id}/void",
            json={"reason": "Void GUI"},
            headers=owner_headers,
        )
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/receivables/invoices/{ar_inv_id}/void", headers=owner_headers)
    ).status_code == 200


@pytest.mark.asyncio
async def test_reencrypt_gateway_secrets_handles_plaintext_and_undecryptable(
    client: AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`reencrypt_gateway_secrets` upgrades plaintext/retired keys and fails closed on garbage."""
    import uuid

    from cryptography.fernet import Fernet

    from app.core.authorization import ActorContext, actor_context
    from app.core.exceptions import ConflictError
    from app.core.settings import get_settings
    from app.core.tenancy import company_context
    from app.plugins.tw_einvoice import service as einv_service

    co = await setup_company_with_admin(client)
    await _enable_tw_einvoice(client, co.headers)
    await _setup_seller_gateway(client, co.headers, api_secret="initial-secret")
    # Disable plugin — reencrypt_gateway_secrets must still succeed
    assert (
        await client.patch(
            "/api/v1/plugins/tw_einvoice", json={"is_enabled": False}, headers=co.headers
        )
    ).status_code == 200

    # Inject legacy plaintext directly to verify plaintext upgrade
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE tw_einvoice_gateway_configs SET encrypted_api_secret = 'legacy-plain'"
                " WHERE company_id = :cid"
            ),
            {"cid": str(co.company_id)},
        )

    actor = ActorContext(
        user_id=uuid.UUID("00000000-0000-0000-0000-000000000016"),
        permission_codes=frozenset({"tw_einvoice.config.manage"}),
        is_system_actor=True,
    )
    with actor_context(actor), company_context(co.company_id):
        assert await einv_service.reencrypt_gateway_secrets(db_session) == 1
        assert await einv_service.reencrypt_gateway_secrets(db_session) == 0

    # Wrong key -> ConflictError (and releases FOR UPDATE transaction)
    other_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", other_key)
    get_settings.cache_clear()
    try:
        with (
            actor_context(actor),
            company_context(co.company_id),
            pytest.raises(ConflictError, match="cannot be decrypted"),
        ):
            await einv_service.reencrypt_gateway_secrets(db_session)
        assert not db_session.in_transaction()

        # Production-like environment with unset keys -> SecretEncryptionConfigError rolls back tx
        from app.core.exceptions import SecretEncryptionConfigError

        monkeypatch.setenv("APP_ENVIRONMENT", "production")
        monkeypatch.delenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", raising=False)
        get_settings.cache_clear()
        with (
            actor_context(actor),
            company_context(co.company_id),
            pytest.raises(SecretEncryptionConfigError),
        ):
            await einv_service.reencrypt_gateway_secrets(db_session)
        assert not db_session.in_transaction()

        # rotate_gateway_secret with NULL encrypted_api_secret commits & releases FOR UPDATE lock
        monkeypatch.delenv("APP_ENVIRONMENT", raising=False)
        get_settings.cache_clear()
        await _enable_tw_einvoice(client, co.headers)
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE tw_einvoice_gateway_configs SET encrypted_api_secret = NULL "
                    "WHERE company_id = :cid"
                ),
                {"cid": str(co.company_id)},
            )
        with actor_context(actor), company_context(co.company_id):
            rotated_cfg = await einv_service.rotate_gateway_secret(db_session)
            assert rotated_cfg.has_api_secret is False
        assert not db_session.in_transaction()
    finally:
        monkeypatch.delenv("APP_ENVIRONMENT", raising=False)
        monkeypatch.delenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", raising=False)
        get_settings.cache_clear()
