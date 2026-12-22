"""platform.i18n service layer — ADR-022 / Phase 5C.

Import-linter boundary: depends on `app.core` and `app.modules.masterdata` only.
Uses lightweight SQLAlchemy Core `sa.table()` references to verify existence of
`custom_field_definition` and `bom` targets within the active company.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import TableClause, select
from sqlalchemy import column as sa_column
from sqlalchemy import table as sa_table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import current_actor_or_none, require_permission
from app.core.exceptions import ConflictError, NotFoundError
from app.core.i18n import (
    GlobalTranslatableEntityType,
    SupportedLocale,
    TranslatableEntityType,
    parse_locale_or_raise,
)
from app.core.tenancy import company_context, require_current_company_id
from app.modules.masterdata import service as masterdata_service
from app.platform.i18n.models import EntityTranslation, GlobalTranslation
from app.platform.i18n.schemas import (
    EntityTranslationBulkUpsert,
    GlobalTranslationUpsertItem,
)

# Lightweight Core table references (avoid cross-module ORM imports).
_TENANT_TARGET_TABLES: dict[TranslatableEntityType, TableClause] = {
    TranslatableEntityType.CUSTOMER: sa_table(
        "customers", sa_column("id"), sa_column("company_id")
    ),
    TranslatableEntityType.SUPPLIER: sa_table(
        "suppliers", sa_column("id"), sa_column("company_id")
    ),
    TranslatableEntityType.PRODUCT: sa_table("products", sa_column("id"), sa_column("company_id")),
    TranslatableEntityType.ACCOUNT: sa_table("accounts", sa_column("id"), sa_column("company_id")),
    TranslatableEntityType.CUSTOM_FIELD_DEFINITION: sa_table(
        "custom_field_definitions", sa_column("id"), sa_column("company_id")
    ),
    TranslatableEntityType.BOM: sa_table("boms", sa_column("id"), sa_column("company_id")),
}

_GLOBAL_TARGET_TABLES: dict[GlobalTranslatableEntityType, TableClause] = {
    GlobalTranslatableEntityType.UOM: sa_table("uom", sa_column("code")),
    GlobalTranslatableEntityType.CURRENCY: sa_table("currencies", sa_column("code")),
}


# ---------------------------------------------------------------------------
# Composition-root resolver implementations (registered in `app.main`)
# ---------------------------------------------------------------------------


async def resolve_entity_translations_unchecked(
    session: AsyncSession,
    entity_type: TranslatableEntityType,
    entity_ids: Sequence[uuid.UUID],
    *,
    field_name: str,
    locale: SupportedLocale,
) -> dict[uuid.UUID, str]:
    """Single batched query returning `{entity_id: translated_value}` for the active tenant."""
    company_id = require_current_company_id()
    if not entity_ids:
        return {}
    stmt = select(
        EntityTranslation.entity_id,
        EntityTranslation.translated_value,
    ).where(
        EntityTranslation.company_id == company_id,
        EntityTranslation.entity_type == entity_type.value,
        EntityTranslation.field_name == field_name,
        EntityTranslation.locale == locale.value,
        EntityTranslation.entity_id.in_(entity_ids),
    )
    rows = (await session.execute(stmt)).all()
    return {row.entity_id: row.translated_value for row in rows}


async def resolve_global_translations_unchecked(
    session: AsyncSession,
    entity_type: GlobalTranslatableEntityType,
    entity_keys: Sequence[str],
    *,
    field_name: str,
    locale: SupportedLocale,
) -> dict[str, str]:
    """Single batched query returning `{entity_key: translated_value}` for global ref data."""
    if not entity_keys:
        return {}
    stmt = select(
        GlobalTranslation.entity_key,
        GlobalTranslation.translated_value,
    ).where(
        GlobalTranslation.entity_type == entity_type.value,
        GlobalTranslation.field_name == field_name,
        GlobalTranslation.locale == locale.value,
        GlobalTranslation.entity_key.in_(entity_keys),
    )
    rows = (await session.execute(stmt)).all()
    return {row.entity_key: row.translated_value for row in rows}


# ---------------------------------------------------------------------------
# Target existence guards (prevent cross-tenant probing & orphan rows)
# ---------------------------------------------------------------------------


async def _verify_tenant_targets_exist(
    session: AsyncSession,
    company_id: uuid.UUID,
    items: Sequence[tuple[TranslatableEntityType, uuid.UUID]],
) -> None:
    ids_by_type: dict[TranslatableEntityType, list[uuid.UUID]] = {}
    for entity_type, entity_id in items:
        bucket = ids_by_type.setdefault(entity_type, [])
        if entity_id not in bucket:
            bucket.append(entity_id)

    for entity_type, target_ids in ids_by_type.items():
        tbl = _TENANT_TARGET_TABLES[entity_type]
        found = set(
            (
                await session.execute(
                    select(tbl.c.id).where(
                        tbl.c.company_id == company_id,
                        tbl.c.id.in_(target_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        for target_id in target_ids:
            if target_id not in found:
                raise NotFoundError(entity_type.value, target_id)


async def purge_entity_translations_unchecked(
    session: AsyncSession,
    entity_type: TranslatableEntityType,
    entity_id: uuid.UUID,
) -> None:
    """Delete orphan translations in-transaction when a masterdata record is hard-deleted."""
    company_id = require_current_company_id()
    rows = (
        (
            await session.execute(
                select(EntityTranslation)
                .where(
                    EntityTranslation.company_id == company_id,
                    EntityTranslation.entity_type == entity_type.value,
                    EntityTranslation.entity_id == entity_id,
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        await session.delete(row)


async def _lock_and_verify_global_target_exists(
    session: AsyncSession,
    entity_type: GlobalTranslatableEntityType,
    entity_key: str,
) -> None:
    """Verify target exists and lock parent reference row FOR UPDATE to serialize first inserts."""
    tbl = _GLOBAL_TARGET_TABLES[entity_type]
    found = (
        await session.execute(select(tbl.c.code).where(tbl.c.code == entity_key).with_for_update())
    ).scalar_one_or_none()
    if found is None:
        raise NotFoundError(entity_type.value, entity_key)


# ---------------------------------------------------------------------------
# Tenant-scoped entity translation CRUD (RBAC + audited ORM writes)
# ---------------------------------------------------------------------------


async def list_entity_translations(
    session: AsyncSession,
    *,
    entity_type: TranslatableEntityType | None = None,
    entity_id: uuid.UUID | None = None,
    field_name: str | None = None,
    locale: str | None = None,
) -> Sequence[EntityTranslation]:
    require_permission("platform.i18n.read")
    company_id = require_current_company_id()
    stmt = (
        select(EntityTranslation)
        .where(EntityTranslation.company_id == company_id)
        .order_by(
            EntityTranslation.entity_type,
            EntityTranslation.entity_id,
            EntityTranslation.field_name,
            EntityTranslation.locale,
        )
    )
    if entity_type is not None:
        stmt = stmt.where(EntityTranslation.entity_type == entity_type.value)
    if entity_id is not None:
        stmt = stmt.where(EntityTranslation.entity_id == entity_id)
    if field_name is not None:
        stmt = stmt.where(EntityTranslation.field_name == field_name.strip())
    if locale is not None:
        parsed_locale = parse_locale_or_raise(locale)
        stmt = stmt.where(EntityTranslation.locale == parsed_locale.value)
    return (await session.execute(stmt)).scalars().all()


async def upsert_entity_translations(
    session: AsyncSession,
    payload: EntityTranslationBulkUpsert,
) -> list[EntityTranslation]:
    """Atomically upsert up to 500 tenant-scoped translations under company lock."""
    require_permission("platform.i18n.manage")
    company_id = require_current_company_id()
    actor = current_actor_or_none()
    actor_id = actor.user_id if actor is not None else None

    await masterdata_service.lock_company_unchecked(session, company_id)
    await _verify_tenant_targets_exist(
        session,
        company_id,
        [(item.entity_type, item.entity_id) for item in payload.items],
    )

    entity_types = list({item.entity_type.value for item in payload.items})
    entity_ids = list({item.entity_id for item in payload.items})
    existing_rows = (
        (
            await session.execute(
                select(EntityTranslation)
                .where(
                    EntityTranslation.company_id == company_id,
                    EntityTranslation.entity_type.in_(entity_types),
                    EntityTranslation.entity_id.in_(entity_ids),
                )
                .order_by(EntityTranslation.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    existing_by_key: dict[tuple[str, uuid.UUID, str, str], EntityTranslation] = {
        (r.entity_type, r.entity_id, r.field_name, r.locale): r for r in existing_rows
    }

    result_rows: list[EntityTranslation] = []
    for item in payload.items:
        key = (item.entity_type.value, item.entity_id, item.field_name, item.locale)
        existing = existing_by_key.get(key)
        if existing is not None:
            if existing.translated_value != item.translated_value:
                existing.translated_value = item.translated_value
                existing.updated_by = actor_id
            result_rows.append(existing)
        else:
            row = EntityTranslation(
                company_id=company_id,
                entity_type=item.entity_type.value,
                entity_id=item.entity_id,
                field_name=item.field_name,
                locale=item.locale,
                translated_value=item.translated_value,
                created_by=actor_id,
                updated_by=actor_id,
            )
            session.add(row)
            existing_by_key[key] = row
            result_rows.append(row)

    try:
        await session.flush()
        for row in result_rows:
            await session.refresh(row)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("Entity translation violates uniqueness or FK constraints.") from exc
    return result_rows


async def delete_entity_translation(
    session: AsyncSession,
    translation_id: uuid.UUID,
) -> None:
    require_permission("platform.i18n.manage")
    company_id = require_current_company_id()
    await masterdata_service.lock_company_unchecked(session, company_id)

    row = (
        await session.execute(
            select(EntityTranslation)
            .where(
                EntityTranslation.company_id == company_id,
                EntityTranslation.id == translation_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("entity_translation", translation_id)
    await session.delete(row)
    await session.commit()


# ---------------------------------------------------------------------------
# Global reference data translations (public read, CLI-only write)
# ---------------------------------------------------------------------------


async def list_global_translations(
    session: AsyncSession,
    *,
    entity_type: GlobalTranslatableEntityType | None = None,
    entity_key: str | None = None,
    locale: str | None = None,
) -> Sequence[GlobalTranslation]:
    stmt = select(GlobalTranslation).order_by(
        GlobalTranslation.entity_type,
        GlobalTranslation.entity_key,
        GlobalTranslation.field_name,
        GlobalTranslation.locale,
    )
    if entity_type is not None:
        stmt = stmt.where(GlobalTranslation.entity_type == entity_type.value)
    if entity_key is not None:
        key_val = entity_key.strip()
        if entity_type == GlobalTranslatableEntityType.CURRENCY:
            key_val = key_val.upper()
        stmt = stmt.where(GlobalTranslation.entity_key == key_val)
    if locale is not None:
        parsed_locale = parse_locale_or_raise(locale)
        stmt = stmt.where(GlobalTranslation.locale == parsed_locale.value)
    return (await session.execute(stmt)).scalars().all()


async def upsert_global_translation(
    session: AsyncSession,
    item: GlobalTranslationUpsertItem,
) -> GlobalTranslation:
    require_permission("platform.i18n.global_manage")
    await _lock_and_verify_global_target_exists(session, item.entity_type, item.entity_key)
    locale_str = item.locale.value if isinstance(item.locale, SupportedLocale) else item.locale

    existing = (
        await session.execute(
            select(GlobalTranslation)
            .where(
                GlobalTranslation.entity_type == item.entity_type.value,
                GlobalTranslation.entity_key == item.entity_key,
                GlobalTranslation.field_name == item.field_name,
                GlobalTranslation.locale == locale_str,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.translated_value = item.translated_value
        row = existing
    else:
        row = GlobalTranslation(
            entity_type=item.entity_type.value,
            entity_key=item.entity_key,
            field_name=item.field_name,
            locale=locale_str,
            translated_value=item.translated_value,
        )
        session.add(row)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("Global translation violates uniqueness constraints.") from exc
    await session.refresh(row)
    return row


async def delete_global_translation(
    session: AsyncSession,
    entity_type: GlobalTranslatableEntityType,
    entity_key: str,
    locale: str,
    *,
    field_name: str = "name",
) -> None:
    require_permission("platform.i18n.global_manage")
    parsed_locale = parse_locale_or_raise(locale)
    norm_key = entity_key.strip()
    if entity_type == GlobalTranslatableEntityType.CURRENCY:
        norm_key = norm_key.upper()
    row = (
        await session.execute(
            select(GlobalTranslation)
            .where(
                GlobalTranslation.entity_type == entity_type.value,
                GlobalTranslation.entity_key == norm_key,
                GlobalTranslation.field_name == field_name,
                GlobalTranslation.locale == parsed_locale.value,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(
            "global_translation",
            f"{entity_type.value}:{norm_key}:{field_name}:{parsed_locale.value}",
        )
    await session.delete(row)
    await session.commit()


# ---------------------------------------------------------------------------
# Batch export adapter (ADR-013 / ADR-022)
# ---------------------------------------------------------------------------


async def export_entity_translations_for_batch(
    session: AsyncSession,
    company_id: uuid.UUID,
) -> list[dict[str, Any]]:
    with company_context(company_id):
        rows = (
            (
                await session.execute(
                    select(EntityTranslation)
                    .where(EntityTranslation.company_id == company_id)
                    .order_by(
                        EntityTranslation.entity_type,
                        EntityTranslation.entity_id,
                        EntityTranslation.field_name,
                        EntityTranslation.locale,
                    )
                )
            )
            .scalars()
            .all()
        )
    return [
        {
            "id": str(r.id),
            "entity_type": r.entity_type,
            "entity_id": str(r.entity_id),
            "field_name": r.field_name,
            "locale": r.locale,
            "translated_value": r.translated_value,
            "created_at": r.created_at.isoformat(),
            "updated_at": r.updated_at.isoformat(),
        }
        for r in rows
    ]
