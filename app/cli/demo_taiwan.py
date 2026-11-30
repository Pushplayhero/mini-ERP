"""One-click Phase 4 Taiwan Localization interactive demo (live HTTP client).

Requires a running, migrated API server (`uvicorn app.main:app`) with at
least the initial company/admin bootstrapped (`app.cli.bootstrap_admin`).
Complements `app.cli.demo_o2c`, `app.cli.demo_platform`, and `app.cli.demo_suites`
by exercising all three opt-in Taiwan localization plugins end to end:

1. **Act 1 — Per-Tenant Plugin Gating, Encrypted Gateway & Gapless Track**:
   Proves disabled tenants fail closed with HTTP 403 (`RequirePluginEnabled`),
   enables `tw_einvoice`, `tw_tax`, and `tw_reports`, configures an encrypted
   `MOCK_VAC` seller gateway (`has_api_secret=True`, never returning plaintext),
   and provisions an active `TW 00000001..00000099` GUI track for the current
   ROC bi-monthly period.
2. **Act 2 — Prior-Period 401 Finalization & Offset Carry-Forward Chain**:
   Records a deductible manual input voucher in the immediately preceding ROC
   bi-month (`prev_roc_bimonth`) and finalizes its 401 return (`carry_forward=50`),
   leaving the current period open so `make demo`, `make demo-platform`, and
   `make demo-suites` continue working on the same tenant.
3. **Act 3 — P2P / O2C Auto VAT GL Reclassification & MIG 4.0 E-Invoicing**:
   Executes a 1,050 TWD AP bill (`5%` VAT split -> `Dr 1260 / Cr 5110 50`) and a
   2,100 TWD AR invoice (`5%` VAT split -> `Dr 4000 / Cr 2204 100`), issues a
   linked B2B e-invoice (`F0401`), proves `receivables.invoice.validate_void` blocks
   AR void with HTTP 409 while the GUI is live, issues a `G0401` allowance
   (`Dr 2204 / Cr 4000 10`), and issues a standalone B2C mobile-carrier invoice.
4. **Act 4 — Bi-Monthly 401 Preview & 81-Byte ASCII MOF BLTXT Export**:
   Previews the current-period 401 declaration (`previous_offset_tax` auto-chained,
   net payable calculation) and validates every CRLF record in the BLTXT export is
   strictly 81 ASCII bytes.
5. **Act 5 — Dual EAS / T-IFRS Statutory Statements & UTF-8 BOM CSV Exports**:
   Fetches balanced `EAS` and `T_IFRS` Balance Sheets (`is_balanced=True`),
   Income Statement, General Ledger (`1260`/`2204` balances), and UTF-8 BOM CSVs.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx

from app.core.settings import get_settings
from app.plugins.tw_common.validators import (
    date_to_roc_bimonth,
    prev_roc_bimonth,
    roc_bimonth_date_range,
)

TW_SUPPLIER_CODE = "TW-SUP-01"
TW_CUSTOMER_CODE = "TW-CUST-01"
TW_PRODUCT_SKU = "TW-SKU-01"
TW_SELLER_BAN = "22099131"
TW_BUYER_BAN = "53212539"
TW_PREV_COUNTERPARTY_BAN = "04595257"
TW_SELLER_TAX_REG_NO = "123456789"
TW_SELLER_NAME = "Formosa Demo Precision Ltd."
TW_TRACK_PREFIX = "TW"
TW_TRACK_START = 1
TW_TRACK_END = 99
TW_AP_SUPPLIER_INV_NO = "ZZ12345678"
TW_CARRIER_ID = "/DEMO123"
TW_PREV_VOUCHER_NAME = "TW Demo Input CarryForward"
TW_PREV_GUI_NO = "AA10000001"
TW_CUSTOMER_CREDIT_LIMIT = "500000.000000"
TW_SKU_STANDARD_COST = "525.000000"

AP_PO_QTY = Decimal("2")
AP_UNIT_COST = "525.000000"
AP_BILL_TOTAL = Decimal("1050")

AR_SO_QTY = Decimal("2")
AR_UNIT_PRICE = "1050.000000"
AR_INV_TOTAL = Decimal("2100")

REQUIRED_ACCOUNTS: tuple[tuple[str, str, str], ...] = (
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
)


@dataclass(frozen=True)
class DemoTaiwanResult:
    """Structured summary returned by `run_demo_taiwan` for CLI display and tests."""

    company_id: str
    prev_roc_year_month: str
    current_roc_year_month: str
    plugin_disabled_status: int | None
    ar_void_blocked_status: int
    prev_carry_forward_tax: str
    b2b_einvoice_id: str
    b2b_gui_number: str
    allowance_id: str
    allowance_no: str
    b2c_einvoice_id: str
    b2c_gui_number: str
    decl_401_previous_offset: str
    decl_401_net_output_tax: str
    decl_401_net_input_tax: str
    decl_401_net_payable: str
    media_record_count: int
    eas_is_balanced: bool
    tifrs_is_balanced: bool
    gl_input_vat_balance: str
    gl_output_vat_balance: str
    settled_canonical_in_this_run: bool


@dataclass(frozen=True)
class _TaiwanMasterdata:
    company_id: str
    demo_date: date
    prev_roc_ym: str
    cur_roc_ym: str
    supplier: dict[str, Any]
    customer: dict[str, Any]
    product: dict[str, Any]


def _resolve_base_url(base_url: str | None) -> str:
    raw = base_url or os.environ.get("DEMO_BASE_URL") or "http://127.0.0.1:8000"
    return raw.rstrip("/")


def _load_admin_credentials() -> tuple[str, str]:
    email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL") or os.environ.get("DEMO_ADMIN_EMAIL")
    password = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD") or os.environ.get("DEMO_ADMIN_PASSWORD")
    if not email or not password:
        raise RuntimeError(
            "demo_taiwan: BOOTSTRAP_ADMIN_EMAIL/BOOTSTRAP_ADMIN_PASSWORD (or "
            "DEMO_ADMIN_EMAIL/DEMO_ADMIN_PASSWORD) must be provided in the environment."
        )
    return email, password


def _utc_today() -> date:
    """Return today's UTC date (isolated helper for deterministic rollover testing)."""
    return datetime.now(UTC).date()


