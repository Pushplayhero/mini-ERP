"""Service-level integration tests for `platform.i18n` (ADR-022 / Phase 5C)."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import actor_context
from app.core.exceptions import NotFoundError
from app.core.i18n import GlobalTranslatableEntityType, SupportedLocale, TranslatableEntityType
from app.core.tenancy import company_context
from app.modules.masterdata.models import Customer
from app.platform.audit.models import AuditLog
from app.platform.i18n import service as i18n_service
from app.platform.i18n.schemas import (
    EntityTranslationBulkUpsert,
    EntityTranslationUpsertItem,
    GlobalTranslationUpsertItem,
)
from tests._auth_helpers import setup_company_with_admin
from tests.conftest import TEST_ADMIN_ACTOR
from tests.sales._helpers import create_customer


@pytest.mark.asyncio
async def test_entity_translation_upsert_audit_isolation_and_no_orm_mutation(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    co_a = await setup_company_with_admin(client, code="I18NSA")
    co_b = await setup_company_with_admin(client, code="I18NSB")
    cust_a = await create_customer(client, co_a.company_id, "C-I18NA")
    cust_b = await create_customer(client, co_b.company_id, "C-I18NB")

    with actor_context(TEST_ADMIN_ACTOR), company_context(co_a.company_id):
        # Cross-tenant target must fail closed with 404
        with pytest.raises(NotFoundError):
            await i18n_service.upsert_entity_translations(
                db_session,
                EntityTranslationBulkUpsert(
                    items=[
                        EntityTranslationUpsertItem(
                            entity_type=TranslatableEntityType.CUSTOMER,
                            entity_id=cust_b,
                            field_name="name",
                            locale="zh-TW",
                            translated_value="偷窺客戶",
                        )
                    ]
                ),
            )

        # Create then update translation for Company A customer
        created = await i18n_service.upsert_entity_translations(
            db_session,
            EntityTranslationBulkUpsert(
                items=[
                    EntityTranslationUpsertItem(
                        entity_type=TranslatableEntityType.CUSTOMER,
                        entity_id=cust_a,
                        field_name="name",
                        locale="zh-TW",
                        translated_value="艾克米有限公司",
                    )
                ]
            ),
        )
        assert len(created) == 1
        assert created[0].translated_value == "艾克米有限公司"

        updated = await i18n_service.upsert_entity_translations(
            db_session,
            EntityTranslationBulkUpsert(
                items=[
                    EntityTranslationUpsertItem(
                        entity_type=TranslatableEntityType.CUSTOMER,
                        entity_id=cust_a,
                        field_name="name",
                        locale="zh-TW",
                        translated_value="艾克米股份有限公司",
                    )
                ]
            ),
        )
        assert updated[0].id == created[0].id
        assert updated[0].translated_value == "艾克米股份有限公司"

        # Batched resolver returns translated display text without touching Customer ORM row
        resolved = await i18n_service.resolve_entity_translations_unchecked(
            db_session,
            TranslatableEntityType.CUSTOMER,
            [cust_a, uuid.uuid4()],
            field_name="name",
            locale=SupportedLocale.ZH_TW,
        )
        assert resolved == {cust_a: "艾克米股份有限公司"}

        raw_customer = (
            await db_session.execute(select(Customer).where(Customer.id == cust_a))
        ).scalar_one()
        assert raw_customer.name == "C-I18NA customer"

        # `platform.audit` automatically captured CREATE and UPDATE
        audit_rows = (
            (
                await db_session.execute(
                    select(AuditLog).where(
                        AuditLog.company_id == co_a.company_id,
                        AuditLog.entity_type == "entity_translation",
                        AuditLog.entity_id == str(created[0].id),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {r.action for r in audit_rows} == {"CREATE", "UPDATE"}

        # Batch export returns company-scoped rows
        exported = await i18n_service.export_entity_translations_for_batch(
            db_session, co_a.company_id
        )
        assert len(exported) == 1
        assert exported[0]["translated_value"] == "艾克米股份有限公司"

        # Delete translation
        await i18n_service.delete_entity_translation(db_session, created[0].id)
        assert (
            await i18n_service.list_entity_translations(
                db_session, entity_type=TranslatableEntityType.CUSTOMER, entity_id=cust_a
            )
            == []
        )

    # Company B cannot delete or see Company A's rows
    with (
        actor_context(TEST_ADMIN_ACTOR),
        company_context(co_b.company_id),
        pytest.raises(NotFoundError),
    ):
        await i18n_service.delete_entity_translation(db_session, created[0].id)


@pytest.mark.asyncio
async def test_global_translation_lifecycle_and_target_validation(
    db_session: AsyncSession,
) -> None:
    with actor_context(TEST_ADMIN_ACTOR):
        with pytest.raises(NotFoundError):
            await i18n_service.upsert_global_translation(
                db_session,
                GlobalTranslationUpsertItem(
                    entity_type=GlobalTranslatableEntityType.CURRENCY,
                    entity_key="ZZZ",
                    locale="zh-TW",
                    translated_value="不存在幣別",
                ),
            )

        saved = await i18n_service.upsert_global_translation(
            db_session,
            GlobalTranslationUpsertItem(
                entity_type=GlobalTranslatableEntityType.CURRENCY,
                entity_key="twd",
                locale="zh-TW",
                translated_value="新台幣",
            ),
        )
        assert saved.entity_key == "TWD"
        assert saved.translated_value == "新台幣"

        resolved = await i18n_service.resolve_global_translations_unchecked(
            db_session,
            GlobalTranslatableEntityType.CURRENCY,
            ["TWD", "USD"],
            field_name="name",
            locale=SupportedLocale.ZH_TW,
        )
        assert resolved["TWD"] == "新台幣"

        await i18n_service.delete_global_translation(
            db_session,
            GlobalTranslatableEntityType.CURRENCY,
            "TWD",
            "zh-TW",
        )


@pytest.mark.asyncio
async def test_masterdata_delete_purges_orphan_translations_and_schemas_reject_control_chars(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    from pydantic import ValidationError

    co = await setup_company_with_admin(client, code="I18NDEL")
    cust_id = await create_customer(client, co.company_id, "C-DEL")

    # Control characters (NUL, CR/LF on `name`) are rejected at schema boundary
    with pytest.raises(ValidationError):
        EntityTranslationUpsertItem(
            entity_type=TranslatableEntityType.CUSTOMER,
            entity_id=cust_id,
            field_name="name",
            locale="zh-TW",
            translated_value="壞字元\x00名稱",
        )
    with pytest.raises(ValidationError):
        EntityTranslationUpsertItem(
            entity_type=TranslatableEntityType.CUSTOMER,
            entity_id=cust_id,
            field_name="name",
            locale="zh-TW",
            translated_value="不允許換行\n名稱",
        )

    up = await client.put(
        "/api/v1/i18n/translations",
        json={
            "items": [
                {
                    "entity_type": "customer",
                    "entity_id": str(cust_id),
                    "field_name": "name",
                    "locale": "zh-TW",
                    "translated_value": "待刪除客戶",
                }
            ]
        },
        headers=co.headers,
    )
    assert up.status_code == 200

    # Hard-deleting the customer atomically purges its entity_translations
    del_resp = await client.delete(f"/api/v1/customers/{cust_id}", headers=co.headers)
    assert del_resp.status_code == 204

    with actor_context(TEST_ADMIN_ACTOR), company_context(co.company_id):
        remaining = await i18n_service.list_entity_translations(
            db_session,
            entity_type=TranslatableEntityType.CUSTOMER,
            entity_id=cust_id,
        )
        assert remaining == []
