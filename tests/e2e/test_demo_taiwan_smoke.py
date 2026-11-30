"""End-to-end smoke, idempotency, self-healing, and guard tests for `app.cli.demo_taiwan`."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.cli import demo_taiwan
from app.cli.bootstrap_admin import bootstrap_admin
from app.cli.demo_o2c import run_demo
from app.cli.demo_taiwan import (
    TW_CUSTOMER_CODE,
    TW_PRODUCT_SKU,
    TW_SUPPLIER_CODE,
    _login_http,
    _resolve_canonical_demo_date,
    _run_act_1_plugins_and_track,
    _TaiwanMasterdata,
    run_demo_taiwan,
)


@pytest.mark.asyncio
async def test_demo_taiwan_runs_idempotently_self_heals_and_preserves_o2c(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify 5-act Taiwan flow, zero-drift rerun, self-healing, and `demo_o2c` compat."""
    from app.main import app

    monkeypatch.setenv("BOOTSTRAP_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "adminpassword123")

    await bootstrap_admin(
        email="admin@example.com",
        password="adminpassword123",
        company_code="TWDEMO",
        company_name="Taiwan Demo Precision Co.",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as demo_client:
        first_run = await run_demo_taiwan(demo_client)
        assert first_run.settled_canonical_in_this_run is True
        assert first_run.plugin_disabled_status == 403
        assert first_run.ar_void_blocked_status == 409
        assert Decimal(first_run.prev_carry_forward_tax) == Decimal("50")
        assert Decimal(first_run.decl_401_previous_offset) == Decimal("50")
        assert Decimal(first_run.decl_401_net_output_tax) == Decimal("140")
        assert Decimal(first_run.decl_401_net_input_tax) == Decimal("50")
        assert Decimal(first_run.decl_401_net_payable) == Decimal("40")
        assert first_run.media_record_count == 4
        assert first_run.eas_is_balanced is True
        assert first_run.tifrs_is_balanced is True
        assert Decimal(first_run.gl_input_vat_balance) == Decimal("50")
        assert Decimal(first_run.gl_output_vat_balance) == Decimal("90")

        # Verify exact GL Trial Balance and 1260 / 2204 VAT balances after Run 1.
        login_resp = await demo_client.post(
            "/auth/login",
            json={"email": "admin@example.com", "password": "adminpassword123"},
        )
        login_resp.raise_for_status()
        headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}
        tb_resp = await demo_client.get("/api/v1/reports/trial-balance", headers=headers)
        tb_resp.raise_for_status()
        tb_rows = tb_resp.json()
        tb_debit = sum((Decimal(r["total_debit"]) for r in tb_rows), Decimal("0"))
        tb_credit = sum((Decimal(r["total_credit"]) for r in tb_rows), Decimal("0"))
        assert tb_debit == tb_credit
        tb_by_code = {row["account_code"]: row for row in tb_rows}
        assert Decimal(tb_by_code["1260"]["total_debit"]) - Decimal(
            tb_by_code["1260"]["total_credit"]
        ) == Decimal("50")
        assert Decimal(tb_by_code["2204"]["total_credit"]) - Decimal(
            tb_by_code["2204"]["total_debit"]
        ) == Decimal("90")
        # 2-unit PO @ 525 and 2-unit SO ship leave zero 1300 Inventory residue & zero on-hand stock.
        assert Decimal(tb_by_code["1300"]["total_debit"]) - Decimal(
            tb_by_code["1300"]["total_credit"]
        ) == Decimal("0")
        prods = (await demo_client.get("/api/v1/products", headers=headers)).json()
        tw_prod_id = next(p["id"] for p in prods if p["sku"] == TW_PRODUCT_SKU)
        inv_summary = (
            await demo_client.get(
                "/api/v1/inventory/summary", params={"product_id": tw_prod_id}, headers=headers
            )
        ).json()
        assert Decimal(inv_summary[0]["on_hand"]) == Decimal("0")

        # Second run reuses exact records with zero database mutations or ledger/401 drift.
        second_run = await run_demo_taiwan(demo_client)
        assert second_run.settled_canonical_in_this_run is False
        assert second_run.plugin_disabled_status is None
        assert second_run.ar_void_blocked_status == 409
        assert second_run.b2b_einvoice_id == first_run.b2b_einvoice_id
        assert second_run.b2b_gui_number == first_run.b2b_gui_number
        assert second_run.allowance_id == first_run.allowance_id
        assert second_run.b2c_einvoice_id == first_run.b2c_einvoice_id
        assert second_run.b2c_gui_number == first_run.b2c_gui_number
        assert second_run.decl_401_net_payable == first_run.decl_401_net_payable
        assert second_run.media_record_count == first_run.media_record_count
        assert second_run.gl_input_vat_balance == first_run.gl_input_vat_balance
        assert second_run.gl_output_vat_balance == first_run.gl_output_vat_balance

        tb_after_rerun = await demo_client.get("/api/v1/reports/trial-balance", headers=headers)
        assert sum((Decimal(r["total_debit"]) for r in tb_after_rerun.json()), Decimal("0")) == (
            tb_debit
        )

        # Deactivate supplier & customer -> verify self-healing restores clean state & flags change
        sups = (await demo_client.get("/api/v1/suppliers", headers=headers)).json()
        sup_id = next(s["id"] for s in sups if s["code"] == TW_SUPPLIER_CODE)
        assert (
            await demo_client.patch(
                f"/api/v1/suppliers/{sup_id}", json={"is_active": False}, headers=headers
            )
        ).status_code == 200

        custs = (await demo_client.get("/api/v1/customers", headers=headers)).json()
        cust_id = next(c["id"] for c in custs if c["code"] == TW_CUSTOMER_CODE)
        assert (
            await demo_client.patch(
                f"/api/v1/customers/{cust_id}",
                json={"credit_limit": "1.000000", "is_active": False},
                headers=headers,
            )
        ).status_code == 200

        healed_run = await run_demo_taiwan(demo_client)
        assert healed_run.settled_canonical_in_this_run is True
        assert healed_run.b2b_einvoice_id == first_run.b2b_einvoice_id
        assert healed_run.decl_401_net_payable == first_run.decl_401_net_payable

        sups_after = (await demo_client.get("/api/v1/suppliers", headers=headers)).json()
        healed_sup = next(s for s in sups_after if s["id"] == sup_id)
        assert healed_sup["is_active"] is True
        custs_after = (await demo_client.get("/api/v1/customers", headers=headers)).json()
        healed_cust = next(c for c in custs_after if c["id"] == cust_id)
        assert healed_cust["is_active"] is True
        assert Decimal(healed_cust["credit_limit"]) >= Decimal("500000")

        post_heal_run = await run_demo_taiwan(demo_client)
        assert post_heal_run.settled_canonical_in_this_run is False

        # Simulate ROC bi-month rollover (+70 days): re-run must stay anchored to Run 1's period
        # with zero mutations, no extra track, and no premature finalization of Run 1's period.
        future_utc = demo_taiwan._utc_today() + timedelta(days=70)
        with monkeypatch.context() as mp:
            mp.setattr(demo_taiwan, "_utc_today", lambda: future_utc)
            rollover_run = await run_demo_taiwan(demo_client)
        assert rollover_run.settled_canonical_in_this_run is False
        assert rollover_run.current_roc_year_month == first_run.current_roc_year_month
        assert rollover_run.prev_roc_year_month == first_run.prev_roc_year_month
        assert rollover_run.b2b_einvoice_id == first_run.b2b_einvoice_id
        assert rollover_run.decl_401_net_payable == first_run.decl_401_net_payable
        assert rollover_run.eas_is_balanced is True
        assert rollover_run.tifrs_is_balanced is True
        assert rollover_run.gl_input_vat_balance == first_run.gl_input_vat_balance
        assert rollover_run.gl_output_vat_balance == first_run.gl_output_vat_balance

        # Phase 1 O2C baseline demo must still succeed cleanly in the same Taiwan-enabled company.
        await run_demo(demo_client)


@pytest.mark.asyncio
async def test_demo_taiwan_fails_closed_in_production_and_staging(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production-like `APP_ENVIRONMENT` (`production`, `staging`) must reject demo execution."""
    from app.core.settings import get_settings
    from app.main import app

    monkeypatch.setenv("BOOTSTRAP_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "adminpassword123")
    monkeypatch.delenv("ALLOW_DEMO_TAIWAN_IN_PRODUCTION", raising=False)

    await bootstrap_admin(
        email="admin@example.com",
        password="adminpassword123",
        company_code="TWPROD",
        company_name="Taiwan Prod Gate Co.",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as demo_client:
        for env_name in ("production", "staging"):
            monkeypatch.setenv("APP_ENVIRONMENT", env_name)
            get_settings.cache_clear()
            try:
                with pytest.raises(RuntimeError, match=f"APP_ENVIRONMENT={env_name}"):
                    await run_demo_taiwan(demo_client)
            finally:
                monkeypatch.delenv("APP_ENVIRONMENT", raising=False)
                get_settings.cache_clear()

        login_resp = await demo_client.post(
            "/auth/login",
            json={"email": "admin@example.com", "password": "adminpassword123"},
        )
        login_resp.raise_for_status()
        headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}
        sup_resp = await demo_client.get("/api/v1/suppliers", headers=headers)
        sup_resp.raise_for_status()
        assert all(s["code"] != TW_SUPPLIER_CODE for s in sup_resp.json())


@pytest.mark.asyncio
async def test_demo_taiwan_login_redacts_password_gateway_502_and_utc_date_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `_login_http` redacts 422 body, gateway 502 raises HTTPStatusError, and UTC date."""
    secret_pw = "SUPER_SECRET_PASSWORD_999"

    def _login_422_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "detail": [
                    {
                        "type": "value_error",
                        "input": {"email": "bad@example.com", "password": secret_pw},
                    }
                ]
            },
        )

    async with AsyncClient(
        transport=httpx.MockTransport(_login_422_handler),
        base_url="http://mock.local",
    ) as mock_client:
        with pytest.raises(RuntimeError, match="HTTP 422") as exc_info:
            await _login_http(mock_client, "http://mock.local", "bad@example.com", secret_pw)
        assert secret_pw not in str(exc_info.value)

    def _gw_502_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/plugins/tw_reports"):
            return httpx.Response(200, json={"is_enabled": True, "config": {}})
        if "/plugins/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "is_enabled": True,
                    "config": {
                        "strict_legacy_ban_mod10": False,
                        "vat_rate": "0.0500",
                        "ar_invoice_tax_inclusive": True,
                        "auto_transmit_xml": True,
                        "block_ar_void_when_gui_active": True,
                        "seller_tax_id": "22099131",
                        "tax_registration_no": "123456789",
                        "ap_bill_tax_inclusive": True,
                        "default_input_deduction_code": "1",
                        "auto_post_vat_journal": True,
                        "input_vat_account_code": "1260",
                        "output_vat_account_code": "2204",
                        "revenue_account_code": "4000",
                        "input_vat_offset_account_code": "5110",
                        "default_standard": "EAS",
                        "include_zero_balance_lines": False,
                        "roc_year_format": True,
                    },
                },
            )
        if request.url.path.endswith("/tw/einvoice/gateway-config"):
            return httpx.Response(502, text="<html>Bad Gateway</html>")
        return httpx.Response(200, json=[])

    md = _TaiwanMasterdata(
        company_id="co-1",
        demo_date=date(2026, 2, 28),
        prev_roc_ym="11411",
        cur_roc_ym="11501",
        supplier={"id": "s-1"},
        customer={"id": "c-1", "name": "Cust"},
        product={"id": "p-1"},
    )
    async with AsyncClient(
        transport=httpx.MockTransport(_gw_502_handler),
        base_url="http://mock.local",
    ) as mock_client:
        with pytest.raises(httpx.HTTPStatusError) as http_exc:
            await _run_act_1_plugins_and_track(
                mock_client, {"Authorization": "Bearer x"}, "http://mock.local/api/v1", md
            )
        assert http_exc.value.response.status_code == 502

    # Fresh company resolves UTC date (never jumping ahead to Taiwan UTC+8 next bi-month)
    async with AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=[])),
        base_url="http://mock.local",
    ) as empty_client:
        monkeypatch.setattr(demo_taiwan, "_utc_today", lambda: date(2026, 2, 28))
        resolved_dt, has_ar = await _resolve_canonical_demo_date(
            empty_client,
            {"Authorization": "Bearer x"},
            "http://mock.local/api/v1",
            supplier_id="s-1",
            customer_id="c-1",
        )
        assert resolved_dt == date(2026, 2, 28)
        assert has_ar is False