def _assert_not_blocked_in_production() -> None:
    settings = get_settings()
    allow_prod = os.environ.get("ALLOW_DEMO_TAIWAN_IN_PRODUCTION", "").lower() in (
        "1",
        "true",
        "yes",
    )
    if settings.is_production_like and not allow_prod:
        raise RuntimeError(
            f"demo_taiwan: APP_ENVIRONMENT={settings.environment} forbids seeding demo "
            "business transactions unless ALLOW_DEMO_TAIWAN_IN_PRODUCTION=1 is explicitly set."
        )


async def _login_http(
    client: httpx.AsyncClient, base_url: str, email: str, password: str
) -> tuple[dict[str, str], str]:
    resp = await client.post(
        f"{base_url}/auth/login",
        json={"email": email, "password": password},
    )
    if resp.status_code == 401:
        raise RuntimeError(
            f"demo_taiwan: login failed (401) for {email!r}. "
            "Have you run bootstrap_admin and verified credentials?"
        )
    if resp.status_code != 200:
        raise RuntimeError(f"demo_taiwan: login failed with HTTP {resp.status_code} for {email!r}.")
    data: dict[str, Any] = resp.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, str(data["active_company_id"])


async def _find_compatible_row(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    *,
    list_path: str,
    match: Callable[[dict[str, Any]], bool],
    compatible: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any] | None:
    resp = await client.get(list_path, headers=headers)
    resp.raise_for_status()
    rows: list[dict[str, Any]] = resp.json()
    for row in rows:
        if match(row):
            if compatible is not None and not compatible(row):
                raise RuntimeError(f"Incompatible existing record at {list_path}: {row!r}")
            return row
    return None


