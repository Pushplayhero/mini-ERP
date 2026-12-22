"""platform.i18n Pydantic v2 DTOs — ADR-022 / Phase 5C."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.exceptions import DomainValidationError
from app.core.i18n import (
    ENTITY_TRANSLATABLE_FIELDS,
    GLOBAL_TRANSLATABLE_FIELDS,
    GlobalTranslatableEntityType,
    SupportedLocale,
    TranslatableEntityType,
    parse_locale_or_raise,
)


def _validate_clean_translation_text(value: str, *, allow_newlines: bool) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Value must not be empty or whitespace-only.")
    for ch in cleaned:
        code = ord(ch)
        if code == 0x7F or (code < 0x20 and not (allow_newlines and ch in ("\n", "\t"))):
            raise ValueError("Value must not contain control characters.")
    return cleaned


class LocaleInfoRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    display_name: str


class LocaleListRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_locale: str
    active_locale: str
    supported_locales: list[LocaleInfoRead]


class MessageCatalogRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    locale: str
    messages: dict[str, str]


class EntityTranslationUpsertItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_type: TranslatableEntityType
    entity_id: uuid.UUID
    field_name: str = Field(min_length=1, max_length=64)
    locale: str = Field(min_length=1, max_length=32)
    translated_value: str = Field(min_length=1, max_length=500)

    @field_validator("field_name")
    @classmethod
    def _strip_field_name(cls, value: str) -> str:
        return _validate_clean_translation_text(value, allow_newlines=False)

    @field_validator("translated_value")
    @classmethod
    def _strip_translated_value(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value must not be empty or whitespace-only.")
        return cleaned

    @field_validator("locale")
    @classmethod
    def _normalize_locale_value(cls, value: str) -> str:
        return parse_locale_or_raise(value).value

    @model_validator(mode="after")
    def _validate_entity_field_pair(self) -> EntityTranslationUpsertItem:
        allowed = ENTITY_TRANSLATABLE_FIELDS[self.entity_type]
        if self.field_name not in allowed:
            raise DomainValidationError(
                f"Field {self.field_name!r} is not translatable for entity_type "
                f"{self.entity_type.value!r}.",
                error_code="error.i18n.unsupported_entity_field",
                error_params={
                    "entity_type": self.entity_type.value,
                    "field_name": self.field_name,
                },
            )
        self.translated_value = _validate_clean_translation_text(
            self.translated_value,
            allow_newlines=(self.field_name == "notes"),
        )
        return self


class EntityTranslationBulkUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[EntityTranslationUpsertItem] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _reject_duplicates(self) -> EntityTranslationBulkUpsert:
        seen: set[tuple[str, uuid.UUID, str, str]] = set()
        for item in self.items:
            key = (item.entity_type.value, item.entity_id, item.field_name, item.locale)
            if key in seen:
                raise DomainValidationError(
                    f"Duplicate translation key in batch: {key}.",
                    error_code="error.i18n.duplicate_translation_key",
                    error_params={
                        "entity_type": item.entity_type.value,
                        "entity_id": str(item.entity_id),
                        "field_name": item.field_name,
                        "locale": item.locale,
                    },
                )
            seen.add(key)
        return self


class EntityTranslationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    entity_type: str
    entity_id: uuid.UUID
    field_name: str
    locale: str
    translated_value: str
    created_at: datetime
    updated_at: datetime
    created_by: uuid.UUID | None = None
    updated_by: uuid.UUID | None = None


class GlobalTranslationUpsertItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_type: GlobalTranslatableEntityType
    entity_key: str = Field(min_length=1, max_length=32)
    field_name: str = Field(default="name", min_length=1, max_length=32)
    locale: SupportedLocale | str
    translated_value: str = Field(min_length=1, max_length=255)

    @field_validator("entity_key", "field_name", "translated_value")
    @classmethod
    def _strip_nonempty(cls, value: str) -> str:
        return _validate_clean_translation_text(value, allow_newlines=False)

    @field_validator("locale")
    @classmethod
    def _normalize_locale_value(cls, value: SupportedLocale | str) -> str:
        raw = value.value if isinstance(value, SupportedLocale) else value
        return parse_locale_or_raise(raw).value

    @model_validator(mode="after")
    def _validate_global_field(self) -> GlobalTranslationUpsertItem:
        allowed = GLOBAL_TRANSLATABLE_FIELDS[self.entity_type]
        if self.field_name not in allowed:
            raise DomainValidationError(
                f"Field {self.field_name!r} is not translatable for entity_type "
                f"{self.entity_type.value!r}.",
                error_code="error.i18n.unsupported_entity_field",
                error_params={
                    "entity_type": self.entity_type.value,
                    "field_name": self.field_name,
                },
            )
        if self.entity_type == GlobalTranslatableEntityType.CURRENCY:
            self.entity_key = self.entity_key.upper()
        return self


class GlobalTranslationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    entity_type: str
    entity_key: str
    field_name: str
    locale: str
    translated_value: str
    created_at: datetime
    updated_at: datetime
