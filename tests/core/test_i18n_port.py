"""Unit tests for `app.core.i18n` and `app.core.i18n_catalog` (ADR-022 / Phase 5C)."""

from __future__ import annotations

import pytest

from app.core.exceptions import DomainValidationError
from app.core.i18n import (
    SupportedLocale,
    current_locale,
    get_catalog_messages,
    locale_context,
    normalize_locale,
    parse_accept_language,
    parse_locale_or_raise,
    parse_raw_names_header,
    resolve_request_locale,
    translate,
)
from app.core.i18n_catalog import CATALOG


def test_catalog_has_100_percent_key_parity_across_locales() -> None:
    en_keys = set(CATALOG["en"].keys())
    zh_keys = set(CATALOG["zh-TW"].keys())
    assert en_keys == zh_keys
    assert len(en_keys) >= 40
    for loc, entries in CATALOG.items():
        for key, template in entries.items():
            assert template.strip(), f"Empty template for {loc}:{key}"


def test_normalize_and_parse_locale() -> None:
    assert normalize_locale("en") == SupportedLocale.EN
    assert normalize_locale("en-US") == SupportedLocale.EN
    assert normalize_locale("en_GB") == SupportedLocale.EN
    assert normalize_locale("zh") == SupportedLocale.ZH_TW
    assert normalize_locale("zh-TW") == SupportedLocale.ZH_TW
    assert normalize_locale("zh_tw") == SupportedLocale.ZH_TW
    assert normalize_locale("zh-Hant") == SupportedLocale.ZH_TW
    assert normalize_locale("zh-Hant-TW") == SupportedLocale.ZH_TW
    assert normalize_locale("fr-FR") is None
    assert normalize_locale("") is None
    assert normalize_locale(None) is None

    assert parse_locale_or_raise("zh_hant_tw") == SupportedLocale.ZH_TW
    with pytest.raises(DomainValidationError) as exc_info:
        parse_locale_or_raise("jp-JP")
    assert exc_info.value.error_code == "error.i18n.unsupported_locale"


def test_accept_language_negotiation_and_bounds() -> None:
    assert parse_accept_language(None) is None
    assert parse_accept_language("") is None
    assert parse_accept_language("fr-FR, de;q=0.8") is None
    assert parse_accept_language("en;q=0.5, zh-TW;q=0.9") == SupportedLocale.ZH_TW
    assert parse_accept_language("zh-TW;q=0.0, en;q=0.3") == SupportedLocale.EN
    assert parse_accept_language("zh-Hant, en-US;q=0.8") == SupportedLocale.ZH_TW
    assert parse_accept_language("en-US;q=invalid, zh-TW;q=0.7") == SupportedLocale.ZH_TW
    assert parse_accept_language("en-US;q=1.5, zh-TW;q=0.7") == SupportedLocale.ZH_TW
    # Oversized header stays bounded and never crashes
    huge = ",".join(["fr"] * 200) + ",zh-TW"
    assert parse_accept_language(huge) is None


def test_resolve_request_locale_precedence() -> None:
    assert (
        resolve_request_locale(
            query_lang="zh-TW",
            accept_language="en",
            user_locale="en",
            company_locale="en",
            default_locale="en",
        )
        == SupportedLocale.ZH_TW
    )
    assert (
        resolve_request_locale(
            query_lang="xx-YY",
            accept_language="zh-TW",
            user_locale="en",
            company_locale="en",
            default_locale="en",
        )
        == SupportedLocale.ZH_TW
    )
    assert (
        resolve_request_locale(
            accept_language="fr-FR",
            user_locale="zh-TW",
            company_locale="en",
            default_locale="en",
        )
        == SupportedLocale.ZH_TW
    )
    assert (
        resolve_request_locale(
            user_locale=None,
            company_locale="zh-TW",
            default_locale="en",
        )
        == SupportedLocale.ZH_TW
    )
    assert resolve_request_locale() == SupportedLocale.EN


def test_locale_context_translate_and_raw_names_header() -> None:
    assert current_locale() == SupportedLocale.EN
    with locale_context("zh-TW"):
        assert current_locale() == SupportedLocale.ZH_TW
        assert "找不到" in translate("error.common.not_found", entity="客戶", entity_id="123")
        assert translate("unknown.missing.key") == "unknown.missing.key"
        # Missing format params fall back safely to the raw template instead of raising KeyError
        assert "{year" in translate("error.ledger.period_not_open")
        zh_msgs = get_catalog_messages()
        assert zh_msgs["entity.customer"] == "客戶"
    assert current_locale() == SupportedLocale.EN

    assert parse_raw_names_header("true") is True
    assert parse_raw_names_header("1") is True
    assert parse_raw_names_header("yes") is True
    assert parse_raw_names_header("false") is False
    assert parse_raw_names_header(None) is False