async def _get_or_create(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    *,
    list_path: str,
    create_path: str,
    payload: dict[str, Any],
    match: Callable[[dict[str, Any]], bool],
    compatible: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[dict[str, Any], bool]:
    existing = await _find_compatible_row(
        client, headers, list_path=list_path, match=match, compatible=compatible
    )
    if existing is not None:
        return existing, False

    create_resp = await client.post(create_path, json=payload, headers=headers)
    if create_resp.status_code == 409:
        recovered = await _find_compatible_row(
            client, headers, list_path=list_path, match=match, compatible=compatible
        )
        if recovered is not None:
            return recovered, False
        raise RuntimeError(
            f"demo_taiwan: creation at {create_path} returned 409 conflict with no matching "
            f"compatible record on retry: {create_resp.text}"
        )
    create_resp.raise_for_status()
    created: dict[str, Any] = create_resp.json()
    return created, True


async def _ensure_active_record(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    patch_path: str,
    row: dict[str, Any],
    patch_payload: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    if row["is_active"] and patch_payload is None:
        return row, False
    body = {"is_active": True} if patch_payload is None else patch_payload
    resp = await client.patch(patch_path, json=body, headers=headers)
    resp.raise_for_status()
    updated: dict[str, Any] = resp.json()
    return updated, True


async def _resolve_canonical_demo_date(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    *,
    supplier_id: str,
    customer_id: str,
) -> tuple[date, bool]:
    """Return `(demo_date, canonical_ar_exists)` anchored to existing TW demo docs.

    Defaulting to `_utc_today()` aligns `bill_date`/`invoice_date` with backend UTC
    `received_at`/`shipped_at` timestamps and guarantees `prev_roc_bimonth` never
    locks the current UTC or Taiwan operating period. When the canonical TW-CUST-01
    AR invoice already exists, anchoring to its `invoice_date` keeps re-runs strictly
    idempotent across calendar month and ROC bi-month boundaries.
    """
    utc_today = _utc_today()

    existing_so = await _find_compatible_row(
        client,
        headers,
        list_path=f"{api}/sales-orders",
        match=lambda row: row["customer_id"] == customer_id and row["status"] != "cancelled",
        compatible=lambda row: Decimal(row["total"]) == AR_INV_TOTAL,
    )
    if existing_so is not None:
        existing_ar = await _find_compatible_row(
            client,
            headers,
            list_path=f"{api}/receivables/invoices",
            match=lambda row: row["order_id"] == existing_so["id"] and row["status"] != "voided",
            compatible=lambda row: Decimal(row["total"]) == AR_INV_TOTAL,
        )
        if existing_ar is not None:
            return date.fromisoformat(str(existing_ar["invoice_date"])), True

    existing_po = await _find_compatible_row(
        client,
        headers,
        list_path=f"{api}/purchase-orders",
        match=lambda row: row["supplier_id"] == supplier_id and row["status"] != "cancelled",
        compatible=lambda row: Decimal(row["total"]) == AP_BILL_TOTAL,
    )
    if existing_po is not None:
        existing_ap = await _find_compatible_row(
            client,
            headers,
            list_path=f"{api}/payables/bills",
            match=lambda row: row["order_id"] == existing_po["id"] and row["status"] != "voided",
            compatible=lambda row: Decimal(row["total"]) == AP_BILL_TOTAL,
        )
        if existing_ap is not None:
            ap_date = date.fromisoformat(str(existing_ap["bill_date"]))
            shipped_at_raw = existing_so.get("shipped_at") if existing_so is not None else None
            if shipped_at_raw:
                shipped_date = datetime.fromisoformat(str(shipped_at_raw)).date()
                return max(ap_date, shipped_date), False
            if date_to_roc_bimonth(ap_date) == date_to_roc_bimonth(utc_today):
                return max(ap_date, utc_today), False

    return utc_today, False


async def _ensure_period_and_chart(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    demo_date: date,
    *,
    include_utc_today: bool,
) -> tuple[str, bool]:
    changed = False
    target_dates = (
        dict.fromkeys((_utc_today(), demo_date)) if include_utc_today else {demo_date: None}
    )
    for target_dt in target_dates:

        def _match_period(row: dict[str, Any], dt: date = target_dt) -> bool:
            return (row["year"], row["month"]) == (dt.year, dt.month)

        _, period_created = await _get_or_create(
            client,
            headers,
            list_path=f"{api}/periods",
            create_path=f"{api}/periods",
            payload={"year": target_dt.year, "month": target_dt.month},
            match=_match_period,
            compatible=lambda row: row["status"] == "open",
        )
        changed = changed or period_created

    for code, name, acct_type in REQUIRED_ACCOUNTS:

        def _match_account(row: dict[str, Any], target_code: str = code) -> bool:
            return str(row["code"]) == target_code

        def _compat_account(row: dict[str, Any], target_type: str = acct_type) -> bool:
            return str(row["type"]) == target_type

        _, acct_created = await _get_or_create(
            client,
            headers,
            list_path=f"{api}/accounts",
            create_path=f"{api}/accounts",
            payload={"code": code, "name": name, "type": acct_type},
            match=_match_account,
            compatible=_compat_account,
        )
        changed = changed or acct_created

    uom_resp = await client.get(f"{api}/uom", headers=headers)
    uom_resp.raise_for_status()
    uoms: list[dict[str, Any]] = uom_resp.json()
    ea_uom = next((u for u in uoms if u["code"] == "EA"), uoms[0] if uoms else None)
    if ea_uom is None:
        raise RuntimeError(
            "demo_taiwan: no UoM records found. Run manage_reference_data or seed_demo first."
        )
    return str(ea_uom["id"]), changed


async def _ensure_masterdata(
    client: httpx.AsyncClient, headers: dict[str, str], api: str, *, company_id: str
) -> tuple[_TaiwanMasterdata, bool]:
    supplier, sup_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/suppliers",
        create_path=f"{api}/suppliers",
        payload={
            "code": TW_SUPPLIER_CODE,
            "name": "Formosa Electronics Supply Co.",
            "currency_code": "TWD",
            "payment_terms_days": 30,
        },
        match=lambda row: row["code"] == TW_SUPPLIER_CODE,
        compatible=lambda row: row["currency_code"] == "TWD",
    )
    supplier, sup_healed = await _ensure_active_record(
        client, headers, f"{api}/suppliers/{supplier['id']}", supplier
    )

    customer, cust_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/customers",
        create_path=f"{api}/customers",
        payload={
            "code": TW_CUSTOMER_CODE,
            "name": "Taipei Precision Buyers Ltd.",
            "currency_code": "TWD",
            "credit_limit": TW_CUSTOMER_CREDIT_LIMIT,
            "payment_terms_days": 30,
        },
        match=lambda row: row["code"] == TW_CUSTOMER_CODE,
        compatible=lambda row: row["currency_code"] == "TWD",
    )
    cust_healed = False
    if not customer["is_active"] or Decimal(customer["credit_limit"]) < Decimal(
        TW_CUSTOMER_CREDIT_LIMIT
    ):
        customer, cust_healed = await _ensure_active_record(
            client,
            headers,
            f"{api}/customers/{customer['id']}",
            customer,
            {"credit_limit": TW_CUSTOMER_CREDIT_LIMIT, "is_active": True},
        )

    demo_date, canonical_ar_exists = await _resolve_canonical_demo_date(
        client,
        headers,
        api,
        supplier_id=str(supplier["id"]),
        customer_id=str(customer["id"]),
    )
    cur_roc_ym = date_to_roc_bimonth(demo_date)
    prev_roc_ym = prev_roc_bimonth(cur_roc_ym)
    if prev_roc_ym is None:
        raise RuntimeError(f"demo_taiwan: cannot compute prior period for {cur_roc_ym}")

    ea_id, chart_changed = await _ensure_period_and_chart(
        client,
        headers,
        api,
        demo_date,
        include_utc_today=not canonical_ar_exists,
    )

    product, prod_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/products",
        create_path=f"{api}/products",
        payload={
            "sku": TW_PRODUCT_SKU,
            "name": "Taiwan CNC Controller",
            "uom_id": ea_id,
            "list_price": AR_UNIT_PRICE,
            "standard_cost": TW_SKU_STANDARD_COST,
        },
        match=lambda row: row["sku"] == TW_PRODUCT_SKU,
        compatible=lambda row: str(row["uom_id"]) == ea_id,
    )
    product, prod_healed = await _ensure_active_record(
        client, headers, f"{api}/products/{product['id']}", product
    )

    masterdata_changed = (
        sup_created
        or sup_healed
        or cust_created
        or cust_healed
        or chart_changed
        or prod_created
        or prod_healed
    )
    return (
        _TaiwanMasterdata(
            company_id=company_id,
            demo_date=demo_date,
            prev_roc_ym=prev_roc_ym,
            cur_roc_ym=cur_roc_ym,
            supplier=supplier,
            customer=customer,
            product=product,
        ),
        masterdata_changed,
    )


