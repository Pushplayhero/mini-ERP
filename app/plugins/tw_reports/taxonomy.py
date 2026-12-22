"""Dual Taiwan EAS / T-IFRS statement taxonomy & UTF-8 BOM CSV serializers (ADR-019)."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date

from app.plugins.tw_common.validators import sanitize_csv_cell
from app.plugins.tw_reports.models import TaiwanReportStandard
from app.plugins.tw_reports.schemas import (
    BalanceSheetReport,
    GeneralLedgerReport,
    IncomeStatementReport,
    StatementLineNode,
)


@dataclass(frozen=True)
class StatementSlot:
    line_code: str
    name_zh: str
    name_en: str
    section: str
    sort_order: int


_EAS_EXACT: dict[str, StatementSlot] = {
    "1000": StatementSlot("EAS-BS-1100", "現金及約當現金", "Cash & Cash Equivalents", "assets", 10),
    "1100": StatementSlot("EAS-BS-1150", "應收帳款淨額", "Accounts Receivable", "assets", 20),
    "1260": StatementSlot(
        "EAS-BS-1260", "進項稅額(本期所得/營業稅資產)", "Input VAT Receivable", "assets", 30
    ),
    "1300": StatementSlot("EAS-BS-1300", "存貨", "Inventory", "assets", 40),
    "1310": StatementSlot("EAS-BS-1310", "在製品存貨", "Work in Process", "assets", 45),
    "2000": StatementSlot("EAS-BS-2170", "應付帳款", "Accounts Payable", "liabilities", 110),
    "2110": StatementSlot(
        "EAS-BS-2175",
        "暫估應付帳款(未開立發票進貨)",
        "Accrued Purchases (GR/IR)",
        "liabilities",
        120,
    ),
    "2204": StatementSlot("EAS-BS-2204", "銷項稅額", "Output VAT Payable", "liabilities", 130),
    "4000": StatementSlot("EAS-IS-4100", "銷貨收入", "Sales Revenue", "operating_revenue", 210),
    "5000": StatementSlot("EAS-IS-5110", "銷貨成本", "Cost of Goods Sold", "operating_costs", 220),
    "5110": StatementSlot(
        "EAS-IS-5120", "進貨價格差異與調整", "Purchase Price Variance", "operating_costs", 225
    ),
    "7130": StatementSlot(
        "EAS-IS-7130", "已實現外幣兌換利益", "Realized FX Gain", "non_operating", 252
    ),
    "7135": StatementSlot(
        "EAS-IS-7135", "未實現外幣兌換利益", "Unrealized FX Gain", "non_operating", 254
    ),
    "7530": StatementSlot(
        "EAS-IS-7530", "已實現外幣兌換損失", "Realized FX Loss", "non_operating", 262
    ),
    "7535": StatementSlot(
        "EAS-IS-7535", "未實現外幣兌換損失", "Unrealized FX Loss", "non_operating", 264
    ),
}

_T_IFRS_EXACT: dict[str, StatementSlot] = {
    "1000": StatementSlot(
        "TIFRS-BS-1100", "現金及約當現金", "Cash & Cash Equivalents", "assets", 10
    ),
    "1100": StatementSlot(
        "TIFRS-BS-1170", "應收帳款淨額(按攤銷後成本衡量)", "Trade Receivables, Net", "assets", 20
    ),
    "1260": StatementSlot(
        "TIFRS-BS-1260", "本期所得/營業稅進項稅額資產", "Input VAT Asset", "assets", 30
    ),
    "1300": StatementSlot("TIFRS-BS-130X", "存貨", "Inventories", "assets", 40),
    "1310": StatementSlot(
        "TIFRS-BS-131X", "在製品存貨", "Work-in-Progress Inventories", "assets", 45
    ),
    "2000": StatementSlot("TIFRS-BS-2170", "應付帳款", "Trade Payables", "liabilities", 110),
    "2110": StatementSlot(
        "TIFRS-BS-2180",
        "其他應付款(暫估進貨清帳)",
        "Accrued Purchase Payables",
        "liabilities",
        120,
    ),
    "2204": StatementSlot(
        "TIFRS-BS-2204", "銷項稅額(應付營業稅)", "Output VAT Liability", "liabilities", 130
    ),
    "4000": StatementSlot(
        "TIFRS-IS-4000",
        "營業收入(客戶合約收入)",
        "Revenue from Contracts",
        "operating_revenue",
        210,
    ),
    "5000": StatementSlot("TIFRS-IS-5000", "營業成本", "Operating Costs", "operating_costs", 220),
    "5110": StatementSlot(
        "TIFRS-IS-5110", "採購價格差異調整", "Purchase Price Variance", "operating_costs", 225
    ),
    "7130": StatementSlot(
        "TIFRS-IS-7130", "已實現外幣兌換利益", "Realized FX Gain", "non_operating", 252
    ),
    "7135": StatementSlot(
        "TIFRS-IS-7135", "未實現外幣兌換利益", "Unrealized FX Gain", "non_operating", 254
    ),
    "7530": StatementSlot(
        "TIFRS-IS-7530", "已實現外幣兌換損失", "Realized FX Loss", "non_operating", 262
    ),
    "7535": StatementSlot(
        "TIFRS-IS-7535", "未實現外幣兌換損失", "Unrealized FX Loss", "non_operating", 264
    ),
}

_NET_INCOME_SLOT: dict[TaiwanReportStandard, StatementSlot] = {
    TaiwanReportStandard.EAS: StatementSlot(
        "EAS-BS-3353", "本期損益(含累積盈虧)", "Accumulated Net Income", "equity", 195
    ),
    TaiwanReportStandard.T_IFRS: StatementSlot(
        "TIFRS-BS-3350",
        "未分配盈餘及本期淨利(歸屬於業主)",
        "Retained Earnings & Current Net Profit",
        "equity",
        195,
    ),
}


def get_net_income_slot(standard: TaiwanReportStandard) -> StatementSlot:
    return _NET_INCOME_SLOT[standard]


def _fallback_slot(standard: TaiwanReportStandard, code: str, acct_type: str) -> StatementSlot:
    std_prefix = "EAS" if standard == TaiwanReportStandard.EAS else "TIFRS"
    if acct_type == "asset":
        is_noncurrent = code.startswith(("15", "16", "17", "18", "19"))
        return StatementSlot(
            f"{std_prefix}-BS-1600" if is_noncurrent else f"{std_prefix}-BS-1490",
            "非流動資產(不動產廠房及設備等)" if is_noncurrent else "其他流動資產",
            "Non-Current Assets" if is_noncurrent else "Other Current Assets",
            "assets",
            80 if is_noncurrent else 70,
        )
    if acct_type == "liability":
        is_noncurrent = code.startswith(("25", "26", "27", "28", "29"))
        return StatementSlot(
            f"{std_prefix}-BS-2500" if is_noncurrent else f"{std_prefix}-BS-2290",
            "非流動負債" if is_noncurrent else "其他流動負債",
            "Non-Current Liabilities" if is_noncurrent else "Other Current Liabilities",
            "liabilities",
            160 if is_noncurrent else 150,
        )
    if acct_type == "equity":
        zh = (
            "業主權益及保留盈餘"
            if standard == TaiwanReportStandard.EAS
            else "歸屬於母公司業主之權益"
        )
        return StatementSlot(f"{std_prefix}-BS-3100", zh, "Share Capital & Reserves", "equity", 180)

    slot = StatementSlot(
        f"{std_prefix}-IS-6000",
        "營業費用(推銷/管理)",
        "Operating Expenses",
        "operating_expenses",
        240,
    )
    if code.startswith("5"):
        slot = StatementSlot(
            f"{std_prefix}-IS-5900",
            "其他營業成本",
            "Other Operating Costs",
            "operating_costs",
            230,
        )
    elif code.startswith("7") and acct_type in ("revenue", "expense"):
        slot = StatementSlot(
            f"{std_prefix}-IS-7000",
            "營業外收入及支出",
            "Non-Operating Income & Expense",
            "non_operating",
            260,
        )
    elif code.startswith("8") and acct_type == "expense":
        slot = StatementSlot(
            f"{std_prefix}-IS-8000", "所得稅費用", "Income Tax Expense", "income_tax", 280
        )
    elif acct_type == "revenue":
        slot = StatementSlot(
            f"{std_prefix}-IS-4900",
            "其他營業收入",
            "Other Operating Revenue",
            "operating_revenue",
            215,
        )
    return slot


def resolve_default_slot(
    standard: TaiwanReportStandard, account_code: str, account_type: str
) -> StatementSlot:
    """Resolve statutory EAS / T-IFRS statement classification for a chart account."""
    code = account_code.strip()
    exact_map = _EAS_EXACT if standard == TaiwanReportStandard.EAS else _T_IFRS_EXACT
    if code in exact_map:
        return exact_map[code]
    return _fallback_slot(standard, code, account_type.lower())


_BS_PREFIX_RE = re.compile(r"^(?:[A-Z0-9_]+-)?BS-([123])")
_IS_PREFIX_RE = re.compile(r"^(?:[A-Z0-9_]+-)?IS-([45678])")
_BS_DIGIT_MAP: dict[str, str] = {"1": "assets", "2": "liabilities", "3": "equity"}
_IS_DIGIT_MAP: dict[str, str] = {
    "4": "operating_revenue",
    "5": "operating_costs",
    "6": "operating_expenses",
    "7": "non_operating",
    "8": "income_tax",
}
_DEFAULT_TYPE_SECTION: dict[str, str] = {
    "asset": "assets",
    "liability": "liabilities",
    "equity": "equity",
    "revenue": "operating_revenue",
    "expense": "operating_expenses",
}


def infer_section_from_line_code(line_code: str, account_type: str) -> str:
    """Infer statement section using anchored `(EAS|TIFRS)-(BS|IS)-[1-8]` prefix rules."""
    upper = line_code.strip().upper()
    bs_match = _BS_PREFIX_RE.match(upper)
    if bs_match is not None:
        return _BS_DIGIT_MAP[bs_match.group(1)]
    is_match = _IS_PREFIX_RE.match(upper)
    if is_match is not None:
        return _IS_DIGIT_MAP[is_match.group(1)]
    return _DEFAULT_TYPE_SECTION.get(account_type.lower(), "operating_expenses")


def format_roc_date(d: date, *, roc_format: bool = True) -> str:
    if not roc_format or d.year <= 1911:
        return d.isoformat()
    return f"民國{d.year - 1911}年{d.month:02d}月{d.day:02d}日"


def _write_csv_rows(headers: list[str], rows: list[list[object]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])
    return "\ufeff" + buf.getvalue()


def _append_statement_section_rows(
    rows: list[list[object]], section_zh: str, nodes: list[StatementLineNode]
) -> None:
    for node in nodes:
        rows.append(
            [section_zh, node.line_code, node.display_name_zh, node.display_name_en, node.amount]
        )
        for acct in node.accounts:
            rows.append(
                [f"{section_zh}明細", acct.account_code, acct.account_name, "", acct.amount]
            )


def build_balance_sheet_csv(report: BalanceSheetReport) -> str:
    rows: list[list[object]] = []
    _append_statement_section_rows(rows, "資產", report.assets)
    rows.append(["合計", "TOTAL_ASSETS", "資產總計", "Total Assets", report.total_assets])
    _append_statement_section_rows(rows, "負債", report.liabilities)
    rows.append(["合計", "TOTAL_LIAB", "負債總計", "Total Liabilities", report.total_liabilities])
    _append_statement_section_rows(rows, "權益", report.equity)
    rows.append(["合計", "TOTAL_EQUITY", "權益總計", "Total Equity", report.total_equity])
    rows.append(
        [
            "驗證",
            "TOTAL_L_AND_E",
            "負債及權益總計",
            "Total Liabilities & Equity",
            report.total_liabilities_and_equity,
        ]
    )
    ccy = report.currency_code
    headers = (
        ["類別", "項目代碼", "中文項目名稱", "英文項目名稱", f"金額 ({ccy})"]
        if report.locale == "zh-TW"
        else ["Category", "Line Code", "Name (ZH)", "Name (EN)", f"Amount ({ccy})"]
    )
    return _write_csv_rows(headers, rows)


def build_income_statement_csv(report: IncomeStatementReport) -> str:
    rows: list[list[object]] = []
    _append_statement_section_rows(rows, "營業收入", report.operating_revenue)
    rows.append(
        [
            "小計",
            "TOT_REV",
            "營業收入合計",
            "Total Operating Revenue",
            report.total_operating_revenue,
        ]
    )
    _append_statement_section_rows(rows, "營業成本", report.operating_costs)
    rows.append(["小計", "GROSS_PROFIT", "營業毛利(淨損)", "Gross Profit", report.gross_profit])
    _append_statement_section_rows(rows, "營業費用", report.operating_expenses)
    rows.append(
        ["小計", "OP_INCOME", "營業利益(損失)", "Operating Income", report.operating_income]
    )
    _append_statement_section_rows(rows, "營業外損益", report.non_operating)
    rows.append(["小計", "PRE_TAX", "稅前淨利(淨損)", "Pre-Tax Income", report.pre_tax_income])
    _append_statement_section_rows(rows, "所得稅", report.income_tax)
    rows.append(["合計", "NET_INCOME", "本期淨利(淨損)", "Net Income", report.net_income])
    ccy = report.currency_code
    headers = (
        ["類別", "項目代碼", "中文項目名稱", "英文項目名稱", f"金額 ({ccy})"]
        if report.locale == "zh-TW"
        else ["Category", "Line Code", "Name (ZH)", "Name (EN)", f"Amount ({ccy})"]
    )
    return _write_csv_rows(headers, rows)


def build_general_ledger_csv(report: GeneralLedgerReport, *, roc_format: bool = True) -> str:
    rows: list[list[object]] = []
    for acct in report.accounts:
        rows.append(
            [
                acct.account_code,
                acct.account_name,
                acct.account_type,
                report.start_date.isoformat(),
                format_roc_date(report.start_date, roc_format=roc_format),
                "OPENING",
                "期初餘額",
                "0.000000",
                "0.000000",
                acct.opening_balance,
            ]
        )
        for ent in acct.entries:
            rows.append(
                [
                    acct.account_code,
                    acct.account_name,
                    acct.account_type,
                    ent.entry_date.isoformat(),
                    ent.roc_date_label,
                    ent.entry_no,
                    ent.source_type or "",
                    ent.debit,
                    ent.credit,
                    ent.running_balance,
                ]
            )
    headers = (
        [
            "會計科目代碼",
            "會計科目名稱",
            "科目性質",
            "傳票日期",
            "民國日期",
            "傳票編號",
            "來源類型",
            "借方金額",
            "貸方金額",
            "累積餘額",
        ]
        if report.locale == "zh-TW"
        else [
            "Account Code",
            "Account Name",
            "Account Type",
            "Entry Date",
            "ROC Date",
            "Entry No",
            "Source Type",
            "Debit",
            "Credit",
            "Running Balance",
        ]
    )
    return _write_csv_rows(headers, rows)
