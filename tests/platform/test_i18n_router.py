"""HTTP integration tests for `platform.i18n`, transparent reads, and `tw_reports` (ADR-022)."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import actor_context
from app.core.i18n import GlobalTranslatableEntityType
from app.core.tenancy import company_context
from app.modules.masterdata.models import Company
from app.platform.audit.models import AuditLog
from app.platform.i18n import service as i18n_service
from app.platform.i18n.schemas import GlobalTranslationUpsertItem
from tests._auth_helpers import setup_company_with_admin
from tests.conftest import TEST_ADMIN_ACTOR
from tests.ledger._helpers import create_account, create_period
from tests.sales._helpers import create_customer, create_product


@pytest.mark.asyncio
async def test_public_i18n_endpoints_headers_and_localized_errors(client: AsyncClient) -> None:
    r_locales = await client.get("/api/v1/i18n/locales")
    assert r_locales.status_code == 200
    assert r_locales.headers["content-language"] == "en"
    vary_lower = r_locales.headers["vary"].lower()
    assert "accept-language" in vary_lower
    assert "x-raw-names" in vary_lower
    assert {loc["code"] for loc in r_locales.json()["supported_locales"]} == {"en", "zh-TW"}

    r_cat_zh = await client.get("/api/v1/i18n/catalog", headers={"Accept-Language": "zh-TW"})
    assert r_cat_zh.status_code == 200
    assert r_cat_zh.headers["content-language"] == "zh-TW"
    assert r_cat_zh.json()["messages"]["entity.customer"] == "客戶"

    r_bad_cat = await client.get("/api/v1/i18n/catalog", params={"locale": "fr-FR"})
    assert r_bad_cat.status_code == 422
    assert r_bad_cat.json()["error_code"] == "error.i18n.unsupported_locale"

    # Unauthenticated request in zh-TW returns localized 401 with error_code
    r_401 = await client.get("/api/v1/customers", headers={"Accept-Language": "zh-TW"})
    assert r_401.status_code == 401
    assert r_401.headers["content-language"] == "zh-TW"
    assert r_401.json()["error_code"] == "error.auth.not_authenticated"
    assert "尚未驗證身分" in r_401.json()["detail"]


async def _seed_global_zh_tw(db_session: AsyncSession, company_id: uuid.UUID) -> None:
    company_row = (
        await db_session.execute(select(Company).where(Company.id == company_id))
    ).scalar_one()
    company_row.default_locale = "zh-TW"
    await db_session.commit()
    with actor_context(TEST_ADMIN_ACTOR):
        await i18n_service.upsert_global_translation(
            db_session,
            GlobalTranslationUpsertItem(
                entity_type=GlobalTranslatableEntityType.UOM,
                entity_key="EA",
                locale="zh-TW",
                translated_value="個",
            ),
        )
        await i18n_service.upsert_global_translation(
            db_session,
            GlobalTranslationUpsertItem(
                entity_type=GlobalTranslatableEntityType.CURRENCY,
                entity_key="TWD",
                locale="zh-TW",
                translated_value="新台幣",
            ),
        )


@pytest.mark.asyncio
async def test_locale_precedence_transparent_reads_raw_names_and_tw_reports(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    co = await setup_company_with_admin(client, code="I18NHT")
    await _seed_global_zh_tw(db_session, co.company_id)

    cust_id = await create_customer(client, co.company_id, "C-I18N")
    prod_id = await create_product(client, co.company_id, "P-I18N")
    cash_id = await create_account(client, co.company_id, "1000", "Cash", "asset")

    cf_id = (
        await client.post(
            "/api/v1/custom-fields",
            json={
                "entity_type": "customer",
                "field_key": "tier_code",
                "label": "Customer Tier",
                "field_type": "TEXT",
            },
            headers=co.headers,
        )
    ).json()["id"]

    # Upsert zh-TW translations via HTTP API
    up_resp = await client.put(
        "/api/v1/i18n/translations",
        json={
            "items": [
                {
                    "entity_type": "customer",
                    "entity_id": str(cust_id),
                    "field_name": "name",
                    "locale": "zh-TW",
                    "translated_value": "全球買家股份有限公司",
                },
                {
                    "entity_type": "product",
                    "entity_id": str(prod_id),
                    "field_name": "name",
                    "locale": "zh-TW",
                    "translated_value": "智慧感測器",
                },
                {
                    "entity_type": "account",
                    "entity_id": str(cash_id),
                    "field_name": "name",
                    "locale": "zh-TW",
                    "translated_value": "現金及銀行存款",
                },
                {
                    "entity_type": "custom_field_definition",
                    "entity_id": str(cf_id),
                    "field_name": "label",
                    "locale": "zh-TW",
                    "translated_value": "客戶等級",
                },
            ]
        },
        headers=co.headers,
    )
    assert up_resp.status_code == 200, up_resp.text
    assert len(up_resp.json()) == 4

    # Default resolves to company.default_locale (zh-TW)
    r_cust_zh = await client.get(f"/api/v1/customers/{cust_id}", headers=co.headers)
    assert r_cust_zh.status_code == 200
    assert r_cust_zh.headers["content-language"] == "zh-TW"
    assert r_cust_zh.json()["name"] == "全球買家股份有限公司"

    # Product name and global UoM/Currency names are translated transparently
    r_prod_zh = await client.get(f"/api/v1/products/{prod_id}", headers=co.headers)
    assert r_prod_zh.status_code == 200
    assert r_prod_zh.json()["name"] == "智慧感測器"

    r_uoms_zh = await client.get("/api/v1/uom", headers={"Accept-Language": "zh-TW"})
    assert r_uoms_zh.status_code == 200
    assert any(u["code"] == "EA" and u["name"] == "個" for u in r_uoms_zh.json())

    r_ccy_zh = await client.get("/api/v1/currencies", headers={"Accept-Language": "zh-TW"})
    assert r_ccy_zh.status_code == 200
    assert any(c["code"] == "TWD" and c["name"] == "新台幣" for c in r_ccy_zh.json())

    # CustomFieldDefinition label is translated transparently
    r_cf_zh = await client.get(f"/api/v1/custom-fields/{cf_id}", headers=co.headers)
    assert r_cf_zh.status_code == 200
    assert r_cf_zh.json()["label"] == "客戶等級"

    # X-Raw-Names: true bypasses translation override
    r_raw = await client.get(
        f"/api/v1/customers/{cust_id}",
        headers={**co.headers, "X-Raw-Names": "true"},
    )
    assert r_raw.status_code == 200
    assert r_raw.json()["name"] == "C-I18N customer"

    # PATCH /auth/me/locale overrides company default (en > zh-TW)
    r_pref = await client.patch(
        "/auth/me/locale",
        json={"preferred_locale": "en"},
        headers=co.headers,
    )
    assert r_pref.status_code == 200
    assert r_pref.json()["preferred_locale"] == "en"

    # Verify audit event AUTH_UPDATE_LOCALE recorded
    with company_context(co.company_id):
        audit_hit = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.company_id == co.company_id,
                    AuditLog.action == "AUTH_UPDATE_LOCALE",
                )
            )
        ).scalar_one_or_none()
    assert audit_hit is not None

    r_cust_en = await client.get(f"/api/v1/customers/{cust_id}", headers=co.headers)
    assert r_cust_en.headers["content-language"] == "en"
    assert r_cust_en.json()["name"] == "C-I18N customer"

    # ?lang=zh-TW overrides user preferred_locale (en)
    r_404_zh = await client.get(
        f"/api/v1/customers/{uuid.uuid4()}",
        params={"lang": "zh-TW"},
        headers=co.headers,
    )
    assert r_404_zh.status_code == 404
    assert r_404_zh.json()["error_code"] == "error.common.not_found"
    assert "客戶" in r_404_zh.json()["detail"]

    # Whitespace-only preferred_locale fails closed with 422, while null resets to company default
    r_bad_pref = await client.patch(
        "/auth/me/locale",
        json={"preferred_locale": "   "},
        headers=co.headers,
    )
    assert r_bad_pref.status_code == 422
    assert r_bad_pref.json()["error_code"] == "error.i18n.unsupported_locale"

    r_clear_pref = await client.patch(
        "/auth/me/locale",
        json={"preferred_locale": None},
        headers=co.headers,
    )
    assert r_clear_pref.status_code == 200
    assert r_clear_pref.json()["preferred_locale"] is None

    r_back_to_co = await client.get(f"/api/v1/customers/{cust_id}", headers=co.headers)
    assert r_back_to_co.headers["content-language"] == "zh-TW"
    assert r_back_to_co.json()["name"] == "全球買家股份有限公司"


@pytest.mark.asyncio
async def test_tw_reports_i18n_account_names_and_csv_headers(client: AsyncClient) -> None:
    co = await setup_company_with_admin(client, code="I18NRPT")
    cash_id = await create_account(client, co.company_id, "1000", "Cash", "asset")
    eq_id = await create_account(client, co.company_id, "3100", "Capital", "equity")
    await create_period(client, co.company_id, 2026, 1)

    up_resp = await client.put(
        "/api/v1/i18n/translations",
        json={
            "items": [
                {
                    "entity_type": "account",
                    "entity_id": str(cash_id),
                    "field_name": "name",
                    "locale": "zh-TW",
                    "translated_value": "現金及銀行存款",
                }
            ]
        },
        headers=co.headers,
    )
    assert up_resp.status_code == 200, up_resp.text

    assert (
        await client.patch(
            "/api/v1/plugins/tw_reports",
            json={"is_enabled": True},
            headers=co.headers,
        )
    ).status_code == 200
    je = await client.post(
        "/api/v1/journal-entries",
        json={
            "entry_date": "2026-01-15",
            "lines": [
                {
                    "account_id": str(cash_id),
                    "currency_code": "TWD",
                    "txn_debit": "1000",
                    "txn_credit": "0",
                    "debit": "1000",
                    "credit": "0",
                    "exchange_rate": "1",
                    "rate_date": "2026-01-15",
                },
                {
                    "account_id": str(eq_id),
                    "currency_code": "TWD",
                    "txn_debit": "0",
                    "txn_credit": "1000",
                    "debit": "0",
                    "credit": "1000",
                    "exchange_rate": "1",
                    "rate_date": "2026-01-15",
                },
            ],
        },
        headers=co.headers,
    )
    assert je.status_code == 201, je.text

    bs_zh = await client.get(
        "/api/v1/tw/reports/balance-sheet",
        params={"as_of_date": "2026-01-31", "lang": "zh-TW"},
        headers=co.headers,
    )
    assert bs_zh.status_code == 200
    assert bs_zh.json()["locale"] == "zh-TW"
    cash_node = bs_zh.json()["assets"][0]
    assert cash_node["accounts"][0]["account_name"] == "現金及銀行存款"
    assert Decimal(bs_zh.json()["total_assets"]) == Decimal("1000.000000")

    csv_en = await client.get(
        "/api/v1/tw/reports/balance-sheet",
        params={"as_of_date": "2026-01-31", "format": "csv", "lang": "en"},
        headers=co.headers,
    )
    assert csv_en.status_code == 200
    assert "Category,Line Code,Name (ZH),Name (EN),Amount (TWD)" in csv_en.text

    csv_zh = await client.get(
        "/api/v1/tw/reports/balance-sheet",
        params={"as_of_date": "2026-01-31", "format": "csv", "lang": "zh-TW"},
        headers=co.headers,
    )
    assert csv_zh.status_code == 200
    assert "類別,項目代碼,中文項目名稱,英文項目名稱,金額 (TWD)" in csv_zh.text