async def _ensure_plugin_configured(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    *,
    plugin_name: str,
    desired_config: dict[str, Any],
) -> bool:
    resp = await client.get(f"{api}/plugins/{plugin_name}", headers=headers)
    resp.raise_for_status()
    current: dict[str, Any] = resp.json()
    current_cfg: dict[str, Any] = current.get("config", {})
    needs_update = (not current["is_enabled"]) or any(
        current_cfg.get(k) != v for k, v in desired_config.items()
    )
    if not needs_update:
        return False
    patch_resp = await client.patch(
        f"{api}/plugins/{plugin_name}",
        json={"is_enabled": True, "config": desired_config},
        headers=headers,
    )
    patch_resp.raise_for_status()
    return True


def _extract_error_detail(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("detail", ""))
    except ValueError:
        return resp.text


async def _run_act_1_plugins_and_track(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    md: _TaiwanMasterdata,
) -> tuple[int | None, dict[str, Any], bool]:
    rep_status_resp = await client.get(f"{api}/plugins/tw_reports", headers=headers)
    rep_status_resp.raise_for_status()
    plugin_disabled_status: int | None = None
    if not rep_status_resp.json()["is_enabled"]:
        probe = await client.get(f"{api}/tw/reports/mappings", headers=headers)
        plugin_disabled_status = probe.status_code
        probe_detail = _extract_error_detail(probe)
        if plugin_disabled_status != 403 or (
            "tw_reports" not in probe_detail.lower() or "disabled" not in probe_detail.lower()
        ):
            raise RuntimeError(
                f"demo_taiwan: expected HTTP 403 PluginDisabledError for tw_reports, "
                f"got {plugin_disabled_status}: {probe_detail!r}"
            )

    p1 = await _ensure_plugin_configured(
        client,
        headers,
        api,
        plugin_name="tw_einvoice",
        desired_config={
            "strict_legacy_ban_mod10": False,
            "vat_rate": "0.0500",
            "ar_invoice_tax_inclusive": True,
            "auto_transmit_xml": True,
            "block_ar_void_when_gui_active": True,
        },
    )
    p2 = await _ensure_plugin_configured(
        client,
        headers,
        api,
        plugin_name="tw_tax",
        desired_config={
            "seller_tax_id": TW_SELLER_BAN,
            "tax_registration_no": TW_SELLER_TAX_REG_NO,
            "vat_rate": "0.0500",
            "ar_invoice_tax_inclusive": True,
            "ap_bill_tax_inclusive": True,
            "default_input_deduction_code": "1",
            "auto_post_vat_journal": True,
            "input_vat_account_code": "1260",
            "output_vat_account_code": "2204",
            "revenue_account_code": "4000",
            "input_vat_offset_account_code": "5110",
        },
    )
    p3 = await _ensure_plugin_configured(
        client,
        headers,
        api,
        plugin_name="tw_reports",
        desired_config={
            "default_standard": "EAS",
            "include_zero_balance_lines": False,
            "roc_year_format": True,
        },
    )

    gw_get = await client.get(f"{api}/tw/einvoice/gateway-config", headers=headers)
    if gw_get.status_code not in (200, 404):
        gw_get.raise_for_status()
    gw_existing: dict[str, Any] | None = gw_get.json() if gw_get.status_code == 200 else None
    gw_changed = False
    if gw_existing is None or not (
        gw_existing["seller_tax_id"] == TW_SELLER_BAN
        and gw_existing["gateway_mode"] == "mock_vac"
        and gw_existing["has_api_secret"] is True
    ):
        gw_put = await client.put(
            f"{api}/tw/einvoice/gateway-config",
            json={
                "seller_tax_id": TW_SELLER_BAN,
                "seller_name": TW_SELLER_NAME,
                "seller_address": "No. 7, Sec. 5, Xinyi Rd., Taipei",
                "gateway_mode": "mock_vac",
                "api_endpoint": "https://vac.example.tw/mig40",
                "api_secret": f"demo-vac-{secrets.token_hex(12)}",
            },
            headers=headers,
        )
        gw_put.raise_for_status()
        gw_body: dict[str, Any] = gw_put.json()
        if not gw_body["has_api_secret"] or "api_secret" in gw_body:
            raise RuntimeError("demo_taiwan: gateway config failed masked secret invariant")
        gw_changed = True

    track, track_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/tw/einvoice/tracks?roc_year_month={md.cur_roc_ym}",
        create_path=f"{api}/tw/einvoice/tracks",
        payload={
            "roc_year_month": md.cur_roc_ym,
            "track_prefix": TW_TRACK_PREFIX,
            "start_no": TW_TRACK_START,
            "end_no": TW_TRACK_END,
            "is_active": True,
        },
        match=lambda row: (
            row["roc_year_month"] == md.cur_roc_ym
            and row["track_prefix"] == TW_TRACK_PREFIX
            and row["start_no"] == TW_TRACK_START
            and row["end_no"] == TW_TRACK_END
        ),
        compatible=lambda row: bool(row["is_active"]),
    )

    return plugin_disabled_status, track, (p1 or p2 or p3 or gw_changed or track_created)


