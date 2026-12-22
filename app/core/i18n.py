"""Internationalization (i18n) core port — ADR-022 / Phase 5C.

Zero-dependency (no `app.modules.*` / `app.platform.*` / `app.plugins.*` imports)
primitives shared across middleware, business modules, platform modules, plugins,
and CLIs:
- `SupportedLocale` (`en`, `zh-TW`) + BCP-47 normalization & RFC 9110 `Accept-Language`
- `ContextVar` bindings for active request locale and `X-Raw-Names` bypass
- Safe message-catalog formatting (`translate`) backed by `app.core.i18n_catalog`
- Entity & global translation resolver ports (`resolve_entity_translations`,
  `resolve_global_translations`) wired by `app.main` to `app.platform.i18n`
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError
from app.core.i18n_catalog import CATALOG


class SupportedLocale(StrEnum):
    """Canonical BCP-47 locales supported by mini-ERP."""

    EN = "en"
    ZH_TW = "zh-TW"


DEFAULT_LOCALE: SupportedLocale = SupportedLocale.EN
LOCALE_DISPLAY_NAMES: dict[SupportedLocale, str] = {
    SupportedLocale.EN: "English",
    SupportedLocale.ZH_TW: "繁體中文",
}

_MAX_ACCEPT_LANGUAGE_LENGTH = 512
_MAX_ACCEPT_LANGUAGE_ENTRIES = 16


class TranslatableEntityType(StrEnum):
    """Tenant-scoped entities supporting rows in `entity_translations`."""

    CUSTOMER = "customer"
    SUPPLIER = "supplier"
    PRODUCT = "product"
    ACCOUNT = "account"
    CUSTOM_FIELD_DEFINITION = "custom_field_definition"
    BOM = "bom"


ENTITY_TRANSLATABLE_FIELDS: dict[TranslatableEntityType, frozenset[str]] = {
    TranslatableEntityType.CUSTOMER: frozenset({"name"}),
    TranslatableEntityType.SUPPLIER: frozenset({"name"}),
    TranslatableEntityType.PRODUCT: frozenset({"name"}),
    TranslatableEntityType.ACCOUNT: frozenset({"name"}),
    TranslatableEntityType.CUSTOM_FIELD_DEFINITION: frozenset({"label"}),
    TranslatableEntityType.BOM: frozenset({"notes"}),
}


class GlobalTranslatableEntityType(StrEnum):
    """Global reference entities supporting rows in `global_translations`."""

    UOM = "uom"
    CURRENCY = "currency"


GLOBAL_TRANSLATABLE_FIELDS: dict[GlobalTranslatableEntityType, frozenset[str]] = {
    GlobalTranslatableEntityType.UOM: frozenset({"name"}),
    GlobalTranslatableEntityType.CURRENCY: frozenset({"name"}),
}


_current_locale: ContextVar[SupportedLocale] = ContextVar("current_locale", default=DEFAULT_LOCALE)
_raw_names_requested: ContextVar[bool] = ContextVar("raw_names_requested", default=False)


def normalize_locale(raw: str | None) -> SupportedLocale | None:
    """Map common BCP-47 tags to a `SupportedLocale`, or return `None` if unsupported."""
    if raw is None:
        return None
    tag = raw.strip().replace("_", "-").lower()
    if not tag or tag == "*":
        return None
    if tag == "en" or tag.startswith("en-"):
        return SupportedLocale.EN
    if tag in ("zh", "zh-tw", "zh-hant", "zh-hant-tw") or tag.startswith("zh-hant-"):
        return SupportedLocale.ZH_TW
    return None


def parse_locale_or_raise(raw: str) -> SupportedLocale:
    """Strictly parse a locale string into `SupportedLocale` or raise 422."""
    parsed = normalize_locale(raw)
    if parsed is None:
        supported = ", ".join(loc.value for loc in SupportedLocale)
        raise DomainValidationError(
            f"Unsupported locale {raw!r}. Supported locales: {supported}.",
            error_code="error.i18n.unsupported_locale",
            error_params={"locale": raw, "supported": supported},
        )
    return parsed


def parse_accept_language(header: str | None) -> SupportedLocale | None:
    """Negotiate the best supported locale from an RFC 9110 `Accept-Language` header.

    Bounds header length and entry count to prevent abuse from oversized headers.
    Returns `None` when absent or when no advertised tag matches a supported locale.
    """
    if not header:
        return None
    bounded = header[:_MAX_ACCEPT_LANGUAGE_LENGTH]
    candidates: list[tuple[float, int, SupportedLocale]] = []
    for idx, part in enumerate(bounded.split(",")[:_MAX_ACCEPT_LANGUAGE_ENTRIES]):
        segment = part.strip()
        if not segment:
            continue
        tokens = [tok.strip() for tok in segment.split(";")]
        lang_tag = tokens[0]
        q_value = 1.0
        invalid_q = False
        for param in tokens[1:]:
            if param.lower().startswith("q="):
                raw_q = param[2:].strip()
                try:
                    q_value = float(raw_q)
                except ValueError:
                    invalid_q = True
                    break
                if not (0.0 <= q_value <= 1.0):
                    invalid_q = True
                    break
        if invalid_q or q_value <= 0.0:
            continue
        matched = normalize_locale(lang_tag)
        if matched is not None:
            candidates.append((q_value, -idx, matched))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def resolve_request_locale(
    *,
    query_lang: str | None = None,
    accept_language: str | None = None,
    user_locale: str | None = None,
    company_locale: str | None = None,
    default_locale: str | SupportedLocale = DEFAULT_LOCALE,
) -> SupportedLocale:
    """Resolve effective locale using ADR-022 precedence chain.

    Precedence: `?lang=` > `Accept-Language` > `User.preferred_locale` >
    `Company.default_locale` > `settings.default_locale` (`en`).
    """
    for candidate in (
        normalize_locale(query_lang),
        parse_accept_language(accept_language),
        normalize_locale(user_locale),
        normalize_locale(company_locale),
        default_locale
        if isinstance(default_locale, SupportedLocale)
        else normalize_locale(default_locale),
    ):
        if candidate is not None:
            return candidate
    return DEFAULT_LOCALE


def current_locale() -> SupportedLocale:
    """Return the active locale bound to the current async context."""
    return _current_locale.get()


def set_current_locale(locale: SupportedLocale) -> Token[SupportedLocale]:
    """Bind `locale` to the current async context."""
    return _current_locale.set(locale)


def reset_current_locale(token: Token[SupportedLocale]) -> None:
    """Restore previous locale binding from `set_current_locale`."""
    _current_locale.reset(token)


@contextmanager
def locale_context(locale: SupportedLocale | str) -> Iterator[SupportedLocale]:
    """Context manager for binding an explicit locale in tests, CLIs, or tasks."""
    resolved = locale if isinstance(locale, SupportedLocale) else parse_locale_or_raise(locale)
    token = _current_locale.set(resolved)
    try:
        yield resolved
    finally:
        _current_locale.reset(token)


def is_raw_names_requested() -> bool:
    """Return True when the caller asked to bypass masterdata display translation."""
    return _raw_names_requested.get()


def set_raw_names_requested(enabled: bool) -> Token[bool]:
    """Bind `X-Raw-Names` bypass flag to the current async context."""
    return _raw_names_requested.set(enabled)


def reset_raw_names_requested(token: Token[bool]) -> None:
    """Restore previous `X-Raw-Names` binding."""
    _raw_names_requested.reset(token)


def parse_raw_names_header(value: str | None) -> bool:
    """Parse `X-Raw-Names` header truthiness strictly."""
    if value is None:
        return False
    return value.strip().lower() in ("1", "true", "yes")


def get_catalog_messages(locale: SupportedLocale | str | None = None) -> dict[str, str]:
    """Return a copy of the complete message catalog for `locale`."""
    resolved = (
        locale
        if isinstance(locale, SupportedLocale)
        else (normalize_locale(locale) if isinstance(locale, str) else None)
    ) or current_locale()
    base = dict(CATALOG[DEFAULT_LOCALE.value])
    if resolved != DEFAULT_LOCALE:
        base.update(CATALOG.get(resolved.value, {}))
    return base


def translate(
    key: str,
    *,
    locale: SupportedLocale | str | None = None,
    **params: Any,
) -> str:
    """Resolve and safely format a message key using `requested -> en -> key` fallback."""
    resolved = (
        locale
        if isinstance(locale, SupportedLocale)
        else (normalize_locale(locale) if isinstance(locale, str) else None)
    ) or current_locale()
    template = CATALOG.get(resolved.value, {}).get(key) or CATALOG[DEFAULT_LOCALE.value].get(key)
    if template is None:
        return key
    if not params:
        return template
    try:
        return template.format(**params)
    except (KeyError, ValueError, IndexError):
        return template


# ---------------------------------------------------------------------------
# Translation Resolver Ports (composition-root wired by `app.main`)
# ---------------------------------------------------------------------------


class EntityTranslationResolver(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        entity_type: TranslatableEntityType,
        entity_ids: Sequence[uuid.UUID],
        *,
        field_name: str,
        locale: SupportedLocale,
    ) -> dict[uuid.UUID, str]: ...


class GlobalTranslationResolver(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        entity_type: GlobalTranslatableEntityType,
        entity_keys: Sequence[str],
        *,
        field_name: str,
        locale: SupportedLocale,
    ) -> dict[str, str]: ...


class EntityTranslationPurger(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        entity_type: TranslatableEntityType,
        entity_id: uuid.UUID,
    ) -> None: ...


_entity_resolver: EntityTranslationResolver | None = None
_global_resolver: GlobalTranslationResolver | None = None
_entity_purger: EntityTranslationPurger | None = None


def set_entity_translation_resolver(resolver: EntityTranslationResolver | None) -> None:
    """Register or clear the tenant-scoped entity translation resolver."""
    global _entity_resolver
    _entity_resolver = resolver


def set_global_translation_resolver(resolver: GlobalTranslationResolver | None) -> None:
    """Register or clear the global reference translation resolver."""
    global _global_resolver
    _global_resolver = resolver


def set_entity_translation_purger(purger: EntityTranslationPurger | None) -> None:
    """Register or clear the non-committing orphan-translation purger for hard deletes."""
    global _entity_purger
    _entity_purger = purger


async def purge_entity_translations(
    session: AsyncSession,
    entity_type: TranslatableEntityType,
    entity_id: uuid.UUID,
) -> None:
    """Delete any `entity_translations` rows for `(entity_type, entity_id)` in-transaction."""
    if _entity_purger is not None:
        await _entity_purger(session, entity_type, entity_id)


async def resolve_entity_translations(
    session: AsyncSession,
    entity_type: TranslatableEntityType,
    entity_ids: Sequence[uuid.UUID],
    *,
    field_name: str,
    locale: SupportedLocale | None = None,
) -> dict[uuid.UUID, str]:
    """Batch-fetch translated display values for tenant-scoped entities.

    Returns `{}` immediately when `X-Raw-Names` is enabled, `entity_ids` is empty,
    or no resolver is wired (safe default for isolated unit tests).
    """
    if _entity_resolver is None or is_raw_names_requested() or not entity_ids:
        return {}
    unique_ids = list(dict.fromkeys(entity_ids))
    effective_locale = locale or current_locale()
    return await _entity_resolver(
        session,
        entity_type,
        unique_ids,
        field_name=field_name,
        locale=effective_locale,
    )


async def resolve_global_translations(
    session: AsyncSession,
    entity_type: GlobalTranslatableEntityType,
    entity_keys: Sequence[str],
    *,
    field_name: str,
    locale: SupportedLocale | None = None,
) -> dict[str, str]:
    """Batch-fetch translated display values for global reference entities (`uom`, `currency`)."""
    if _global_resolver is None or is_raw_names_requested() or not entity_keys:
        return {}
    unique_keys = list(dict.fromkeys(entity_keys))
    effective_locale = locale or current_locale()
    return await _global_resolver(
        session,
        entity_type,
        unique_keys,
        field_name=field_name,
        locale=effective_locale,
    )
