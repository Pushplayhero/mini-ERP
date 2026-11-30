"""Pydantic v2 DTOs and plugin config for `tw_tax` (ADR-019)."""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.plugins.tw_common.validators import (
    is_valid_roc_bimonth,
    parse_bounded_decimal,
    validate_bounded_custom_data,
    validate_gui_number,
    validate_tax_registration_no,
    validate_tw_ban,
    validate_xml_safe_text,
)
from app.plugins.tw_tax.models import (
    TaxDeclarationStatus,
    TaxDirection,
    TaxType,
    TaxVoucherStatus,
)

_INPUT_FORMATS = frozenset({"21", "22", "23", "24", "25", "26", "27", "28", "29"})
_OUTPUT_FORMATS = frozenset({"31", "32", "33", "34", "35", "36"})
_ALLOWANCE_FORMATS = frozenset({"23", "24", "29", "33", "34"})
_KERNEL_CONTROL_ACCOUNT_CODES = frozenset({"1100", "1310", "2000", "2110"})
_PRINTABLE_ASCII_RE = re.compile(r"^[\x20-\x7e]+$")


def _round_money(value: Any, *, field_name: str) -> Decimal:
    return parse_bounded_decimal(value, field_name=field_name)


def _validate_printable_ascii_cert(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > 64:
        raise ValueError("other_cert_no cannot exceed 64 characters")
    if not _PRINTABLE_ASCII_RE.fullmatch(stripped):
        raise ValueError("other_cert_no must contain printable ASCII characters only")
    return stripped


class TwTaxPluginConfig(BaseModel):
    """Per-tenant runtime configuration for `tw_tax`."""

    model_config = ConfigDict(extra="forbid")

    seller_tax_id: str | None = None
    tax_registration_no: str | None = None
    vat_rate: Decimal = Decimal("0.05")
    ar_invoice_tax_inclusive: bool = True
    ap_bill_tax_inclusive: bool = True
    default_input_deduction_code: Literal["1", "2", "3", "4"] = "1"
    auto_post_vat_journal: bool = True
    input_vat_account_code: str = "1260"
    output_vat_account_code: str = "2204"
    revenue_account_code: str = "4000"
    input_vat_offset_account_code: str = "5110"

    @field_validator("seller_tax_id")
    @classmethod
    def _validate_seller_ban(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_tw_ban(v)

    @field_validator("tax_registration_no")
    @classmethod
    def _validate_tax_reg(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_tax_registration_no(v)

    @field_validator("vat_rate", mode="before")
    @classmethod
    def _validate_rate(cls, v: Any) -> Decimal:
        dec = parse_bounded_decimal(
            v,
            field_name="vat_rate",
            quantum=Decimal("0.0001"),
            max_abs=Decimal("1"),
        )
        if dec < Decimal("0") or dec > Decimal("0.20"):
            raise ValueError("vat_rate must be between 0 and 0.20")
        return dec

    @field_validator(
        "input_vat_account_code",
        "output_vat_account_code",
        "revenue_account_code",
        "input_vat_offset_account_code",
    )
    @classmethod
    def _nonempty_noncontrol_code(cls, v: str) -> str:
        stripped = validate_xml_safe_text(v.strip(), field_name="account_code")
        if not stripped:
            raise ValueError("Account code cannot be blank")
        if stripped in _KERNEL_CONTROL_ACCOUNT_CODES:
            raise ValueError(f"Account code {stripped!r} is a protected subledger control account")
        return stripped


class TaxVoucherCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direction: TaxDirection
    voucher_date: date
    format_code: str = Field(min_length=2, max_length=2)
    tax_type: TaxType = TaxType.TAXABLE
    deduction_code: Literal["1", "2", "3", "4"] | None = None
    gui_number: str | None = None
    other_cert_no: str | None = Field(default=None, max_length=64)
    counterparty_tax_id: str | None = None
    counterparty_name: str = Field(min_length=1, max_length=255)
    sales_amount: Decimal = Field(ge=0)
    tax_amount: Decimal | None = Field(default=None, ge=0)
    post_vat_journal: bool = False
    custom_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("sales_amount", mode="before")
    @classmethod
    def _round_sales(cls, v: Any) -> Decimal:
        return _round_money(v, field_name="sales_amount")

    @field_validator("tax_amount", mode="before")
    @classmethod
    def _round_tax(cls, v: Any) -> Decimal | None:
        if v is None:
            return None
        return _round_money(v, field_name="tax_amount")

    @field_validator("gui_number")
    @classmethod
    def _norm_gui(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_gui_number(v)

    @field_validator("other_cert_no")
    @classmethod
    def _norm_other_cert(cls, v: str | None) -> str | None:
        return _validate_printable_ascii_cert(v)

    @field_validator("counterparty_tax_id")
    @classmethod
    def _norm_ban(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_tw_ban(v)

    @field_validator("counterparty_name")
    @classmethod
    def _norm_name(cls, v: str) -> str:
        stripped = validate_xml_safe_text(v.strip(), field_name="counterparty_name")
        if not stripped:
            raise ValueError("counterparty_name cannot be blank")
        return stripped

    @field_validator("custom_data")
    @classmethod
    def _check_custom_data(cls, v: dict[str, Any]) -> dict[str, Any]:
        return validate_bounded_custom_data(v)

    @model_validator(mode="after")
    def _check_direction_rules(self) -> TaxVoucherCreate:
        if self.direction == TaxDirection.INPUT:
            if self.format_code not in _INPUT_FORMATS:
                raise ValueError(f"INPUT voucher format_code must be in {sorted(_INPUT_FORMATS)}")
            if self.deduction_code is None:
                raise ValueError("deduction_code ('1'..'4') is required for INPUT tax vouchers")
        else:
            if self.format_code not in _OUTPUT_FORMATS:
                raise ValueError(f"OUTPUT voucher format_code must be in {sorted(_OUTPUT_FORMATS)}")
            if self.deduction_code is not None:
                raise ValueError("OUTPUT tax vouchers cannot specify deduction_code")
        if self.tax_type != TaxType.TAXABLE and self.tax_amount not in (None, Decimal("0")):
            raise ValueError("Non-taxable vouchers must have tax_amount = 0")
        return self


class TaxVoucherUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deduction_code: Literal["1", "2", "3", "4"] | None = None
    gui_number: str | None = None
    other_cert_no: str | None = Field(default=None, max_length=64)
    counterparty_tax_id: str | None = None

    @field_validator("gui_number")
    @classmethod
    def _norm_gui(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_gui_number(v)

    @field_validator("other_cert_no")
    @classmethod
    def _norm_other_cert(cls, v: str | None) -> str | None:
        return _validate_printable_ascii_cert(v)

    @field_validator("counterparty_tax_id")
    @classmethod
    def _norm_ban(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_tw_ban(v)

    @model_validator(mode="after")
    def _at_least_one(self) -> TaxVoucherUpdate:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        return self


class TaxVoucherVoidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _norm_reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = validate_xml_safe_text(v.strip(), field_name="reason")
        return stripped or None


class TaxVoucherRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    voucher_no: str
    direction: TaxDirection
    roc_year_month: str
    voucher_date: date
    format_code: str
    tax_type: TaxType
    deduction_code: str | None
    gui_number: str | None
    other_cert_no: str | None
    counterparty_tax_id: str | None
    counterparty_name: str
    sales_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    is_allowance: bool
    source_type: str | None
    source_id: uuid.UUID | None
    status: TaxVoucherStatus
    vat_journal_entry_id: uuid.UUID | None
    reclass_seq: int
    voided_at: datetime | None
    custom_data: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class DeclarationFinalizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    previous_offset_tax: Decimal | None = Field(default=None, ge=0)
    seller_tax_id: str | None = None
    tax_registration_no: str | None = None

    @field_validator("previous_offset_tax", mode="before")
    @classmethod
    def _round_prev(cls, v: Any) -> Decimal | None:
        if v is None:
            return None
        return _round_money(v, field_name="previous_offset_tax")

    @field_validator("seller_tax_id")
    @classmethod
    def _norm_ban(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_tw_ban(v)

    @field_validator("tax_registration_no")
    @classmethod
    def _norm_reg(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_tax_registration_no(v)


class Declaration401Summary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roc_year_month: str
    status: TaxDeclarationStatus
    seller_tax_id: str
    tax_registration_no: str
    previous_offset_tax: Decimal
    output_taxable_sales: Decimal
    output_zero_rated_sales: Decimal
    output_exempt_sales: Decimal
    output_allowance_sales: Decimal
    output_tax: Decimal
    output_allowance_tax: Decimal
    input_deductible_goods_amount: Decimal
    input_deductible_assets_amount: Decimal
    input_deductible_allowance_amount: Decimal
    input_deductible_tax: Decimal
    input_allowance_tax: Decimal
    input_nondeductible_amount: Decimal
    input_nondeductible_tax: Decimal
    net_output_tax: Decimal
    net_input_deductible_tax: Decimal
    net_tax_payable: Decimal
    carry_forward_offset_tax: Decimal
    media_record_count: int


class DeclarationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    roc_year_month: str
    status: TaxDeclarationStatus
    seller_tax_id: str
    tax_registration_no: str
    previous_offset_tax: Decimal
    output_taxable_sales: Decimal
    output_zero_rated_sales: Decimal
    output_exempt_sales: Decimal
    output_allowance_sales: Decimal
    output_tax: Decimal
    output_allowance_tax: Decimal
    input_deductible_goods_amount: Decimal
    input_deductible_assets_amount: Decimal
    input_deductible_allowance_amount: Decimal
    input_deductible_tax: Decimal
    input_allowance_tax: Decimal
    net_tax_payable: Decimal
    carry_forward_offset_tax: Decimal
    summary_snapshot: dict[str, Any]
    finalized_at: datetime | None
    created_at: datetime
    updated_at: datetime


def validate_roc_ym_param(roc_year_month: str) -> str:
    cleaned = roc_year_month.strip()
    if not is_valid_roc_bimonth(cleaned):
        raise ValueError("roc_year_month must match YYY02/04/06/08/10/12")
    return cleaned


def is_allowance_format(format_code: str) -> bool:
    return format_code in _ALLOWANCE_FORMATS
