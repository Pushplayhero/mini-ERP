"""Pydantic v2 schemas and plugin config for `tw_einvoice` (ADR-019)."""

from __future__ import annotations

import ipaddress
import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.settings import get_settings
from app.plugins.tw_common.validators import (
    is_valid_roc_bimonth,
    parse_bounded_decimal,
    validate_bounded_custom_data,
    validate_cdc_barcode,
    validate_love_code,
    validate_mobile_barcode,
    validate_tw_ban,
    validate_xml_safe_text,
)
from app.plugins.tw_einvoice.models import (
    EInvoiceAllowanceStatus,
    EInvoiceCarrierType,
    EInvoiceDocStatus,
    EInvoiceGatewayMode,
    EInvoiceTaxType,
    EInvoiceTransmissionStatus,
    EInvoiceXmlMessageType,
)

_TRACK_PREFIX_RE = re.compile(r"^[A-Z]{2}$")
_RATE_QUANTUM = Decimal("0.0001")


def _round_money(value: Any, *, field_name: str) -> Decimal:
    return parse_bounded_decimal(value, field_name=field_name)


def _clean_xml_text(value: str, *, field_name: str, allow_empty: bool = False) -> str:
    stripped = value.strip()
    if not allow_empty and not stripped:
        raise ValueError(f"{field_name} cannot be blank")
    return validate_xml_safe_text(stripped, field_name=field_name)


