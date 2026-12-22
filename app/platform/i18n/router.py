"""platform.i18n FastAPI routes mounted under `/api/v1/i18n` — ADR-022 / Phase 5C.

- `GET /api/v1/i18n/locales` (`Public`)
- `GET /api/v1/i18n/catalog` (`Public`)
- `GET /api/v1/i18n/global-translations` (`Public`)
- `GET /api/v1/i18n/translations` (`RequiresPermission("platform.i18n.read")`)
- `PUT /api/v1/i18n/translations` (`RequiresPermission("platform.i18n.manage")`)
- `DELETE /api/v1/i18n/translations/{translation_id}` (`RequiresPermission("platform.i18n.manage")`)
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import Public, RequiresPermission
from app.core.db import get_db_session
from app.core.i18n import (
    DEFAULT_LOCALE,
    LOCALE_DISPLAY_NAMES,
    GlobalTranslatableEntityType,
    SupportedLocale,
    TranslatableEntityType,
    current_locale,
    get_catalog_messages,
    parse_locale_or_raise,
)
from app.core.settings import get_settings
from app.platform.i18n import service
from app.platform.i18n.schemas import (
    EntityTranslationBulkUpsert,
    EntityTranslationRead,
    GlobalTranslationRead,
    LocaleInfoRead,
    LocaleListRead,
    MessageCatalogRead,
)

router = APIRouter(prefix="/i18n", tags=["i18n"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.get(
    "/locales",
    response_model=LocaleListRead,
    dependencies=[Depends(Public())],
)
async def list_locales() -> LocaleListRead:
    default_loc = get_settings().default_locale or DEFAULT_LOCALE.value
    return LocaleListRead(
        default_locale=default_loc,
        active_locale=current_locale().value,
        supported_locales=[
            LocaleInfoRead(code=loc.value, display_name=LOCALE_DISPLAY_NAMES[loc])
            for loc in SupportedLocale
        ],
    )


@router.get(
    "/catalog",
    response_model=MessageCatalogRead,
    dependencies=[Depends(Public())],
)
async def get_catalog(
    locale: Annotated[str | None, Query(description="Explicit locale override (en, zh-TW)")] = None,
) -> MessageCatalogRead:
    effective = parse_locale_or_raise(locale) if locale is not None else current_locale()
    return MessageCatalogRead(
        locale=effective.value,
        messages=get_catalog_messages(effective),
    )


@router.get(
    "/global-translations",
    response_model=list[GlobalTranslationRead],
    dependencies=[Depends(Public())],
)
async def list_global_translations(
    session: DbSession,
    entity_type: Annotated[GlobalTranslatableEntityType | None, Query()] = None,
    entity_key: Annotated[str | None, Query(max_length=32)] = None,
    locale: Annotated[str | None, Query(max_length=32)] = None,
) -> list[GlobalTranslationRead]:
    rows = await service.list_global_translations(
        session,
        entity_type=entity_type,
        entity_key=entity_key,
        locale=locale,
    )
    return [GlobalTranslationRead.model_validate(r) for r in rows]


@router.get(
    "/translations",
    response_model=list[EntityTranslationRead],
    dependencies=[Depends(RequiresPermission("platform.i18n.read"))],
)
async def list_entity_translations(
    session: DbSession,
    entity_type: Annotated[TranslatableEntityType | None, Query()] = None,
    entity_id: Annotated[uuid.UUID | None, Query()] = None,
    field_name: Annotated[str | None, Query(max_length=64)] = None,
    locale: Annotated[str | None, Query(max_length=32)] = None,
) -> list[EntityTranslationRead]:
    rows = await service.list_entity_translations(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        field_name=field_name,
        locale=locale,
    )
    return [EntityTranslationRead.model_validate(r) for r in rows]


@router.put(
    "/translations",
    response_model=list[EntityTranslationRead],
    dependencies=[Depends(RequiresPermission("platform.i18n.manage"))],
)
async def upsert_entity_translations(
    payload: EntityTranslationBulkUpsert,
    session: DbSession,
) -> list[EntityTranslationRead]:
    rows = await service.upsert_entity_translations(session, payload)
    return [EntityTranslationRead.model_validate(r) for r in rows]


@router.delete(
    "/translations/{translation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    dependencies=[Depends(RequiresPermission("platform.i18n.manage"))],
)
async def delete_entity_translation(
    translation_id: uuid.UUID,
    session: DbSession,
) -> None:
    await service.delete_entity_translation(session, translation_id)