async def _run_act_2_prev_period_carry_forward(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    md: _TaiwanMasterdata,
) -> tuple[str, bool]:
    prev_decl_resp = await client.get(
        f"{api}/tw/tax/declarations/{md.prev_roc_ym}", headers=headers
    )
    prev_decl_resp.raise_for_status()
    prev_decl: dict[str, Any] = prev_decl_resp.json()
    if prev_decl["status"] == "finalized":
        return str(prev_decl["carry_forward_offset_tax"]), False

    _, prev_end = roc_bimonth_date_range(md.prev_roc_ym)
    await _get_or_create(
        client,
        headers,
        list_path=f"{api}/tw/tax/vouchers?roc_year_month={md.prev_roc_ym}&direction=input",
        create_path=f"{api}/tw/tax/vouchers",
        payload={
            "direction": "input",
            "voucher_date": prev_end.isoformat(),
            "format_code": "25",
            "tax_type": "taxable",
            "deduction_code": "1",
            "gui_number": TW_PREV_GUI_NO,
            "counterparty_tax_id": TW_PREV_COUNTERPARTY_BAN,
            "counterparty_name": TW_PREV_VOUCHER_NAME,
            "sales_amount": "1000.000000",
            "tax_amount": "50.000000",
            "post_vat_journal": False,
        },
        match=lambda row: (
            row["counterparty_name"] == TW_PREV_VOUCHER_NAME
            and row["gui_number"] == TW_PREV_GUI_NO
            and row["status"] == "active"
        ),
        compatible=lambda row: Decimal(row["tax_amount"]) == Decimal("50"),
    )

    fin_resp = await client.post(
        f"{api}/tw/tax/declarations/{md.prev_roc_ym}/finalize",
        json={},
        headers=headers,
    )
    fin_resp.raise_for_status()
    finalized: dict[str, Any] = fin_resp.json()
    return str(finalized["carry_forward_offset_tax"]), True


async def _ensure_p2p_bill(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    md: _TaiwanMasterdata,
) -> bool:
    prod_id = str(md.product["id"])
    po, po_progressed = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/purchase-orders",
        create_path=f"{api}/purchase-orders",
        payload={
            "supplier_id": md.supplier["id"],
            "lines": [{"product_id": prod_id, "qty": str(AP_PO_QTY), "unit_cost": AP_UNIT_COST}],
        },
        match=lambda row: (
            row["supplier_id"] == md.supplier["id"] and row["status"] != "cancelled"
        ),
        compatible=lambda row: Decimal(row["total"]) == AP_BILL_TOTAL,
    )
    if po["status"] == "draft":
        r = await client.post(f"{api}/purchase-orders/{po['id']}/confirm", headers=headers)
        r.raise_for_status()
        po = r.json()
        po_progressed = True
    if po["status"] == "confirmed":
        r = await client.post(f"{api}/purchase-orders/{po['id']}/receive", headers=headers)
        r.raise_for_status()
        po = r.json()
        po_progressed = True

    _, bill_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/payables/bills",
        create_path=f"{api}/payables/bills",
        payload={
            "order_id": po["id"],
            "supplier_invoice_no": TW_AP_SUPPLIER_INV_NO,
            "bill_date": md.demo_date.isoformat(),
        },
        match=lambda row: row["order_id"] == po["id"] and row["status"] != "voided",
        compatible=lambda row: Decimal(row["total"]) == AP_BILL_TOTAL,
    )
    return po_progressed or bill_created