def _validate_gateway_url(raw_url: str) -> str:
    parsed = urlsplit(raw_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("api_endpoint must use http or https scheme")
    if get_settings().is_production_like and scheme != "https":
        raise ValueError("api_endpoint must use https in staging/production")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("api_endpoint must not embed credentials in URL")
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ValueError("api_endpoint host cannot be empty or localhost")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise ValueError("api_endpoint cannot target private, loopback, or link-local IP addresses")
    return raw_url


class TwEInvoicePluginConfig(BaseModel):
    """Per-tenant runtime configuration for `tw_einvoice`."""

    model_config = ConfigDict(extra="forbid")

    strict_legacy_ban_mod10: bool = False
    vat_rate: Decimal = Decimal("0.05")
    ar_invoice_tax_inclusive: bool = True
    auto_transmit_xml: bool = True
    block_ar_void_when_gui_active: bool = True

    @field_validator("vat_rate", mode="before")
    @classmethod
    def _validate_vat_rate(cls, v: Any) -> Decimal:
        dec = parse_bounded_decimal(
            v, field_name="vat_rate", quantum=_RATE_QUANTUM, max_abs=Decimal("1")
        )
        if dec < Decimal("0") or dec > Decimal("0.20"):
            raise ValueError("vat_rate must be between 0 and 0.20")
        return dec


class GatewayConfigUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seller_tax_id: str = Field(min_length=8, max_length=8)
    seller_name: str = Field(min_length=1, max_length=255)
    seller_address: str = Field(default="", max_length=255)
    gateway_mode: EInvoiceGatewayMode = EInvoiceGatewayMode.TURNKEY_OUTBOX
    turnkey_routing_id: str | None = Field(default=None, max_length=64)
    api_endpoint: str | None = Field(default=None, max_length=512)
    api_secret: str | None = Field(default=None, min_length=1, max_length=512)
    clear_api_secret: bool = False

    @field_validator("seller_tax_id")
    @classmethod
    def _normalize_ban(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped.isdigit() or len(stripped) != 8:
            raise ValueError("seller_tax_id must be 8 digits")
        return stripped

    @field_validator("seller_name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        return _clean_xml_text(v, field_name="seller_name")

    @field_validator("seller_address")
    @classmethod
    def _strip_addr(cls, v: str) -> str:
        return _clean_xml_text(v, field_name="seller_address", allow_empty=True)

    @field_validator("turnkey_routing_id")
    @classmethod
    def _clean_routing(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return _clean_xml_text(v, field_name="turnkey_routing_id")

    @field_validator("api_endpoint")
    @classmethod
    def _validate_endpoint(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if not stripped:
            return None
        validate_xml_safe_text(stripped, field_name="api_endpoint")
        return _validate_gateway_url(stripped)

    @model_validator(mode="after")
    def _validate_secret_flags(self) -> GatewayConfigUpsert:
        if self.clear_api_secret and self.api_secret is not None:
            raise ValueError("Cannot set both api_secret and clear_api_secret=True")
        return self


class GatewayConfigRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    seller_tax_id: str
    seller_name: str
    seller_address: str
    gateway_mode: EInvoiceGatewayMode
    turnkey_routing_id: str | None
    api_endpoint: str | None
    has_api_secret: bool
    created_at: datetime
    updated_at: datetime


class EInvoiceTrackCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roc_year_month: str = Field(min_length=5, max_length=5)
    track_prefix: str = Field(min_length=2, max_length=2)
    start_no: int = Field(ge=0, le=99999999)
    end_no: int = Field(ge=0, le=99999999)
    is_active: bool = True

    @field_validator("roc_year_month")
    @classmethod
    def _check_roc_ym(cls, v: str) -> str:
        cleaned = v.strip()
        if not is_valid_roc_bimonth(cleaned):
            raise ValueError("roc_year_month must match YYY02/04/06/08/10/12")
        return cleaned

    @field_validator("track_prefix")
    @classmethod
    def _check_prefix(cls, v: str) -> str:
        cleaned = v.strip().upper()
        if not _TRACK_PREFIX_RE.match(cleaned):
            raise ValueError("track_prefix must be exactly 2 uppercase ASCII letters")
        return cleaned

    @model_validator(mode="after")
    def _check_range(self) -> EInvoiceTrackCreate:
        if self.end_no < self.start_no:
            raise ValueError("end_no must be >= start_no")
        return self


class EInvoiceTrackRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    roc_year_month: str
    track_prefix: str
    start_no: int
    end_no: int
    next_no: int
    remaining_count: int
    last_issued_date: date | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class EInvoiceLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=256)
    qty: Decimal = Field(gt=0)
    unit: str | None = Field(default=None, max_length=16)
    unit_price: Decimal = Field(ge=0)
    amount: Decimal | None = Field(default=None, ge=0)

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        return _clean_xml_text(v, field_name="description")

    @field_validator("unit")
    @classmethod
    def _clean_unit(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return _clean_xml_text(v, field_name="unit")

    @field_validator("qty", "unit_price", mode="before")
    @classmethod
    def _quantize_req(cls, v: Any, info: Any) -> Decimal:
        return _round_money(v, field_name=str(info.field_name))

    @field_validator("amount", mode="before")
    @classmethod
    def _quantize_opt(cls, v: Any, info: Any) -> Decimal | None:
        if v is None:
            return None
        return _round_money(v, field_name=str(info.field_name))


class EInvoiceLineRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_no: int
    description: str
    qty: Decimal
    unit: str | None
    unit_price: Decimal
    amount: Decimal


class EInvoiceIssueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    track_id: uuid.UUID | None = None
    receivables_invoice_id: uuid.UUID | None = None
    issued_date: date | None = None
    buyer_tax_id: str | None = None
    buyer_name: str | None = Field(default=None, max_length=255)
    tax_type: EInvoiceTaxType = EInvoiceTaxType.TAXABLE
    carrier_type: EInvoiceCarrierType | None = None
    carrier_id: str | None = Field(default=None, max_length=64)
    love_code: str | None = Field(default=None, max_length=7)
    print_mark: Literal["Y", "N"] | None = None
    tax_inclusive: bool | None = None
    lines: list[EInvoiceLineIn] = Field(default_factory=list)
    custom_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("buyer_tax_id", "carrier_id", "love_code")
    @classmethod
    def _blank_to_none(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped if stripped else None

    @field_validator("buyer_name")
    @classmethod
    def _clean_buyer_name(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return _clean_xml_text(v, field_name="buyer_name")

    @field_validator("custom_data")
    @classmethod
    def _check_custom_data(cls, v: dict[str, Any]) -> dict[str, Any]:
        return validate_bounded_custom_data(v)

    @model_validator(mode="after")
    def _validate_source_and_carriers(self) -> EInvoiceIssueRequest:
        if self.receivables_invoice_id is None and not self.lines:
            raise ValueError("lines are required when receivables_invoice_id is not provided")
        if self.receivables_invoice_id is not None and self.lines:
            raise ValueError(
                "Do not pass manual lines when issuing directly from receivables_invoice_id"
            )
        if self.buyer_tax_id is not None:
            validate_tw_ban(self.buyer_tax_id)
        if self.carrier_type == EInvoiceCarrierType.MOBILE_BARCODE:
            if not self.carrier_id:
                raise ValueError("carrier_id is required for MOBILE_BARCODE carrier")
            self.carrier_id = validate_mobile_barcode(self.carrier_id)
        elif self.carrier_type == EInvoiceCarrierType.CDC_BARCODE:
            if not self.carrier_id:
                raise ValueError("carrier_id is required for CDC_BARCODE carrier")
            self.carrier_id = validate_cdc_barcode(self.carrier_id)
        elif self.carrier_type == EInvoiceCarrierType.LOVE_CODE:
            if not self.love_code:
                raise ValueError("love_code is required for LOVE_CODE carrier")
            self.love_code = validate_love_code(self.love_code)
        elif self.love_code is not None:
            self.love_code = validate_love_code(self.love_code)
        return self


class EInvoiceVoidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=200)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, v: str) -> str:
        return _clean_xml_text(v, field_name="reason")


class EInvoiceDocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    track_id: uuid.UUID
    receivables_invoice_id: uuid.UUID | None
    gui_number: str
    roc_year_month: str
    issued_date: date
    issued_at: datetime
    seller_tax_id: str
    seller_name: str
    buyer_tax_id: str | None
    buyer_name: str
    tax_type: EInvoiceTaxType
    sales_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    carrier_type: EInvoiceCarrierType
    carrier_id: str | None
    love_code: str | None
    print_mark: str
    random_number: str
    status: EInvoiceDocStatus
    void_reason: str | None
    voided_at: datetime | None
    custom_data: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    lines: list[EInvoiceLineRead]


class EInvoiceAllowanceLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_line_no: int | None = Field(default=None, ge=1)
    description: str = Field(min_length=1, max_length=256)
    qty: Decimal = Field(gt=0)
    unit_price: Decimal = Field(ge=0)
    amount: Decimal = Field(gt=0)
    tax: Decimal | None = Field(default=None, ge=0)

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        return _clean_xml_text(v, field_name="description")

    @field_validator("qty", "unit_price", "amount", mode="before")
    @classmethod
    def _quantize_req(cls, v: Any, info: Any) -> Decimal:
        return _round_money(v, field_name=str(info.field_name))

    @field_validator("tax", mode="before")
    @classmethod
    def _quantize_opt(cls, v: Any, info: Any) -> Decimal | None:
        if v is None:
            return None
        return _round_money(v, field_name=str(info.field_name))


class EInvoiceAllowanceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowance_date: date | None = None
    allowance_type: Literal["1", "2"] = "2"
    reason: str = Field(min_length=1, max_length=200)
    lines: list[EInvoiceAllowanceLineIn] = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, v: str) -> str:
        return _clean_xml_text(v, field_name="reason")


class EInvoiceAllowanceLineRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_no: int
    description: str
    qty: Decimal
    unit_price: Decimal
    amount: Decimal
    tax: Decimal


class EInvoiceAllowanceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    document_id: uuid.UUID
    allowance_no: str
    allowance_date: date
    roc_year_month: str
    allowance_type: str
    tax_type: EInvoiceTaxType
    sales_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    status: EInvoiceAllowanceStatus
    reason: str | None
    void_reason: str | None
    voided_at: datetime | None
    created_at: datetime
    updated_at: datetime
    lines: list[EInvoiceAllowanceLineRead]


class EInvoiceTransmissionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    document_id: uuid.UUID | None
    allowance_id: uuid.UUID | None
    message_type: EInvoiceXmlMessageType
    status: EInvoiceTransmissionStatus
    xml_payload: str
    payload_sha256: str
    gateway_ref: str | None
    error_message: str | None
    transmitted_at: datetime | None
    created_at: datetime
