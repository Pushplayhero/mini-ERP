"""Taiwan tax ID (BAN), GUI number, carrier, ROC period, XML/CSV & TWD VAT helpers (ADR-019)."""

from __future__ import annotations

import calendar
import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

TAIWAN_TZ = timezone(timedelta(hours=8))

_BAN_RE = re.compile(r"^\d{8}$")
_BAN_WEIGHTS: tuple[int, ...] = (1, 2, 1, 2, 1, 2, 4, 1)
_GUI_NUMBER_RE = re.compile(r"^[A-Z]{2}\d{8}$")
_MOBILE_BARCODE_RE = re.compile(r"^/[0-9A-Z.+\-]{7}$")
_CDC_BARCODE_RE = re.compile(r"^[A-Z]{2}\d{14}$")
_LOVE_CODE_RE = re.compile(r"^\d{3,7}$")
_ROC_BIMONTH_RE = re.compile(r"^(\d{3})(02|04|06|08|10|12)$")
_TAX_REG_NO_RE = re.compile(r"^\d{9}$")
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]")
_STRICT_NUMERIC_CSV_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$", re.ASCII)
_DANGEROUS_CSV_PREFIXES = ("=", "+", "-", "@", "|", ";")
_CSV_CONTROL_OR_BREAK_CHARS = ("\t", "\r", "\n", "\v", "\f", "\x85", "\u2028", "\u2029")

_MONEY_QUANTUM = Decimal("0.000001")
_MAX_ABS_MONEY = Decimal("100000000000000")  # 10^14 bound for NUMERIC(20, 6)
_ZERO_DP = Decimal("1")
_ZERO_MONEY = Decimal("0.000000")
_MAX_CUSTOM_DATA_BYTES = 16_384
_MAX_CUSTOM_DATA_KEYS = 64
_MAX_CUSTOM_DATA_DEPTH = 4


def taiwan_today() -> date:
    """Return current calendar date in Taiwan Standard Time (`UTC+8`)."""
    return datetime.now(TAIWAN_TZ).date()


