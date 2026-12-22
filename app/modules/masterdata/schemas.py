"""masterdata Pydantic v2 DTOs.

Convention enforced throughout: `*Create` / `*Update` schemas never accept
`company_id` — it is always injected server-side from the tenancy context
(see `app.core.tenancy` + `router.py`), so a client can never write into
another company by putting a different id in the request body.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.i18n import parse_locale_or_raise
from app.modules.masterdata.models import AccountType

# Week 8 addition (flagged by the README audit — HANDOFF.md doctrine
# note): `ledger.schemas`/`receivables.schemas` already round-half-even
# every money field they own to NUMERIC(20,6)'s precision at the Pydantic
# layer, but this module's own money fields (`Customer.credit_limit`,
# `Product.list_price`/`standard_cost`) never got the same treatment —
# not a duplicate of those modules' private helpers (this module must
# never import `app.modules.ledger`/`app.modules.receivables`, per the
# import-linter module-independence contract), a same-shaped local one.
# Unlike receivables' `_round_and_reject_zero`, these fields legitimately
# allow zero (`credit_limit == 0` means "no limit"; `list_price`/
# `standard_cost` default to `0`) — quantize only, never reject zero.
_MONEY_QUANTUM = Decimal("0.000001")  # NUMERIC(20, 6)


_RATE_QUANTUM = Decimal("0.0000000001")  # NUMERIC(20, 10)


def _round_half_even_6dp(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_EVEN)


def _round_half_even_10dp(value: Decimal) -> Decimal:
    return value.quantize(_RATE_QUANTUM, rounding=ROUND_HALF_EVEN)


def _normalize_iso_currency(value: str) -> str:
    cleaned = value.strip().upper()
    if len(cleaned) != 3 or not cleaned.isalpha() or not cleaned.isascii():
        raise ValueError(f"currency_code must be a 3-letter ASCII ISO code (got {value!r})")
    return cleaned


# ---------------------------------------------------------------------------
# Company
# ---------------------------------------------------------------------------


class CompanyCreate(BaseModel):
    code: str = Field(max_length=32)
    name: str = Field(max_length=255)
    functional_currency_code: str = Field(min_length=3, max_length=3)
    default_locale: str = Field(default="en", max_length=32)
    is_active: bool = True
    custom_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("functional_currency_code")
    @classmethod
    def _normalize_functional_currency(cls, value: str) -> str:
        return _normalize_iso_currency(value)

    @field_validator("default_locale")
    @classmethod
    def _normalize_default_locale(cls, value: str) -> str:
        return parse_locale_or_raise(value).value


class CompanyUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    default_locale: str | None = Field(default=None, max_length=32)
    is_active: bool | None = None
    custom_data: dict[str, Any] | None = None

    @field_validator("default_locale")
    @classmethod
    def _normalize_default_locale_opt(cls, value: str | None) -> str | None:
        return None if value is None else parse_locale_or_raise(value).value


class CompanyRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    functional_currency_code: str
    default_locale: str
    is_active: bool
    custom_data: dict[str, Any]
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Customer
# ---------------------------------------------------------------------------


class CustomerCreate(BaseModel):
    code: str = Field(max_length=32)
    name: str = Field(max_length=255)
    credit_limit: Decimal = Decimal("0")
    currency_code: str = Field(min_length=3, max_length=3)
    # ADR-008 Decision 1 / R9: additive, bounded (mirrors `standard_cost`'s
    # precedent). Not a snapshot — read live at invoice issue time; see the
    # model docstring for why that is a deliberate exception to the
    # confirm-time-snapshot doctrine.
    payment_terms_days: int = Field(default=30, ge=0, le=365)
    is_active: bool = True
    custom_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("currency_code")
    @classmethod
    def _normalize_customer_currency(cls, value: str) -> str:
        return _normalize_iso_currency(value)

    @field_validator("credit_limit")
    @classmethod
    def _round_credit_limit(cls, value: Decimal) -> Decimal:
        return _round_half_even_6dp(value)


class CustomerUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    credit_limit: Decimal | None = None
    currency_code: str | None = Field(default=None, min_length=3, max_length=3)
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    is_active: bool | None = None
    custom_data: dict[str, Any] | None = None

    @field_validator("currency_code")
    @classmethod
    def _normalize_customer_currency_opt(cls, value: str | None) -> str | None:
        return None if value is None else _normalize_iso_currency(value)

    @field_validator("credit_limit")
    @classmethod
    def _round_credit_limit(cls, value: Decimal | None) -> Decimal | None:
        return None if value is None else _round_half_even_6dp(value)


class CustomerRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    code: str
    name: str
    credit_limit: Decimal
    currency_code: str
    payment_terms_days: int
    is_active: bool
    custom_data: dict[str, Any]
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Supplier (ADR-014)
# ---------------------------------------------------------------------------


class SupplierCreate(BaseModel):
    code: str = Field(max_length=32)
    name: str = Field(max_length=255)
    currency_code: str = Field(min_length=3, max_length=3)
    payment_terms_days: int = Field(default=30, ge=0, le=365)
    is_active: bool = True
    custom_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("currency_code")
    @classmethod
    def _normalize_supplier_currency(cls, value: str) -> str:
        return _normalize_iso_currency(value)


class SupplierUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    currency_code: str | None = Field(default=None, min_length=3, max_length=3)
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    is_active: bool | None = None
    custom_data: dict[str, Any] | None = None

    @field_validator("currency_code")
    @classmethod
    def _normalize_supplier_currency_opt(cls, value: str | None) -> str | None:
        return None if value is None else _normalize_iso_currency(value)


class SupplierRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    code: str
    name: str
    currency_code: str
    payment_terms_days: int
    is_active: bool
    custom_data: dict[str, Any]
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Product
# ---------------------------------------------------------------------------


class ProductCreate(BaseModel):
    sku: str = Field(max_length=64)
    name: str = Field(max_length=255)
    uom_id: uuid.UUID
    # `ge=0` (diff-review fix): a negative list_price is not a real price,
    # and — since Week 4's diff-review fix — `sales.service.confirm_order`
    # writes `product.list_price` straight into a non-override line's
    # `unit_price`/`amount` at confirm time. Without this, a negative price
    # would violate `ck_sales_order_lines_unit_price_nonneg`/
    # `ck_sales_order_lines_amount_nonneg` at `session.flush()` inside
    # `confirm_order`'s uncommitted transaction, and that flush is not
    # wrapped by the router's `IntegrityError` -> 409 translation (see
    # `sales/router.py`'s diff-review fix), so it would otherwise surface
    # as an unhandled 500 instead of a clean 422 rejected up front here.
    list_price: Decimal = Field(default=Decimal("0"), ge=0)
    # ADR-007 Decision 3 / Consensus P3: COGS cost basis, snapshotted into
    # `sales.goods_shipped` at ship time. Additive, defaults to 0.
    # `ge=0` (diff-review fix): a negative cost isn't a real standard cost —
    # left unvalidated, a positive-cost line and a negative-cost line in the
    # same shipment could net `total_cost` to zero and trip the zero-cost
    # skip (`ledger.posting`) even though valued goods genuinely moved.
    # Mirrored by `ck_products_standard_cost_nonneg` at the DB layer
    # (migration 0005) as defense in depth, same belt-and-suspenders pattern
    # `stock_summary.on_hand >= 0` uses.
    standard_cost: Decimal = Field(default=Decimal("0"), ge=0)
    is_active: bool = True
    custom_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("list_price", "standard_cost")
    @classmethod
    def _round_price_fields(cls, value: Decimal) -> Decimal:
        return _round_half_even_6dp(value)


class ProductUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    uom_id: uuid.UUID | None = None
    list_price: Decimal | None = Field(default=None, ge=0)
    standard_cost: Decimal | None = Field(default=None, ge=0)
    is_active: bool | None = None
    custom_data: dict[str, Any] | None = None

    @field_validator("list_price", "standard_cost")
    @classmethod
    def _round_price_fields(cls, value: Decimal | None) -> Decimal | None:
        return None if value is None else _round_half_even_6dp(value)


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    sku: str
    name: str
    uom_id: uuid.UUID
    list_price: Decimal
    standard_cost: Decimal
    is_active: bool
    custom_data: dict[str, Any]
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------


class AccountCreate(BaseModel):
    code: str = Field(max_length=32)
    name: str = Field(max_length=255)
    type: AccountType
    # ADR-008 R5/R11: marks this account as protected from manual journal
    # entries/manual reversal (`ledger.service._reject_control_account_lines`)
    # — on top of, not instead of, the kernel-owned minimum that protects
    # "1100" regardless of this flag. Defaults False; a company sets this
    # explicitly for any additional account it wants the same protection on.
    is_control: bool = False
    is_active: bool = True
    custom_data: dict[str, Any] = Field(default_factory=dict)


class AccountUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    type: AccountType | None = None
    is_control: bool | None = None
    is_active: bool | None = None
    custom_data: dict[str, Any] | None = None


class AccountRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    code: str
    name: str
    type: AccountType
    is_control: bool
    is_active: bool
    custom_data: dict[str, Any]
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# UoM / UoM conversion (global reference data)
# ---------------------------------------------------------------------------


class UomCreate(BaseModel):
    code: str = Field(max_length=16)
    name: str = Field(max_length=64)
    is_active: bool = True


class UomRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    is_active: bool


class UomConversionCreate(BaseModel):
    from_uom_id: uuid.UUID
    to_uom_id: uuid.UUID
    factor: Decimal


class UomConversionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    from_uom_id: uuid.UUID
    to_uom_id: uuid.UUID
    factor: Decimal


# ---------------------------------------------------------------------------
# Currency / exchange rate (global reference data)
# ---------------------------------------------------------------------------


class CurrencyCreate(BaseModel):
    code: str = Field(min_length=3, max_length=3)
    name: str = Field(max_length=64)
    decimal_places: int = 2
    is_active: bool = True


class CurrencyRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    decimal_places: int
    is_active: bool


class ExchangeRateCreate(BaseModel):
    from_currency_code: str = Field(min_length=3, max_length=3)
    to_currency_code: str = Field(min_length=3, max_length=3)
    rate: Decimal = Field(gt=0)
    rate_date: date

    @field_validator("from_currency_code", "to_currency_code")
    @classmethod
    def _normalize_pair_code(cls, value: str) -> str:
        return _normalize_iso_currency(value)

    @field_validator("rate")
    @classmethod
    def _round_and_require_positive_rate(cls, value: Decimal) -> Decimal:
        rounded = _round_half_even_10dp(value)
        if rounded <= 0:
            raise ValueError("rate must be > 0 after rounding to 10 decimal places")
        return rounded


class ExchangeRateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    from_currency_code: str
    to_currency_code: str
    rate: Decimal
    rate_date: date


class ExchangeRateResolveRead(BaseModel):
    """Resolved direct exchange-rate snapshot (`rate_date <= as_of_date`, ADR-021)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    from_currency_code: str
    to_currency_code: str
    rate: Decimal
    rate_date: date


# ---------------------------------------------------------------------------
# Read-only localization / plugin public snapshots (ADR-019)
# ---------------------------------------------------------------------------


class CompanySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: uuid.UUID
    code: str
    name: str
    functional_currency_code: str
    custom_data: dict[str, Any]


class PartnerSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: uuid.UUID
    code: str
    name: str
    currency_code: str
    custom_data: dict[str, Any]


class AccountSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: uuid.UUID
    code: str
    name: str
    type: AccountType
    is_control: bool
    is_active: bool
    custom_data: dict[str, Any]
