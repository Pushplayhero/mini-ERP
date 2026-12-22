"""Service layer for `tw_reports` EAS / T-IFRS statutory statements (ADR-019).

Import-linter compliant: imports only `app.core.*`,
`app.modules.{masterdata,ledger}.{service,schemas}`,
`app.plugins.tw_common.validators`, and `app.plugins.tw_reports.*`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import current_actor_or_none, require_permission
from app.core.exceptions import ConflictError, DomainValidationError
from app.core.i18n import TranslatableEntityType, current_locale, resolve_entity_translations
from app.core.plugins import resolve_plugin_config_or_raise
from app.core.tenancy import require_current_company_id
from app.modules.ledger import service as ledger_service
from app.modules.ledger.schemas import AccountBalanceRow, GeneralLedgerLineRow
from app.modules.masterdata import service as masterdata_service
from app.plugins.tw_reports.models import TaiwanReportStandard, TwReportAccountMapping
from app.plugins.tw_reports.schemas import (
    AccountBreakdownItem,
    BalanceSheetReport,
    GeneralLedgerAccountReport,
    GeneralLedgerEntryRow,
    GeneralLedgerReport,
    IncomeStatementReport,
    ReportMappingBulkUpsert,
    StatementLineNode,
    TwReportsPluginConfig,
    fmt_dec,
)
from app.plugins.tw_reports.taxonomy import (
    StatementSlot,
    format_roc_date,
    get_net_income_slot,
    infer_section_from_line_code,
    resolve_default_slot,
)

PLUGIN_NAME = "tw_reports"
_ZERO = Decimal("0.000000")
_RESERVED_NET_INCOME_CODES = frozenset({"EAS-BS-3353", "TIFRS-BS-3350"})
_ALLOWED_SECTIONS_BY_ACCOUNT_TYPE: dict[str, frozenset[str]] = {
    "asset": frozenset({"assets"}),
    "liability": frozenset({"liabilities"}),
    "equity": frozenset({"equity"}),
    "revenue": frozenset({"operating_revenue", "non_operating"}),
    "expense": frozenset({"operating_costs", "operating_expenses", "non_operating", "income_tax"}),
}


async def list_mappings(
    session: AsyncSession, *, standard: TaiwanReportStandard | None = None
) -> Sequence[TwReportAccountMapping]:
    require_permission("tw_reports.report.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwReportsPluginConfig)
    stmt = select(TwReportAccountMapping).order_by(
        TwReportAccountMapping.standard,
        TwReportAccountMapping.sort_order,
        TwReportAccountMapping.statement_line_code,
    )
    if standard is not None:
        stmt = stmt.where(TwReportAccountMapping.standard == standard)
    return (await session.execute(stmt)).scalars().all()


async def upsert_mappings(
    session: AsyncSession, data: ReportMappingBulkUpsert
) -> list[TwReportAccountMapping]:
    require_permission("tw_reports.mapping.manage")
    company_id = require_current_company_id()
    actor = current_actor_or_none()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwReportsPluginConfig)
    await masterdata_service.lock_company_unchecked(session, company_id)

    snapshots = await masterdata_service.list_account_snapshots_unchecked(session)
    acct_by_id = {acc.id: acc for acc in snapshots}
    for item in data.items:
        acct = acct_by_id.get(item.account_id)
        if acct is None:
            raise DomainValidationError(
                f"Account {item.account_id} does not belong to active company"
            )
        if item.statement_line_code.upper() in _RESERVED_NET_INCOME_CODES:
            raise DomainValidationError(
                f"statement_line_code {item.statement_line_code!r} is reserved for synthetic "
                "period net income"
            )
        inferred_sec = infer_section_from_line_code(item.statement_line_code, acct.type)
        allowed_secs = _ALLOWED_SECTIONS_BY_ACCOUNT_TYPE.get(acct.type.lower(), frozenset())
        if inferred_sec not in allowed_secs:
            raise DomainValidationError(
                f"statement_line_code {item.statement_line_code!r} (section {inferred_sec!r}) "
                f"is incompatible with {acct.type!r} account {acct.code!r}"
            )

    existing_rows = (
        (
            await session.execute(
                select(TwReportAccountMapping)
                .where(
                    TwReportAccountMapping.standard == data.standard,
                    TwReportAccountMapping.account_id.in_([i.account_id for i in data.items]),
                )
                .order_by(TwReportAccountMapping.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    by_acct = {row.account_id: row for row in existing_rows}

    saved: list[TwReportAccountMapping] = []
    for item in data.items:
        existing = by_acct.get(item.account_id)
        if existing is None:
            row = TwReportAccountMapping(
                company_id=company_id,
                standard=data.standard,
                account_id=item.account_id,
                statement_line_code=item.statement_line_code,
                display_name_zh=item.display_name_zh,
                sort_order=item.sort_order,
                created_by=actor.user_id if actor else None,
                updated_by=actor.user_id if actor else None,
            )
            session.add(row)
            saved.append(row)
        else:
            existing.statement_line_code = item.statement_line_code
            existing.display_name_zh = item.display_name_zh
            existing.sort_order = item.sort_order
            existing.updated_by = actor.user_id if actor else None
            saved.append(existing)

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("Concurrent report account mapping update conflict") from exc
    for row in saved:
        await session.refresh(row)
    return sorted(saved, key=lambda r: (r.sort_order, r.statement_line_code))


async def _load_custom_slots(
    session: AsyncSession, standard: TaiwanReportStandard
) -> dict[uuid.UUID, StatementSlot]:
    rows = (
        (
            await session.execute(
                select(TwReportAccountMapping).where(TwReportAccountMapping.standard == standard)
            )
        )
        .scalars()
        .all()
    )
    return {
        row.account_id: StatementSlot(
            line_code=row.statement_line_code,
            name_zh=row.display_name_zh,
            name_en=row.statement_line_code,
            section="",
            sort_order=row.sort_order,
        )
        for row in rows
    }


def _resolve_account_slot(
    standard: TaiwanReportStandard,
    row: AccountBalanceRow,
    overrides: dict[uuid.UUID, StatementSlot],
) -> StatementSlot:
    base = resolve_default_slot(standard, row.account_code, row.account_type)
    override = overrides.get(row.account_id)
    if override is None or override.line_code.upper() in _RESERVED_NET_INCOME_CODES:
        return base
    inferred = infer_section_from_line_code(override.line_code, row.account_type)
    allowed = _ALLOWED_SECTIONS_BY_ACCOUNT_TYPE.get(row.account_type.lower(), frozenset())
    section = inferred if inferred in allowed else base.section
    name_en = base.name_en if override.line_code == base.line_code else override.line_code
    return StatementSlot(
        line_code=override.line_code,
        name_zh=override.name_zh,
        name_en=name_en,
        section=section,
        sort_order=override.sort_order,
    )


def _group_nodes(
    items: list[tuple[StatementSlot, AccountBalanceRow, Decimal]],
    *,
    include_zero: bool,
    account_name_overrides: dict[uuid.UUID, str] | None = None,
) -> list[StatementLineNode]:
    overrides = account_name_overrides or {}
    grouped: dict[tuple[str, str], tuple[StatementSlot, list[AccountBreakdownItem], Decimal]] = {}
    for slot, acct_row, amt in items:
        if not include_zero and amt == _ZERO:
            continue
        key = (slot.section, slot.line_code)
        if key not in grouped:
            grouped[key] = (slot, [], _ZERO)
        cur_slot, accts, total = grouped[key]
        accts.append(
            AccountBreakdownItem(
                account_code=acct_row.account_code,
                account_name=overrides.get(acct_row.account_id, acct_row.account_name),
                amount=fmt_dec(amt),
            )
        )
        grouped[key] = (cur_slot, accts, total + amt)

    ordered = sorted(grouped.values(), key=lambda g: (g[0].sort_order, g[0].line_code))
    return [
        StatementLineNode(
            line_code=slot.line_code,
            display_name_zh=slot.name_zh,
            display_name_en=slot.name_en,
            section=slot.section,
            sort_order=slot.sort_order,
            amount=fmt_dec(total),
            accounts=accts,
        )
        for slot, accts, total in ordered
    ]


async def get_balance_sheet(
    session: AsyncSession,
    *,
    as_of_date: date,
    standard: TaiwanReportStandard | None = None,
) -> BalanceSheetReport:
    require_permission("tw_reports.report.read")
    company_id = require_current_company_id()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwReportsPluginConfig)
    std = standard or cfg.default_standard

    company = await masterdata_service.get_company_snapshot_unchecked(session, company_id)
    balances = await ledger_service.get_account_balances_in_range_unchecked(
        session, start_date=None, end_date=as_of_date
    )
    overrides = await _load_custom_slots(session, std)
    active_locale = current_locale()
    acct_names = await resolve_entity_translations(
        session,
        TranslatableEntityType.ACCOUNT,
        [row.account_id for row in balances],
        field_name="name",
        locale=active_locale,
    )

    asset_items: list[tuple[StatementSlot, AccountBalanceRow, Decimal]] = []
    liab_items: list[tuple[StatementSlot, AccountBalanceRow, Decimal]] = []
    equity_items: list[tuple[StatementSlot, AccountBalanceRow, Decimal]] = []
    total_assets = _ZERO
    total_liabilities = _ZERO
    total_base_equity = _ZERO
    accumulated_pl = _ZERO

    for row in balances:
        amt_debit = row.closing_debit - row.closing_credit
        amt_credit = row.closing_credit - row.closing_debit
        slot = _resolve_account_slot(std, row, overrides)
        if row.account_type == "asset":
            asset_items.append((slot, row, amt_debit))
            total_assets += amt_debit
        elif row.account_type == "liability":
            liab_items.append((slot, row, amt_credit))
            total_liabilities += amt_credit
        elif row.account_type == "equity":
            equity_items.append((slot, row, amt_credit))
            total_base_equity += amt_credit
        elif row.account_type == "revenue":
            accumulated_pl += amt_credit
        elif row.account_type == "expense":
            accumulated_pl -= amt_debit

    assets_nodes = _group_nodes(
        asset_items,
        include_zero=cfg.include_zero_balance_lines,
        account_name_overrides=acct_names,
    )
    liab_nodes = _group_nodes(
        liab_items,
        include_zero=cfg.include_zero_balance_lines,
        account_name_overrides=acct_names,
    )
    equity_nodes = _group_nodes(
        equity_items,
        include_zero=cfg.include_zero_balance_lines,
        account_name_overrides=acct_names,
    )

    if cfg.include_zero_balance_lines or accumulated_pl != _ZERO:
        ni_slot = get_net_income_slot(std)
        equity_nodes.append(
            StatementLineNode(
                line_code=ni_slot.line_code,
                display_name_zh=ni_slot.name_zh,
                display_name_en=ni_slot.name_en,
                section="equity",
                sort_order=ni_slot.sort_order,
                amount=fmt_dec(accumulated_pl),
                accounts=[],
            )
        )
        equity_nodes.sort(key=lambda n: (n.sort_order, n.line_code))

    total_equity = total_base_equity + accumulated_pl
    total_l_and_e = total_liabilities + total_equity
    return BalanceSheetReport(
        company_id=company_id,
        company_name=company.name,
        standard=std,
        as_of_date=as_of_date,
        roc_date_label=format_roc_date(as_of_date, roc_format=cfg.roc_year_format),
        currency_code=company.functional_currency_code,
        locale=active_locale.value,
        assets=assets_nodes,
        liabilities=liab_nodes,
        equity=equity_nodes,
        total_assets=fmt_dec(total_assets),
        total_liabilities=fmt_dec(total_liabilities),
        total_equity=fmt_dec(total_equity),
        total_liabilities_and_equity=fmt_dec(total_l_and_e),
        current_period_net_income=fmt_dec(accumulated_pl),
        is_balanced=(total_assets == total_l_and_e),
    )


async def get_income_statement(
    session: AsyncSession,
    *,
    start_date: date,
    end_date: date,
    standard: TaiwanReportStandard | None = None,
) -> IncomeStatementReport:
    require_permission("tw_reports.report.read")
    company_id = require_current_company_id()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwReportsPluginConfig)
    if end_date < start_date:
        raise DomainValidationError(
            f"end_date ({end_date}) cannot precede start_date ({start_date})"
        )
    std = standard or cfg.default_standard

    company = await masterdata_service.get_company_snapshot_unchecked(session, company_id)
    balances = await ledger_service.get_account_balances_in_range_unchecked(
        session, start_date=start_date, end_date=end_date
    )
    overrides = await _load_custom_slots(session, std)
    active_locale = current_locale()
    acct_names = await resolve_entity_translations(
        session,
        TranslatableEntityType.ACCOUNT,
        [row.account_id for row in balances],
        field_name="name",
        locale=active_locale,
    )

    buckets: dict[str, list[tuple[StatementSlot, AccountBalanceRow, Decimal]]] = {
        "operating_revenue": [],
        "operating_costs": [],
        "operating_expenses": [],
        "non_operating": [],
        "income_tax": [],
    }
    totals: dict[str, Decimal] = {k: _ZERO for k in buckets}

    for row in balances:
        if row.account_type not in ("revenue", "expense"):
            continue
        slot = _resolve_account_slot(std, row, overrides)
        sec = slot.section if slot.section in buckets else "operating_expenses"
        if sec in ("operating_revenue", "non_operating"):
            amt = row.period_credit - row.period_debit
        else:
            amt = row.period_debit - row.period_credit
        buckets[sec].append((slot, row, amt))
        totals[sec] += amt

    gross_profit = totals["operating_revenue"] - totals["operating_costs"]
    op_income = gross_profit - totals["operating_expenses"]
    pre_tax = op_income + totals["non_operating"]
    net_income = pre_tax - totals["income_tax"]
    start_lbl = format_roc_date(start_date, roc_format=cfg.roc_year_format)
    end_lbl = format_roc_date(end_date, roc_format=cfg.roc_year_format)
    period_label = f"{start_lbl} ~ {end_lbl}"

    return IncomeStatementReport(
        company_id=company_id,
        company_name=company.name,
        standard=std,
        start_date=start_date,
        end_date=end_date,
        roc_period_label=period_label,
        currency_code=company.functional_currency_code,
        locale=active_locale.value,
        operating_revenue=_group_nodes(
            buckets["operating_revenue"],
            include_zero=cfg.include_zero_balance_lines,
            account_name_overrides=acct_names,
        ),
        operating_costs=_group_nodes(
            buckets["operating_costs"],
            include_zero=cfg.include_zero_balance_lines,
            account_name_overrides=acct_names,
        ),
        operating_expenses=_group_nodes(
            buckets["operating_expenses"],
            include_zero=cfg.include_zero_balance_lines,
            account_name_overrides=acct_names,
        ),
        non_operating=_group_nodes(
            buckets["non_operating"],
            include_zero=cfg.include_zero_balance_lines,
            account_name_overrides=acct_names,
        ),
        income_tax=_group_nodes(
            buckets["income_tax"],
            include_zero=cfg.include_zero_balance_lines,
            account_name_overrides=acct_names,
        ),
        total_operating_revenue=fmt_dec(totals["operating_revenue"]),
        total_operating_costs=fmt_dec(totals["operating_costs"]),
        gross_profit=fmt_dec(gross_profit),
        total_operating_expenses=fmt_dec(totals["operating_expenses"]),
        operating_income=fmt_dec(op_income),
        total_non_operating=fmt_dec(totals["non_operating"]),
        pre_tax_income=fmt_dec(pre_tax),
        income_tax_expense=fmt_dec(totals["income_tax"]),
        net_income=fmt_dec(net_income),
    )


def _signed_opening_balance(row: AccountBalanceRow) -> tuple[Decimal, bool]:
    normal_debit = row.account_type in ("asset", "expense")
    if normal_debit:
        return row.opening_debit - row.opening_credit, True
    return row.opening_credit - row.opening_debit, False


async def get_general_ledger(
    session: AsyncSession,
    *,
    start_date: date,
    end_date: date,
    account_code: str | None = None,
) -> GeneralLedgerReport:
    require_permission("tw_reports.report.read")
    company_id = require_current_company_id()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwReportsPluginConfig)
    if end_date < start_date:
        raise DomainValidationError(
            f"end_date ({end_date}) cannot precede start_date ({start_date})"
        )

    company = await masterdata_service.get_company_snapshot_unchecked(session, company_id)
    balances = await ledger_service.get_account_balances_in_range_unchecked(
        session, start_date=start_date, end_date=end_date
    )
    raw_lines = await ledger_service.list_general_ledger_lines_unchecked(
        session, start_date=start_date, end_date=end_date, account_code=account_code
    )

    lines_by_acct: dict[uuid.UUID, list[GeneralLedgerLineRow]] = {}
    for ln in raw_lines:
        lines_by_acct.setdefault(ln.account_id, []).append(ln)

    active_locale = current_locale()
    acct_names = await resolve_entity_translations(
        session,
        TranslatableEntityType.ACCOUNT,
        [bal.account_id for bal in balances],
        field_name="name",
        locale=active_locale,
    )

    target_code = account_code.strip() if account_code else None
    account_reports: list[GeneralLedgerAccountReport] = []
    for bal in balances:
        if target_code is not None and bal.account_code != target_code:
            continue
        acct_lines = lines_by_acct.get(bal.account_id, [])
        opening, is_debit_normal = _signed_opening_balance(bal)
        if not cfg.include_zero_balance_lines and opening == _ZERO and not acct_lines:
            continue

        running = opening
        entries: list[GeneralLedgerEntryRow] = []
        for ln in acct_lines:
            running += (ln.debit - ln.credit) if is_debit_normal else (ln.credit - ln.debit)
            entries.append(
                GeneralLedgerEntryRow(
                    entry_id=ln.entry_id,
                    entry_no=ln.entry_no,
                    entry_date=ln.entry_date,
                    roc_date_label=format_roc_date(ln.entry_date, roc_format=cfg.roc_year_format),
                    source_type=ln.source_type,
                    reversal_of_id=ln.reversal_of_id,
                    line_no=ln.line_no,
                    debit=fmt_dec(ln.debit),
                    credit=fmt_dec(ln.credit),
                    running_balance=fmt_dec(running),
                )
            )
        account_reports.append(
            GeneralLedgerAccountReport(
                account_id=bal.account_id,
                account_code=bal.account_code,
                account_name=acct_names.get(bal.account_id, bal.account_name),
                account_type=bal.account_type,
                opening_balance=fmt_dec(opening),
                closing_balance=fmt_dec(running),
                entries=entries,
            )
        )

    return GeneralLedgerReport(
        company_id=company_id,
        company_name=company.name,
        start_date=start_date,
        end_date=end_date,
        currency_code=company.functional_currency_code,
        locale=active_locale.value,
        accounts=account_reports,
    )