def to_taiwan_datetime(dt: datetime) -> datetime:
    """Convert timezone-aware (or naive-UTC) datetime to Taiwan Standard Time (`UTC+8`)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # noqa: UP017
    return dt.astimezone(TAIWAN_TZ)


def parse_bounded_decimal(
    value: Any,
    *,
    field_name: str,
    quantum: Decimal = _MONEY_QUANTUM,
    rounding: str = ROUND_HALF_EVEN,
    max_abs: Decimal = _MAX_ABS_MONEY,
) -> Decimal:
    """Parse exact `Decimal | int | str` into quantized finite `Decimal` within `NUMERIC(20,6)`."""
    if isinstance(value, bool | float) or not isinstance(value, Decimal | int | str):
        raise ValueError(f"{field_name} must be an exact integer, string, or Decimal")
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > 64:
            raise ValueError(f"{field_name} must be a non-empty numeric string (<= 64 chars)")
        raw: Decimal | int | str = stripped
    else:
        raw = value
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
        if not dec.is_finite():
            raise ValueError(f"{field_name} must be a finite numeric value")
        quantized = dec.quantize(quantum, rounding=rounding)
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} is not a valid decimal number") from exc
    if abs(quantized) >= max_abs:
        raise ValueError(f"{field_name} exceeds maximum precision limit ({max_abs})")
    return quantized


def validate_xml_safe_text(value: str, *, field_name: str) -> str:
    """Reject strings containing illegal XML 1.0 control characters."""
    if _ILLEGAL_XML_CHARS_RE.search(value):
        raise ValueError(f"{field_name} contains illegal control characters")
    return value


def strip_illegal_xml_chars(value: str) -> str:
    """Strip illegal XML 1.0 control characters defensively before XML serialization."""
    return _ILLEGAL_XML_CHARS_RE.sub("", value)


def _check_json_node(node: Any, *, depth: int) -> None:
    if depth > _MAX_CUSTOM_DATA_DEPTH:
        raise ValueError(f"custom_data nesting depth cannot exceed {_MAX_CUSTOM_DATA_DEPTH}")
    if node is None or isinstance(node, bool | int):
        return
    if isinstance(node, float):
        raise ValueError("custom_data cannot contain binary floats; use string or integer")
    if isinstance(node, str):
        validate_xml_safe_text(node, field_name="custom_data")
        return
    if isinstance(node, list):
        if len(node) > _MAX_CUSTOM_DATA_KEYS:
            raise ValueError(f"custom_data array length cannot exceed {_MAX_CUSTOM_DATA_KEYS}")
        for item in node:
            _check_json_node(item, depth=depth + 1)
        return
    if isinstance(node, dict):
        if len(node) > _MAX_CUSTOM_DATA_KEYS:
            raise ValueError(f"custom_data key count cannot exceed {_MAX_CUSTOM_DATA_KEYS}")
        for k, v in node.items():
            if not isinstance(k, str) or not k.strip() or len(k) > 64:
                raise ValueError("custom_data keys must be non-empty strings <= 64 chars")
            validate_xml_safe_text(k, field_name="custom_data key")
            _check_json_node(v, depth=depth + 1)
        return
    raise ValueError(f"Unsupported value type in custom_data: {type(node).__name__}")


def validate_bounded_custom_data(data: dict[str, Any]) -> dict[str, Any]:
    """Validate bounded JSON structure, key limits, and control-char safety for plugin JSONB."""
    _check_json_node(data, depth=0)
    encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if len(encoded) > _MAX_CUSTOM_DATA_BYTES:
        raise ValueError(f"custom_data payload exceeds {_MAX_CUSTOM_DATA_BYTES} bytes")
    return data


def validate_tw_ban(tax_id: str, *, strict_legacy_mod10: bool = False) -> str:
    """Validate an 8-digit Taiwan Business Administration Number (統一編號)."""
    normalized = tax_id.strip()
    if not _BAN_RE.match(normalized):
        raise ValueError(f"Invalid Taiwan tax ID (BAN) {tax_id!r}: must be 8 digits")

    divisor = 10 if strict_legacy_mod10 else 5
    weighted_sum = 0
    for ch, weight in zip(normalized, _BAN_WEIGHTS, strict=True):
        prod = int(ch) * weight
        weighted_sum += (prod // 10) + (prod % 10)

    if weighted_sum % divisor == 0:
        return normalized
    if normalized[6] == "7" and (weighted_sum + 1) % divisor == 0:
        return normalized
    raise ValueError(f"Invalid Taiwan tax ID (BAN) checksum for {normalized!r}")


def validate_tax_registration_no(tax_reg_no: str) -> str:
    """Validate a 9-digit Taiwan VAT tax registration number (稅籍編號)."""
    normalized = tax_reg_no.strip()
    if not _TAX_REG_NO_RE.match(normalized):
        raise ValueError(f"Invalid Taiwan tax registration number {tax_reg_no!r}: must be 9 digits")
    return normalized


def validate_gui_number(gui_number: str) -> str:
    """Validate a standard 10-character Taiwan GUI number (`AB12345678`)."""
    normalized = gui_number.strip().upper()
    if not _GUI_NUMBER_RE.match(normalized):
        raise ValueError(
            f"Invalid Taiwan GUI number {gui_number!r}: expected 2 uppercase letters + 8 digits"
        )
    return normalized


def validate_mobile_barcode(barcode: str) -> str:
    """Validate a Taiwan e-invoice mobile barcode carrier (`/XXXXXXX`)."""
    normalized = barcode.strip().upper()
    if not _MOBILE_BARCODE_RE.match(normalized):
        raise ValueError(
            f"Invalid mobile barcode carrier {barcode!r}: expected '/' followed by 7 [0-9A-Z.+-]"
        )
    return normalized


def validate_cdc_barcode(barcode: str) -> str:
    """Validate a Taiwan Citizen Digital Certificate carrier (`2 letters + 14 digits`)."""
    normalized = barcode.strip().upper()
    if not _CDC_BARCODE_RE.match(normalized):
        raise ValueError(
            f"Invalid Citizen Digital Certificate carrier {barcode!r}: "
            "expected 2 letters + 14 digits"
        )
    return normalized


def validate_love_code(love_code: str) -> str:
    """Validate a Taiwan NPO donation code (愛心碼, 3 to 7 digits)."""
    normalized = love_code.strip()
    if not _LOVE_CODE_RE.match(normalized):
        raise ValueError(f"Invalid donation love code {love_code!r}: expected 3 to 7 digits")
    return normalized


def is_valid_roc_bimonth(roc_ym: str) -> bool:
    """Return True if `roc_ym` matches Taiwan VAT bi-monthly period `YYY02..YYY12`."""
    return bool(_ROC_BIMONTH_RE.match(roc_ym.strip()))


def date_to_roc_bimonth(d: date) -> str:
    """Convert date to Taiwan VAT bi-monthly period (`YYYMM`, e.g. `2026-01-15 -> 11502`)."""
    roc_year = d.year - 1911
    if roc_year <= 0 or roc_year > 999:
        raise ValueError(f"Date year {d.year} out of supported 3-digit ROC range (1912..2910)")
    even_month = d.month if d.month % 2 == 0 else d.month + 1
    return f"{roc_year:03d}{even_month:02d}"


def prev_roc_bimonth(roc_ym: str) -> str | None:
    """Return the exact immediately preceding ROC bi-monthly period (`11502 -> 11412`)."""
    match = _ROC_BIMONTH_RE.match(roc_ym.strip())
    if not match:
        raise ValueError(f"Invalid ROC bi-monthly period {roc_ym!r}: expected YYY02/04/06/08/10/12")
    roc_year = int(match.group(1))
    even_month = int(match.group(2))
    if even_month > 2:
        return f"{roc_year:03d}{even_month - 2:02d}"
    if roc_year <= 1:
        return None
    return f"{roc_year - 1:03d}12"


def roc_bimonth_date_range(roc_ym: str) -> tuple[date, date]:
    """Return inclusive Gregorian `(start_date, end_date)` for an ROC bi-monthly period."""
    match = _ROC_BIMONTH_RE.match(roc_ym.strip())
    if not match:
        raise ValueError(f"Invalid ROC bi-monthly period {roc_ym!r}: expected YYY02/04/06/08/10/12")
    roc_year = int(match.group(1))
    end_month = int(match.group(2))
    gregorian_year = roc_year + 1911
    start_month = end_month - 1
    last_day = calendar.monthrange(gregorian_year, end_month)[1]
    return date(gregorian_year, start_month, 1), date(gregorian_year, end_month, last_day)


def round_twd_integer_money(val: Decimal) -> Decimal:
    """Round a Decimal HALF_UP to whole integer TWD, scaled to `NUMERIC(20, 6)`."""
    rounded_int = val.quantize(_ZERO_DP, rounding=ROUND_HALF_UP)
    return rounded_int.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _format_money(val: Decimal) -> Decimal:
    return val.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def compute_twd_vat_exclusive(sales_amount: Decimal, rate: Decimal = Decimal("0.05")) -> Decimal:
    """Compute Taiwan VAT rounded HALF_UP to whole integer TWD, scaled to NUMERIC(20, 6)."""
    if sales_amount < 0:
        raise ValueError("sales_amount cannot be negative")
    if rate == 0:
        return _ZERO_MONEY
    tax_twd = (sales_amount * rate).quantize(_ZERO_DP, rounding=ROUND_HALF_UP)
    return _format_money(tax_twd)


def split_twd_vat_inclusive(
    gross_amount: Decimal, rate: Decimal = Decimal("0.05")
) -> tuple[Decimal, Decimal]:
    """Split VAT-inclusive gross amount into `(sales_amount, tax_amount)` in whole-integer TWD."""
    if gross_amount < 0:
        raise ValueError("gross_amount cannot be negative")
    gross_int = round_twd_integer_money(gross_amount)
    if rate == 0:
        return gross_int, _ZERO_MONEY
    net_exact = gross_int / (Decimal("1") + rate)
    tax_twd = (net_exact * rate).quantize(_ZERO_DP, rounding=ROUND_HALF_UP)
    tax_money = _format_money(tax_twd)
    sales_money = _format_money(gross_int - tax_money)
    if sales_money < 0:
        sales_money = _ZERO_MONEY
        tax_money = gross_int
    return sales_money, tax_money


def _is_ignorable_csv_edge_char(ch: str) -> bool:
    return ch.isspace() or unicodedata.category(ch) in {"Cf", "Cc", "Zs", "Zl", "Zp"}


def _strip_csv_edge_ignorables(text: str, *, include_quotes: bool = False) -> str:
    start = 0
    end = len(text)
    while start < end and (
        _is_ignorable_csv_edge_char(text[start]) or (include_quotes and text[start] in ('"', "'"))
    ):
        start += 1
    while end > start and _is_ignorable_csv_edge_char(text[end - 1]):
        end -= 1
    return text[start:end]


def sanitize_csv_cell(value: object) -> str:
    """Hardened OWASP CSV formula neutralization preserving signed decimal numbers (`-1800.00`)."""
    text = "" if value is None else str(value)
    if not text:
        return ""
    if (
        text[0] in ("|", ";")
        or unicodedata.category(text[0]) in {"Cf", "Cc"}
        or any(ch in text for ch in _CSV_CONTROL_OR_BREAK_CHARS)
    ):
        return f"'{text}"

    stripped = _strip_csv_edge_ignorables(text)
    if not stripped or (text == stripped and _STRICT_NUMERIC_CSV_RE.fullmatch(stripped)):
        return text

    unquoted = _strip_csv_edge_ignorables(stripped, include_quotes=True)
    if stripped.startswith(_DANGEROUS_CSV_PREFIXES) or unquoted.startswith(_DANGEROUS_CSV_PREFIXES):
        return f"'{text}"
    return text