async def _run_act_3_p2p_and_o2c_tax_einvoice(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    md: _TaiwanMasterdata,
    track: dict[str, Any],
) -> tuple[int, dict[str, Any], dict[str, Any], dict[str, Any], bool]:
    prod_id = str(md.product["id"])
    date_iso = md.demo_date.isoformat()

    # 1. P2P purchase order -> goods receipt -> 1,050 TWD vendor bill (50 Input VAT 1260)
    p2p_changed = await _ensure_p2p_bill(client, headers, api, md)

    # 2. O2C sales order -> shipment -> 2,100 TWD AR invoice (100 Output VAT 2204)
    existing_so = await _find_compatible_row(
        client,
        headers,
        list_path=f"{api}/sales-orders",
        match=lambda row: (
            row["customer_id"] == md.customer["id"] and row["status"] != "cancelled"
        ),
        compatible=lambda row: Decimal(row["total"]) == AR_INV_TOTAL,
    )
    remaining_to_ship = (
        AR_SO_QTY
        if existing_so is None or existing_so["status"] in ("draft", "confirmed")
        else Decimal("0")
    )
    stock_adjusted = False
    if remaining_to_ship > 0:
        inv_sum = await client.get(
            f"{api}/inventory/summary", params={"product_id": prod_id}, headers=headers
        )
        inv_sum.raise_for_status()
        on_hand = Decimal(inv_sum.json()[0]["on_hand"]) if inv_sum.json() else Decimal("0")
        if on_hand < remaining_to_ship:
            adj = await client.post(
                f"{api}/inventory/adjustments",
                json={
                    "product_id": prod_id,
                    "qty_delta": str(remaining_to_ship - on_hand),
                    "reason": "TW demo opening stock top-up",
                },
                headers=headers,
            )
            adj.raise_for_status()
            stock_adjusted = True

    so, so_progressed = (
        (existing_so, False)
        if existing_so is not None
        else await _get_or_create(
            client,
            headers,
            list_path=f"{api}/sales-orders",
            create_path=f"{api}/sales-orders",
            payload={
                "customer_id": md.customer["id"],
                "lines": [
                    {"product_id": prod_id, "qty": str(AR_SO_QTY), "unit_price": AR_UNIT_PRICE}
                ],
            },
            match=lambda row: (
                row["customer_id"] == md.customer["id"] and row["status"] != "cancelled"
            ),
            compatible=lambda row: Decimal(row["total"]) == AR_INV_TOTAL,
        )
    )
    if so["status"] == "draft":
        r = await client.post(f"{api}/sales-orders/{so['id']}/confirm", headers=headers)
        r.raise_for_status()
        so = r.json()
        so_progressed = True
    if so["status"] == "confirmed":
        r = await client.post(f"{api}/sales-orders/{so['id']}/ship", headers=headers)
        r.raise_for_status()
        so = r.json()
        so_progressed = True

    ar_inv, ar_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/receivables/invoices",
        create_path=f"{api}/receivables/invoices",
        payload={"order_id": so["id"], "invoice_date": date_iso},
        match=lambda row: row["order_id"] == so["id"] and row["status"] != "voided",
        compatible=lambda row: Decimal(row["total"]) == AR_INV_TOTAL,
    )

    # 3. AR-linked B2B e-invoice (F0401) + void-hook protection (409)
    b2b_doc, b2b_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/tw/einvoice/documents",
        create_path=f"{api}/tw/einvoice/documents",
        payload={
            "track_id": track["id"],
            "receivables_invoice_id": ar_inv["id"],
            "issued_date": date_iso,
            "buyer_tax_id": TW_BUYER_BAN,
            "buyer_name": md.customer["name"],
        },
        match=lambda row: (
            row["receivables_invoice_id"] == ar_inv["id"] and row["status"] == "issued"
        ),
        compatible=lambda row: Decimal(row["total_amount"]) == AR_INV_TOTAL,
    )
    f04_resp = await client.get(f"{api}/tw/einvoice/documents/{b2b_doc['id']}/xml", headers=headers)
    f04_resp.raise_for_status()
    ET.fromstring(f04_resp.text)

    ar_void_probe = await client.post(
        f"{api}/receivables/invoices/{ar_inv['id']}/void", headers=headers
    )
    ar_void_detail = _extract_error_detail(ar_void_probe)
    if ar_void_probe.status_code != 409 or "e-invoice" not in ar_void_detail.lower():
        raise RuntimeError(
            f"demo_taiwan: expected HTTP 409 e-invoice guard when voiding AR invoice backed "
            f"by active GUI, got {ar_void_probe.status_code}: {ar_void_detail!r}"
        )

    # 4. Partial B2B Allowance (G0401: sales=200, tax=10 -> Dr 2204 / Cr 4000 10)
    alw_doc, alw_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/tw/einvoice/allowances",
        create_path=f"{api}/tw/einvoice/documents/{b2b_doc['id']}/allowances",
        payload={
            "allowance_date": date_iso,
            "reason": "TW Demo Volume Rebate",
            "lines": [
                {
                    "original_line_no": 1,
                    "description": "Taiwan CNC Controller Rebate",
                    "qty": "1",
                    "unit_price": "200.000000",
                    "amount": "200.000000",
                    "tax": "10.000000",
                }
            ],
        },
        match=lambda row: row["document_id"] == b2b_doc["id"] and row["status"] == "issued",
        compatible=lambda row: Decimal(row["tax_amount"]) == Decimal("10"),
    )
    g04_resp = await client.get(
        f"{api}/tw/einvoice/allowances/{alw_doc['id']}/xml", headers=headers
    )
    g04_resp.raise_for_status()
    ET.fromstring(g04_resp.text)

    # 5. Standalone B2C Mobile Carrier e-invoice (sales=1000, tax=50, print_mark='N')
    b2c_doc, b2c_created = await _get_or_create(
        client,
        headers,
        list_path=f"{api}/tw/einvoice/documents",
        create_path=f"{api}/tw/einvoice/documents",
        payload={
            "track_id": track["id"],
            "issued_date": date_iso,
            "carrier_type": "mobile_barcode",
            "carrier_id": TW_CARRIER_ID,
            "print_mark": "N",
            "lines": [
                {
                    "description": "Taiwan Retail Adapter",
                    "qty": "1",
                    "unit": "EA",
                    "unit_price": "1050.000000",
                    "amount": "1050.000000",
                }
            ],
        },
        match=lambda row: (
            row["receivables_invoice_id"] is None
            and row["carrier_type"] == "mobile_barcode"
            and row["carrier_id"] == TW_CARRIER_ID
            and row["status"] == "issued"
        ),
        compatible=lambda row: Decimal(row["total_amount"]) == Decimal("1050"),
    )

    changed = (
        p2p_changed
        or stock_adjusted
        or so_progressed
        or ar_created
        or b2b_created
        or alw_created
        or b2c_created
    )
    return ar_void_probe.status_code, b2b_doc, alw_doc, b2c_doc, changed


