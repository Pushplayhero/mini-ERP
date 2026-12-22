"""Pydantic v2 DTOs and config schema for `tw_reports` (ADR-019)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.plugins.tw_common.validators import validate_xml_safe_text
from app.plugins.tw_reports.models import TaiwanReportStandard


class TwReportsPluginConfig(BaseModel):
    """Per-tenant runtime configuration for `tw_reports`."""

    model_config = ConfigDict(extra="forbid")

    default_standard: TaiwanReportStandard = TaiwanReportStandard.EAS
    include_zero_balance_lines: bool = False
    roc_year_format: bool = True


class ReportMappingUpsertItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: uuid.UUID
    statement_line_code: str = Field(min_length=1, max_length=64)
    display_name_zh: str = Field(min_length=1, max_length=128)
    sort_order: int = Field(default=100, ge=0, le=9999)

    @field_validator("statement_line_code", "display_name_zh")
    @classmethod
    def _strip_nonempty(cls, v: str) -> str:
        stripped = validate_xml_safe_text(v.strip(), field_name="mapping_field")
        if not stripped:
            raise ValueError("Value cannot be blank")
        return stripped


class ReportMappingBulkUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    standard: TaiwanReportStandard = TaiwanReportStandard.EAS
    items: list[ReportMappingUpsertItem] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _check_unique_accounts(self) -> ReportMappingBulkUpsert:
        seen: set[uuid.UUID] = set()
        for item in self.items:
            if item.account_id in seen:
                raise ValueError(f"Duplicate account_id in mapping batch: {item.account_id}")
            seen.add(item.account_id)
        return self


class ReportMappingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    standard: TaiwanReportStandard
    account_id: uuid.UUID
    statement_line_code: str
    display_name_zh: str
    sort_order: int
    created_at: datetime
    updated_at: datetime


class AccountBreakdownItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_code: str
    account_name: str
    amount: str


class StatementLineNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_code: str
    display_name_zh: str
    display_name_en: str
    section: str
    sort_order: int
    amount: str
    accounts: list[AccountBreakdownItem] = Field(default_factory=list)


class BalanceSheetReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: uuid.UUID
    company_name: str
    standard: TaiwanReportStandard
    as_of_date: date
    roc_date_label: str
    currency_code: str
    locale: str = "en"
    assets: list[StatementLineNode]
    liabilities: list[StatementLineNode]
    equity: list[StatementLineNode]
    total_assets: str
    total_liabilities: str
    total_equity: str
    total_liabilities_and_equity: str
    current_period_net_income: str
    is_balanced: bool


class IncomeStatementReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: uuid.UUID
    company_name: str
    standard: TaiwanReportStandard
    start_date: date
    end_date: date
    roc_period_label: str
    currency_code: str
    locale: str = "en"
    operating_revenue: list[StatementLineNode]
    operating_costs: list[StatementLineNode]
    operating_expenses: list[StatementLineNode]
    non_operating: list[StatementLineNode]
    income_tax: list[StatementLineNode]
    total_operating_revenue: str
    total_operating_costs: str
    gross_profit: str
    total_operating_expenses: str
    operating_income: str
    total_non_operating: str
    pre_tax_income: str
    income_tax_expense: str
    net_income: str


class GeneralLedgerEntryRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: uuid.UUID
    entry_no: str
    entry_date: date
    roc_date_label: str
    source_type: str | None
    reversal_of_id: uuid.UUID | None
    line_no: int
    debit: str
    credit: str
    running_balance: str


class GeneralLedgerAccountReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: uuid.UUID
    account_code: str
    account_name: str
    account_type: str
    opening_balance: str
    closing_balance: str
    entries: list[GeneralLedgerEntryRow]


class GeneralLedgerReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: uuid.UUID
    company_name: str
    start_date: date
    end_date: date
    currency_code: str
    locale: str = "en"
    accounts: list[GeneralLedgerAccountReport]


def fmt_dec(val: Any) -> str:
    return f"{val:.6f}"
