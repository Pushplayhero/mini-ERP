"""Domain events and payload schemas published by `tw_einvoice` (ADR-019)."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from pydantic import BaseModel

TW_EINVOICE_ISSUED_EVENT_TYPE = "tw_einvoice.invoice_issued"
TW_EINVOICE_VOIDED_EVENT_TYPE = "tw_einvoice.invoice_voided"
TW_EINVOICE_ALLOWANCE_ISSUED_EVENT_TYPE = "tw_einvoice.allowance_issued"
TW_EINVOICE_ALLOWANCE_VOIDED_EVENT_TYPE = "tw_einvoice.allowance_voided"


class TwEInvoiceIssuedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    receivables_invoice_id: uuid.UUID | None
    gui_number: str
    roc_year_month: str
    issued_date: date
    seller_tax_id: str
    buyer_tax_id: str | None
    buyer_name: str
    tax_type: str
    sales_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal


class TwEInvoiceVoidedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    receivables_invoice_id: uuid.UUID | None
    gui_number: str
    roc_year_month: str
    void_date: date


class TwEInvoiceAllowanceIssuedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    document_id: uuid.UUID
    original_gui_number: str
    allowance_no: str
    roc_year_month: str
    allowance_date: date
    tax_type: str
    buyer_tax_id: str | None
    buyer_name: str
    sales_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal


class TwEInvoiceAllowanceVoidedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    document_id: uuid.UUID
    allowance_no: str
    roc_year_month: str
    void_date: date