async def _run_act_4_401_and_bltxt(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    md: _TaiwanMasterdata,
) -> dict[str, Any]:
    decl_resp = await client.get(f"{api}/tw/tax/declarations/{md.cur_roc_ym}", headers=headers)
    decl_resp.raise_for_status()
    summary: dict[str, Any] = decl_resp.json()

    media_resp = await client.get(
        f"{api}/tw/tax/declarations/{md.cur_roc_ym}/media-txt", headers=headers
    )
    media_resp.raise_for_status()
    lines = [rec for rec in media_resp.text.split("\r\n") if rec]
    if not lines:
        raise RuntimeError("demo_taiwan: 401 BLTXT export returned empty payload")
    for idx, rec in enumerate(lines, start=1):
        encoded = rec.encode("ascii")
        if len(encoded) != 81:
            raise RuntimeError(
                f"demo_taiwan: BLTXT record #{idx} length is {len(encoded)} bytes, expected 81"
            )
    if len(lines) != int(summary["media_record_count"]):
        raise RuntimeError(
            f"demo_taiwan: BLTXT line count {len(lines)} != "
            f"media_record_count {summary['media_record_count']}"
        )
    return summary


async def _run_act_5_reports(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api: str,
    md: _TaiwanMasterdata,
) -> tuple[bool, bool, str, str]:
    period_start, _ = roc_bimonth_date_range(md.cur_roc_ym)
    utc_today = _utc_today()
    start = min(period_start, md.demo_date, utc_today).isoformat()
    as_of = max(md.demo_date, utc_today).isoformat()

    eas_bs_resp = await client.get(
        f"{api}/tw/reports/balance-sheet",
        params={"as_of_date": as_of, "standard": "EAS"},
        headers=headers,
    )
    eas_bs_resp.raise_for_status()
    eas_bs: dict[str, Any] = eas_bs_resp.json()

    tifrs_bs_resp = await client.get(
        f"{api}/tw/reports/balance-sheet",
        params={"as_of_date": as_of, "standard": "T_IFRS"},
        headers=headers,
    )
    tifrs_bs_resp.raise_for_status()
    tifrs_bs: dict[str, Any] = tifrs_bs_resp.json()

    if not eas_bs["is_balanced"] or not tifrs_bs["is_balanced"]:
        raise RuntimeError("demo_taiwan: Balance Sheet failed asset == liability + equity check")

    is_resp = await client.get(
        f"{api}/tw/reports/income-statement",
        params={"start_date": start, "end_date": as_of, "standard": "EAS"},
        headers=headers,
    )
    is_resp.raise_for_status()

    gl_resp = await client.get(
        f"{api}/tw/reports/general-ledger",
        params={"start_date": start, "end_date": as_of},
        headers=headers,
    )
    gl_resp.raise_for_status()
    gl_accounts: dict[str, dict[str, Any]] = {
        row["account_code"]: row for row in gl_resp.json()["accounts"]
    }
    in_vat_bal = str(gl_accounts.get("1260", {}).get("closing_balance", "0.000000"))
    out_vat_bal = str(gl_accounts.get("2204", {}).get("closing_balance", "0.000000"))

    for path, params in (
        ("balance-sheet", {"as_of_date": as_of, "standard": "EAS", "format": "csv"}),
        (
            "income-statement",
            {"start_date": start, "end_date": as_of, "standard": "T_IFRS", "format": "csv"},
        ),
        ("general-ledger", {"start_date": start, "end_date": as_of, "format": "csv"}),
    ):
        csv_resp = await client.get(f"{api}/tw/reports/{path}", params=params, headers=headers)
        csv_resp.raise_for_status()
        if not csv_resp.text.startswith("\ufeff"):
            raise RuntimeError(f"demo_taiwan: {path} CSV export missing UTF-8 BOM")

    return bool(eas_bs["is_balanced"]), bool(tifrs_bs["is_balanced"]), in_vat_bal, out_vat_bal


