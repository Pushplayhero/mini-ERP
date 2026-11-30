"""Tests for Slice 4: `tw_reports` EAS / T-IFRS Taiwan statements & audit GL CSV (ADR-019)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from tests._auth_helpers import setup_company_with_admin
from tests.ledger._helpers import create_account, create_period


async def _enable_tw_reports(
    client: AsyncClient, headers: dict[str, str], *, config: dict[str, object] | None = None
) -> None:
    payload: dict[str, object] = {"is_enabled": True}
    if config is not None:
        payload["config"] = config
    resp = await client.patch("/api/v1/plugins/tw_reports", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_enabled"] is True


async def _post_je(
    client: AsyncClient,
    headers: dict[str, str],
    entry_date: str,
    lines: list[tuple[uuid.UUID, str, str]],
) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/journal-entries",
        json={
            "entry_date": entry_date,
            "lines": [
                {
                    "account_id": str(acct_id),
                    "currency_code": "TWD",
                    "txn_debit": debit,
                    "txn_credit": credit,
                    "debit": debit,
                    "credit": credit,
                    "exchange_rate": "1",
                    "rate_date": entry_date,
                }
                for acct_id, debit, credit in lines
            ],
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


@pytest.mark.asyncio
async def test_tw_reports_tenant_gating_and_mapping_cross_tenant_isolation(
    client: AsyncClient,
) -> None:
    co_a = await setup_company_with_admin(client, code="RPT1A")
    co_b = await setup_company_with_admin(client, code="RPT1B")

    r_disabled = await client.get(
        "/api/v1/tw/reports/balance-sheet",
        params={"as_of_date": "2025-12-31"},
        headers=co_a.headers,
    )
    assert r_disabled.status_code == 403
    assert "disabled" in r_disabled.json()["detail"]

    await _enable_tw_reports(client, co_a.headers)
    await _enable_tw_reports(client, co_b.headers)

    acct_a = await create_account(client, co_a.company_id, "1000", "Petty Cash", "asset")
    acct_b = await create_account(client, co_b.company_id, "1000", "Tenant B Cash", "asset")

    # Tenant A cannot map Tenant B's account_id
    bad_map = await client.put(
        "/api/v1/tw/reports/mappings",
        json={
            "standard": "EAS",
            "items": [
                {
                    "account_id": str(acct_b),
                    "statement_line_code": "EAS-BS-1100",
                    "display_name_zh": "偷窺科目",
                    "sort_order": 5,
                }
            ],
        },
        headers=co_a.headers,
    )
    assert bad_map.status_code == 422

    ok_map = await client.put(
        "/api/v1/tw/reports/mappings",
        json={
            "standard": "EAS",
            "items": [
                {
                    "account_id": str(acct_a),
                    "statement_line_code": "EAS-BS-1101",
                    "display_name_zh": "零用金及銀行存款",
                    "sort_order": 5,
                }
            ],
        },
        headers=co_a.headers,
    )
    assert ok_map.status_code == 200, ok_map.text
    assert ok_map.json()[0]["display_name_zh"] == "零用金及銀行存款"
    assert (await client.get("/api/v1/tw/reports/mappings", headers=co_b.headers)).json() == []


@pytest.mark.asyncio
async def test_tw_reports_eas_tifrs_statements_tieout_and_gl_csv_safety(
    client: AsyncClient,
) -> None:
    co = await setup_company_with_admin(client, code="RPT2")
    await _enable_tw_reports(client, co.headers)

    for m in (1, 2, 3):
        await create_period(client, co.company_id, 2025, m)

    accts = {
        code: await create_account(client, co.company_id, code, name, acct_type)
        for code, name, acct_type in (
            ("1000", "Cash", "asset"),
            ("1140", "Notes Receivable", "asset"),
            ("1260", "Input VAT", "asset"),
            ("1600", "Machinery", "asset"),
            ("2190", "Other Payables", "liability"),
            ("2204", "Output VAT", "liability"),
            ("3100", "Share Capital", "equity"),
            ("4000", "Sales Revenue", "revenue"),
            ("5000", "Cost of Goods Sold", "expense"),
            ("6100", '=HYPERLINK("http://evil.invalid","BadOpEx")', "expense"),
            ("7100", "Interest Income", "revenue"),
            ("7500", "Interest Expense", "expense"),
            ("8000", "Income Tax Expense", "expense"),
        )
    }

    # Jan 2025: Capital 50000; AR Sale 10000 + 500 Output VAT; COGS 4000 -> Jan NI = +6000
    await _post_je(
        client,
        co.headers,
        "2025-01-10",
        [(accts["1000"], "50000", "0"), (accts["3100"], "0", "50000")],
    )
    await _post_je(
        client,
        co.headers,
        "2025-01-20",
        [
            (accts["1140"], "10500", "0"),
            (accts["4000"], "0", "10000"),
            (accts["2204"], "0", "500"),
        ],
    )
    await _post_je(
        client,
        co.headers,
        "2025-01-25",
        [(accts["5000"], "4000", "0"), (accts["1000"], "0", "4000")],
    )

    # Feb 2025: Equipment + Input VAT 1000; OpEx -1500; Non-op +200; Tax -500 -> Feb NI = -1800
    await _post_je(
        client,
        co.headers,
        "2025-02-05",
        [
            (accts["1600"], "20000", "0"),
            (accts["1260"], "1000", "0"),
            (accts["2190"], "0", "21000"),
        ],
    )
    await _post_je(
        client,
        co.headers,
        "2025-02-15",
        [(accts["6100"], "1500", "0"), (accts["1000"], "0", "1500")],
    )
    await _post_je(
        client,
        co.headers,
        "2025-02-18",
        [(accts["1000"], "300", "0"), (accts["7100"], "0", "300")],
    )
    await _post_je(
        client,
        co.headers,
        "2025-02-19",
        [(accts["7500"], "100", "0"), (accts["1000"], "0", "100")],
    )
    await _post_je(
        client,
        co.headers,
        "2025-02-20",
        [(accts["8000"], "500", "0"), (accts["1000"], "0", "500")],
    )

    # Mar 2025 entry after as_of_date=2025-02-28 (should not pollute Feb 28 statements)
    await _post_je(
        client,
        co.headers,
        "2025-03-05",
        [(accts["1000"], "999", "0"), (accts["4000"], "0", "999")],
    )

    bs_eas = (
        await client.get(
            "/api/v1/tw/reports/balance-sheet",
            params={"as_of_date": "2025-02-28", "standard": "EAS"},
            headers=co.headers,
        )
    ).json()
    bs_tifrs = (
        await client.get(
            "/api/v1/tw/reports/balance-sheet",
            params={"as_of_date": "2025-02-28", "standard": "T_IFRS"},
            headers=co.headers,
        )
    ).json()
    assert bs_eas["is_balanced"] is True
    assert bs_tifrs["is_balanced"] is True
    assert Decimal(bs_eas["total_assets"]) == Decimal("75700.000000")
    assert Decimal(bs_eas["total_liabilities"]) == Decimal("21500.000000")
    assert Decimal(bs_eas["total_equity"]) == Decimal("54200.000000")
    assert bs_eas["total_assets"] == bs_eas["total_liabilities_and_equity"]
    assert Decimal(bs_eas["current_period_net_income"]) == Decimal("4200.000000")
    assert bs_eas["roc_date_label"] == "民國114年02月28日"
    assert any(node["line_code"] == "EAS-BS-3353" for node in bs_eas["equity"])
    assert any(node["line_code"] == "TIFRS-BS-3350" for node in bs_tifrs["equity"])

    # Full-period Income Statement ties to Balance Sheet Net Income (4200)
    is_ytd = (
        await client.get(
            "/api/v1/tw/reports/income-statement",
            params={"start_date": "2025-01-01", "end_date": "2025-02-28", "standard": "EAS"},
            headers=co.headers,
        )
    ).json()
    assert is_ytd["net_income"] == bs_eas["current_period_net_income"]
    assert Decimal(is_ytd["gross_profit"]) == Decimal("6000.000000")

    # Feb-only Income Statement isolates activity in Feb (-1800)
    is_feb = (
        await client.get(
            "/api/v1/tw/reports/income-statement",
            params={"start_date": "2025-02-01", "end_date": "2025-02-28", "standard": "T_IFRS"},
            headers=co.headers,
        )
    ).json()
    assert Decimal(is_feb["total_operating_expenses"]) == Decimal("1500.000000")
    assert Decimal(is_feb["total_non_operating"]) == Decimal("200.000000")
    assert Decimal(is_feb["pre_tax_income"]) == Decimal("-1300.000000")
    assert Decimal(is_feb["income_tax_expense"]) == Decimal("500.000000")
    assert Decimal(is_feb["net_income"]) == Decimal("-1800.000000")

    # General Ledger running balance for Cash (1000) across Feb: 46000 opening -> 44200 closing
    gl_cash = (
        await client.get(
            "/api/v1/tw/reports/general-ledger",
            params={"start_date": "2025-02-01", "end_date": "2025-02-28", "account_code": "1000"},
            headers=co.headers,
        )
    ).json()
    assert len(gl_cash["accounts"]) == 1
    cash_acct = gl_cash["accounts"][0]
    assert Decimal(cash_acct["opening_balance"]) == Decimal("46000.000000")
    assert Decimal(cash_acct["closing_balance"]) == Decimal("44200.000000")
    assert len(cash_acct["entries"]) == 4

    # All 3 CSV endpoints emit UTF-8 BOM, preserve signed negatives, and neutralize formulas
    for path, params in (
        ("/api/v1/tw/reports/balance-sheet", {"as_of_date": "2025-02-28", "format": "csv"}),
        (
            "/api/v1/tw/reports/income-statement",
            {"start_date": "2025-02-01", "end_date": "2025-02-28", "format": "csv"},
        ),
        (
            "/api/v1/tw/reports/general-ledger",
            {"start_date": "2025-02-01", "end_date": "2025-02-28", "format": "csv"},
        ),
    ):
        csv_resp = await client.get(path, params=params, headers=co.headers)
        assert csv_resp.status_code == 200
        assert csv_resp.content.startswith(b"\xef\xbb\xbf")
        if path == "/api/v1/tw/reports/income-statement":
            assert ",-1800.000000" in csv_resp.text
            assert "'-1800" not in csv_resp.text
        if path != "/api/v1/tw/reports/balance-sheet":
            assert "'=HYPERLINK(" in csv_resp.text


@pytest.mark.asyncio
async def test_tw_reports_mapping_domain_validation_and_iso_date_mode(
    client: AsyncClient,
) -> None:
    co = await setup_company_with_admin(client, code="RPT3")
    await _enable_tw_reports(client, co.headers, config={"roc_year_format": False})
    await create_period(client, co.company_id, 2025, 2)

    cash_id = await create_account(client, co.company_id, "1000", "Cash", "asset")
    eq_id = await create_account(client, co.company_id, "3100", "Capital", "equity")
    await _post_je(client, co.headers, "2025-02-10", [(cash_id, "5000", "0"), (eq_id, "0", "5000")])

    # Cross-domain & reserved net-income line codes are rejected (422)
    for bad_code in ("EAS-BS-2170", "EAS-IS-4100", "EAS-BS-3353", "TIFRS-BS-3350"):
        r_bad = await client.put(
            "/api/v1/tw/reports/mappings",
            json={
                "standard": "EAS",
                "items": [
                    {
                        "account_id": str(cash_id),
                        "statement_line_code": bad_code,
                        "display_name_zh": "錯誤分類",
                    }
                ],
            },
            headers=co.headers,
        )
        assert r_bad.status_code == 422

    # Substring 'EQ' inside 'EAS-BS-1600-EQUIP' stays in assets via anchored prefix regex
    r_ok = await client.put(
        "/api/v1/tw/reports/mappings",
        json={
            "standard": "EAS",
            "items": [
                {
                    "account_id": str(cash_id),
                    "statement_line_code": "EAS-BS-1600-EQUIP",
                    "display_name_zh": "設備專戶",
                }
            ],
        },
        headers=co.headers,
    )
    assert r_ok.status_code == 200

    bs = (
        await client.get(
            "/api/v1/tw/reports/balance-sheet",
            params={"as_of_date": "2025-02-28"},
            headers=co.headers,
        )
    ).json()
    assert bs["roc_date_label"] == "2025-02-28"
    assert any(n["line_code"] == "EAS-BS-1600-EQUIP" for n in bs["assets"])
    assert not any(n["line_code"] == "EAS-BS-1600-EQUIP" for n in bs["equity"])