async def run_demo_taiwan(
    client: httpx.AsyncClient | None = None,
    *,
    base_url: str | None = None,
) -> DemoTaiwanResult:
    """Execute the complete Phase 4 Taiwan Localization live walkthrough."""
    _assert_not_blocked_in_production()
    resolved_base_url = _resolve_base_url(base_url)
    api = f"{resolved_base_url}/api/v1"
    admin_email, admin_password = _load_admin_credentials()

    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=15.0)

    try:
        headers, company_id = await _login_http(
            client, resolved_base_url, admin_email, admin_password
        )
        md, masterdata_changed = await _ensure_masterdata(
            client, headers, api, company_id=company_id
        )

        disabled_status, track, act1_changed = await _run_act_1_plugins_and_track(
            client, headers, api, md
        )
        prev_carry_forward, act2_changed = await _run_act_2_prev_period_carry_forward(
            client, headers, api, md
        )
        (
            ar_void_status,
            b2b_doc,
            alw_doc,
            b2c_doc,
            act3_changed,
        ) = await _run_act_3_p2p_and_o2c_tax_einvoice(client, headers, api, md, track)
        decl_summary = await _run_act_4_401_and_bltxt(client, headers, api, md)
        eas_bal, tifrs_bal, in_vat_bal, out_vat_bal = await _run_act_5_reports(
            client, headers, api, md
        )

        return DemoTaiwanResult(
            company_id=company_id,
            prev_roc_year_month=md.prev_roc_ym,
            current_roc_year_month=md.cur_roc_ym,
            plugin_disabled_status=disabled_status,
            ar_void_blocked_status=ar_void_status,
            prev_carry_forward_tax=prev_carry_forward,
            b2b_einvoice_id=str(b2b_doc["id"]),
            b2b_gui_number=str(b2b_doc["gui_number"]),
            allowance_id=str(alw_doc["id"]),
            allowance_no=str(alw_doc["allowance_no"]),
            b2c_einvoice_id=str(b2c_doc["id"]),
            b2c_gui_number=str(b2c_doc["gui_number"]),
            decl_401_previous_offset=str(decl_summary["previous_offset_tax"]),
            decl_401_net_output_tax=str(decl_summary["net_output_tax"]),
            decl_401_net_input_tax=str(decl_summary["net_input_deductible_tax"]),
            decl_401_net_payable=str(decl_summary["net_tax_payable"]),
            media_record_count=int(decl_summary["media_record_count"]),
            eas_is_balanced=eas_bal,
            tifrs_is_balanced=tifrs_bal,
            gl_input_vat_balance=in_vat_bal,
            gl_output_vat_balance=out_vat_bal,
            settled_canonical_in_this_run=(
                masterdata_changed or act1_changed or act2_changed or act3_changed
            ),
        )
    finally:
        if owns_client:
            await client.aclose()


def main() -> int:
    try:
        res = asyncio.run(run_demo_taiwan())
    except httpx.HTTPStatusError as exc:
        print(
            f"HTTP error {exc.response.status_code} on {exc.request.method} "
            f"{exc.request.url}: {exc.response.text}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"Phase 4 Taiwan demo complete ({res.current_roc_year_month}, "
        f"prev={res.prev_roc_year_month}): B2B={res.b2b_gui_number}, "
        f"Allowance={res.allowance_no}, B2C={res.b2c_gui_number}, "
        f"401NetPayable={res.decl_401_net_payable}, "
        f"BLTXT={res.media_record_count}x81B, "
        f"EAS/T-IFRS Balanced={res.eas_is_balanced}/{res.tifrs_is_balanced}, "
        f"VAT(1260/2204)={res.gl_input_vat_balance}/{res.gl_output_vat_balance}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
