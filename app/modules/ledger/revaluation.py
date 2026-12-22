"""Period-end foreign-currency revaluation & auto-reversal engine (ADR-021 / Phase 5B).

Reconstructs open foreign-currency AR/AP monetary balances *as of* `as_of_date`
via lightweight Core `sqlalchemy.table()` references (zero cross-module Python
imports, keeping `import-linter` 15/15 green):
- `invoices` minus `payment_allocations` with `allocation_date <= as_of_date`
- `payments` minus `payment_allocations` with `allocation_date <= as_of_date`
- `vendor_bills` minus `vendor_payment_allocations` with `allocation_date <= as_of_date`
- `vendor_payments` minus `vendor_payment_allocations` with `allocation_date <= as_of_date`

Default `auto_reverse=True` posts an exact mirror reversal journal entry on day 1
of the next accounting period inside the same atomic transaction, preventing
double-counting of unrealized and realized FX gain/loss across periods.
"""

from __future__ import annotations

import calendar
import uuid
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import column as sa_column
from sqlalchemy import func, select, text
from sqlalchemy import table as sa_table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.authorization import current_actor_or_none, require_permission
from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
    PeriodNotOpenError,
)
from app.core.fx import (
    ONE_RATE,
    ZERO_MONEY,
    convert_to_functional,
    get_company_functional_currency,
    resolve_exchange_rate,
    round_half_even_6dp,
)
from app.core.tenancy import require_current_company_id
from app.modules.ledger.models import (
    AccountingPeriod,
    FxRevaluationLine,
    FxRevaluationRun,
    FxRevaluationSourceSubledger,
    FxRevaluationStatus,
    PeriodStatus,
)
from app.modules.ledger.schemas import (
    FxRevaluationLineRead,
    FxRevaluationPreviewRead,
    FxRevaluationRunCreate,
    JournalEntryCreate,
    JournalLineCreate,
)
from app.modules.ledger.service import load_period_unchecked, post_journal_entry

_ACCOUNTS = sa_table(
    "accounts",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("code"),
)

_INVOICES = sa_table(
    "invoices",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("invoice_no"),
    sa_column("customer_id"),
    sa_column("status"),
    sa_column("currency_code"),
    sa_column("invoice_date"),
    sa_column("voided_at"),
    sa_column("total"),
    sa_column("functional_total"),
)

_PAYMENTS = sa_table(
    "payments",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("payment_no"),
    sa_column("customer_id"),
    sa_column("status"),
    sa_column("currency_code"),
    sa_column("received_at"),
    sa_column("voided_at"),
    sa_column("amount"),
    sa_column("functional_amount"),
)

_PAYMENT_ALLOCATIONS = sa_table(
    "payment_allocations",
    sa_column("company_id"),
    sa_column("invoice_id"),
    sa_column("payment_id"),
    sa_column("allocation_date"),
    sa_column("amount"),
    sa_column("invoice_functional_amount"),
    sa_column("payment_functional_amount"),
)

_VENDOR_BILLS = sa_table(
    "vendor_bills",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("bill_no"),
    sa_column("supplier_id"),
    sa_column("status"),
    sa_column("currency_code"),
    sa_column("bill_date"),
    sa_column("voided_at"),
    sa_column("total"),
    sa_column("functional_total"),
)

_VENDOR_PAYMENTS = sa_table(
    "vendor_payments",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("payment_no"),
    sa_column("supplier_id"),
    sa_column("status"),
    sa_column("currency_code"),
    sa_column("paid_at"),
    sa_column("voided_at"),
    sa_column("amount"),
    sa_column("functional_amount"),
)

_VENDOR_PAYMENT_ALLOCATIONS = sa_table(
    "vendor_payment_allocations",
    sa_column("company_id"),
    sa_column("bill_id"),
    sa_column("payment_id"),
    sa_column("allocation_date"),
    sa_column("amount"),
    sa_column("bill_functional_amount"),
    sa_column("payment_functional_amount"),
)

FX_REVALUATION_SOURCE_TYPE = "ledger.fx_revaluation"
FX_REVALUATION_REVERSAL_SOURCE_TYPE = "ledger.fx_revaluation_reversal"


def _period_end_date(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _next_period_start(year: int, month: int) -> date:
    return _period_end_date(year, month) + timedelta(days=1)


def _validate_as_of_date(period: AccountingPeriod, as_of_date: date | None) -> date:
    effective = as_of_date or _period_end_date(period.year, period.month)
    if effective.year != period.year or effective.month != period.month:
        raise DomainValidationError(
            f"as_of_date {effective} must fall within period {period.year:04d}-{period.month:02d}"
        )
    return effective


async def _resolve_account_ids(
    session: AsyncSession, company_id: uuid.UUID, codes: set[str]
) -> dict[str, uuid.UUID]:
    if not codes:
        return {}
    rows = (
        await session.execute(
            select(_ACCOUNTS.c.code, _ACCOUNTS.c.id).where(
                _ACCOUNTS.c.company_id == company_id,
                _ACCOUNTS.c.code.in_(codes),
            )
        )
    ).all()
    found = {str(r.code): r.id for r in rows}
    missing = codes - found.keys()
    if missing:
        raise DomainValidationError(
            f"Missing required GL account code(s) {sorted(missing)} for FX revaluation (ADR-021)"
        )
    return found


async def _allocate_run_no(session: AsyncSession, company_id: uuid.UUID, year: int) -> str:
    prefix = f"FXRV-{year:04d}-"
    max_no = (
        await session.execute(
            select(func.max(FxRevaluationRun.run_no)).where(
                FxRevaluationRun.company_id == company_id,
                FxRevaluationRun.run_no.like(f"{prefix}%"),
            )
        )
    ).scalar_one()
    next_seq = 1 if max_no is None else int(str(max_no).rsplit("-", 1)[-1]) + 1
    return f"{prefix}{next_seq:06d}"


async def _sum_allocations_by_doc(
    session: AsyncSession,
    table: Any,
    doc_col: Any,
    fn_col: Any,
    *,
    company_id: uuid.UUID,
    as_of_date: date,
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    rows = (
        await session.execute(
            select(
                doc_col,
                func.coalesce(func.sum(table.c.amount), ZERO_MONEY).label("txn_sum"),
                func.coalesce(func.sum(fn_col), ZERO_MONEY).label("fn_sum"),
            )
            .where(
                table.c.company_id == company_id,
                table.c.allocation_date <= as_of_date,
            )
            .group_by(doc_col)
        )
    ).all()
    return {row[0]: (Decimal(str(row.txn_sum)), Decimal(str(row.fn_sum))) for row in rows}


async def _build_preview_from_raw_items(
    session: AsyncSession,
    raw_items: list[tuple[str, uuid.UUID, str, uuid.UUID, str, str, Decimal, Decimal]],
    *,
    functional_currency: str,
    as_of_date: date,
) -> FxRevaluationPreviewRead:
    currencies = sorted({item[5] for item in raw_items})
    closing_rates = {
        cur: await resolve_exchange_rate(
            session,
            from_currency=cur,
            to_currency=functional_currency,
            as_of_date=as_of_date,
        )
        for cur in currencies
    }

    lines: list[FxRevaluationLineRead] = []
    total_gain = ZERO_MONEY
    total_loss = ZERO_MONEY
    ar_net = ZERO_MONEY
    ap_net = ZERO_MONEY

    for idx, (subledger, doc_id, doc_no, partner_id, ctrl, cur, open_txn, book_fn) in enumerate(
        raw_items, start=1
    ):
        rate_info = closing_rates[cur]
        revalued_fn = convert_to_functional(open_txn, rate_info.rate)
        if subledger in (
            FxRevaluationSourceSubledger.AR_INVOICE.value,
            FxRevaluationSourceSubledger.AP_PAYMENT.value,
        ):
            gain_loss = round_half_even_6dp(revalued_fn - book_fn)
        else:
            gain_loss = round_half_even_6dp(book_fn - revalued_fn)

        if gain_loss > 0:
            total_gain += gain_loss
        elif gain_loss < 0:
            total_loss += abs(gain_loss)

        if ctrl == "1100":
            ar_net += gain_loss
        else:
            ap_net += gain_loss

        lines.append(
            FxRevaluationLineRead(
                line_no=idx,
                source_subledger=subledger,
                source_document_id=doc_id,
                source_document_no=doc_no,
                partner_id=partner_id,
                control_account_code=ctrl,
                currency_code=cur,
                open_txn_amount=open_txn,
                book_functional_amount=book_fn,
                closing_rate=rate_info.rate,
                closing_rate_date=rate_info.rate_date,
                revalued_functional_amount=revalued_fn,
                unrealized_gain_loss=gain_loss,
            )
        )

    total_gain = round_half_even_6dp(total_gain)
    total_loss = round_half_even_6dp(total_loss)
    return FxRevaluationPreviewRead(
        period_id=uuid.UUID(int=0),  # overwritten by caller
        as_of_date=as_of_date,
        functional_currency_code=functional_currency,
        total_unrealized_gain=total_gain,
        total_unrealized_loss=total_loss,
        net_unrealized_gain_loss=round_half_even_6dp(total_gain - total_loss),
        ar_net_adjustment=round_half_even_6dp(ar_net),
        ap_net_adjustment=round_half_even_6dp(ap_net),
        lines=lines,
    )


async def _collect_revaluation_items(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    functional_currency: str,
    as_of_date: date,
) -> FxRevaluationPreviewRead:
    # 1. Pre-aggregate allocations <= as_of_date (single pass per allocation key).
    ar_inv_allocs = await _sum_allocations_by_doc(
        session,
        _PAYMENT_ALLOCATIONS,
        _PAYMENT_ALLOCATIONS.c.invoice_id,
        _PAYMENT_ALLOCATIONS.c.invoice_functional_amount,
        company_id=company_id,
        as_of_date=as_of_date,
    )
    ar_pay_allocs = await _sum_allocations_by_doc(
        session,
        _PAYMENT_ALLOCATIONS,
        _PAYMENT_ALLOCATIONS.c.payment_id,
        _PAYMENT_ALLOCATIONS.c.payment_functional_amount,
        company_id=company_id,
        as_of_date=as_of_date,
    )
    ap_bill_allocs = await _sum_allocations_by_doc(
        session,
        _VENDOR_PAYMENT_ALLOCATIONS,
        _VENDOR_PAYMENT_ALLOCATIONS.c.bill_id,
        _VENDOR_PAYMENT_ALLOCATIONS.c.bill_functional_amount,
        company_id=company_id,
        as_of_date=as_of_date,
    )
    ap_pay_allocs = await _sum_allocations_by_doc(
        session,
        _VENDOR_PAYMENT_ALLOCATIONS,
        _VENDOR_PAYMENT_ALLOCATIONS.c.payment_id,
        _VENDOR_PAYMENT_ALLOCATIONS.c.payment_functional_amount,
        company_id=company_id,
        as_of_date=as_of_date,
    )

    raw_items: list[tuple[str, uuid.UUID, str, uuid.UUID, str, str, Decimal, Decimal]] = []

    # AR Invoices (asset)
    inv_rows = (
        await session.execute(
            select(
                _INVOICES.c.id,
                _INVOICES.c.invoice_no,
                _INVOICES.c.customer_id,
                _INVOICES.c.currency_code,
                _INVOICES.c.total,
                _INVOICES.c.functional_total,
            )
            .where(
                _INVOICES.c.company_id == company_id,
                _INVOICES.c.currency_code != functional_currency,
                _INVOICES.c.invoice_date <= as_of_date,
                (
                    _INVOICES.c.voided_at.is_(None)
                    | (func.date(func.timezone("UTC", _INVOICES.c.voided_at)) > as_of_date)
                ),
            )
            .order_by(_INVOICES.c.invoice_no)
        )
    ).all()
    for r in inv_rows:
        alloc_txn, alloc_fn = ar_inv_allocs.get(r.id, (ZERO_MONEY, ZERO_MONEY))
        open_txn = round_half_even_6dp(Decimal(str(r.total)) - alloc_txn)
        book_fn = round_half_even_6dp(Decimal(str(r.functional_total)) - alloc_fn)
        if open_txn > 0:
            raw_items.append(
                (
                    FxRevaluationSourceSubledger.AR_INVOICE.value,
                    r.id,
                    str(r.invoice_no),
                    r.customer_id,
                    "1100",
                    str(r.currency_code).strip().upper(),
                    open_txn,
                    book_fn,
                )
            )

    # AR Payments unapplied credits (reduces AR asset)
    pay_rows = (
        await session.execute(
            select(
                _PAYMENTS.c.id,
                _PAYMENTS.c.payment_no,
                _PAYMENTS.c.customer_id,
                _PAYMENTS.c.currency_code,
                _PAYMENTS.c.amount,
                _PAYMENTS.c.functional_amount,
            )
            .where(
                _PAYMENTS.c.company_id == company_id,
                _PAYMENTS.c.currency_code != functional_currency,
                func.date(func.timezone("UTC", _PAYMENTS.c.received_at)) <= as_of_date,
                (
                    _PAYMENTS.c.voided_at.is_(None)
                    | (func.date(func.timezone("UTC", _PAYMENTS.c.voided_at)) > as_of_date)
                ),
            )
            .order_by(_PAYMENTS.c.payment_no)
        )
    ).all()
    for r in pay_rows:
        alloc_txn, alloc_fn = ar_pay_allocs.get(r.id, (ZERO_MONEY, ZERO_MONEY))
        open_txn = round_half_even_6dp(Decimal(str(r.amount)) - alloc_txn)
        book_fn = round_half_even_6dp(Decimal(str(r.functional_amount)) - alloc_fn)
        if open_txn > 0:
            raw_items.append(
                (
                    FxRevaluationSourceSubledger.AR_PAYMENT.value,
                    r.id,
                    str(r.payment_no),
                    r.customer_id,
                    "1100",
                    str(r.currency_code).strip().upper(),
                    open_txn,
                    book_fn,
                )
            )

    # AP Vendor Bills (liability)
    bill_rows = (
        await session.execute(
            select(
                _VENDOR_BILLS.c.id,
                _VENDOR_BILLS.c.bill_no,
                _VENDOR_BILLS.c.supplier_id,
                _VENDOR_BILLS.c.currency_code,
                _VENDOR_BILLS.c.total,
                _VENDOR_BILLS.c.functional_total,
            )
            .where(
                _VENDOR_BILLS.c.company_id == company_id,
                _VENDOR_BILLS.c.currency_code != functional_currency,
                _VENDOR_BILLS.c.bill_date <= as_of_date,
                (
                    _VENDOR_BILLS.c.voided_at.is_(None)
                    | (func.date(func.timezone("UTC", _VENDOR_BILLS.c.voided_at)) > as_of_date)
                ),
            )
            .order_by(_VENDOR_BILLS.c.bill_no)
        )
    ).all()
    for r in bill_rows:
        alloc_txn, alloc_fn = ap_bill_allocs.get(r.id, (ZERO_MONEY, ZERO_MONEY))
        open_txn = round_half_even_6dp(Decimal(str(r.total)) - alloc_txn)
        book_fn = round_half_even_6dp(Decimal(str(r.functional_total)) - alloc_fn)
        if open_txn > 0:
            raw_items.append(
                (
                    FxRevaluationSourceSubledger.AP_BILL.value,
                    r.id,
                    str(r.bill_no),
                    r.supplier_id,
                    "2000",
                    str(r.currency_code).strip().upper(),
                    open_txn,
                    book_fn,
                )
            )

    # AP Vendor Payments unapplied prepayments (reduces AP liability)
    vpay_rows = (
        await session.execute(
            select(
                _VENDOR_PAYMENTS.c.id,
                _VENDOR_PAYMENTS.c.payment_no,
                _VENDOR_PAYMENTS.c.supplier_id,
                _VENDOR_PAYMENTS.c.currency_code,
                _VENDOR_PAYMENTS.c.amount,
                _VENDOR_PAYMENTS.c.functional_amount,
            )
            .where(
                _VENDOR_PAYMENTS.c.company_id == company_id,
                _VENDOR_PAYMENTS.c.currency_code != functional_currency,
                func.date(func.timezone("UTC", _VENDOR_PAYMENTS.c.paid_at)) <= as_of_date,
                (
                    _VENDOR_PAYMENTS.c.voided_at.is_(None)
                    | (func.date(func.timezone("UTC", _VENDOR_PAYMENTS.c.voided_at)) > as_of_date)
                ),
            )
            .order_by(_VENDOR_PAYMENTS.c.payment_no)
        )
    ).all()
    for r in vpay_rows:
        alloc_txn, alloc_fn = ap_pay_allocs.get(r.id, (ZERO_MONEY, ZERO_MONEY))
        open_txn = round_half_even_6dp(Decimal(str(r.amount)) - alloc_txn)
        book_fn = round_half_even_6dp(Decimal(str(r.functional_amount)) - alloc_fn)
        if open_txn > 0:
            raw_items.append(
                (
                    FxRevaluationSourceSubledger.AP_PAYMENT.value,
                    r.id,
                    str(r.payment_no),
                    r.supplier_id,
                    "2000",
                    str(r.currency_code).strip().upper(),
                    open_txn,
                    book_fn,
                )
            )

    return await _build_preview_from_raw_items(
        session,
        raw_items,
        functional_currency=functional_currency,
        as_of_date=as_of_date,
    )


async def preview_fx_revaluation(
    session: AsyncSession,
    *,
    period_id: uuid.UUID,
    as_of_date: date | None = None,
) -> FxRevaluationPreviewRead:
    require_permission("ledger.fx_revaluation.read")
    company_id = require_current_company_id()
    period = await load_period_unchecked(session, period_id)
    effective_date = _validate_as_of_date(period, as_of_date)
    functional_currency = await get_company_functional_currency(session, company_id)
    preview = await _collect_revaluation_items(
        session,
        company_id=company_id,
        functional_currency=functional_currency,
        as_of_date=effective_date,
    )
    return preview.model_copy(update={"period_id": period.id})


def _build_revaluation_journal_lines(
    account_ids: dict[str, uuid.UUID],
    *,
    functional_currency: str,
    as_of_date: date,
    ar_net: Decimal,
    ap_net: Decimal,
    swap: bool = False,
) -> list[JournalLineCreate]:
    lines: list[JournalLineCreate] = []

    def _add_pair(debit_code: str, credit_code: str, amt: Decimal) -> None:
        if swap:
            debit_code, credit_code = credit_code, debit_code
        lines.append(
            JournalLineCreate(
                account_id=account_ids[debit_code],
                currency_code=functional_currency,
                txn_debit=amt,
                txn_credit=ZERO_MONEY,
                debit=amt,
                credit=ZERO_MONEY,
                exchange_rate=ONE_RATE,
                rate_date=as_of_date,
            )
        )
        lines.append(
            JournalLineCreate(
                account_id=account_ids[credit_code],
                currency_code=functional_currency,
                txn_debit=ZERO_MONEY,
                txn_credit=amt,
                debit=ZERO_MONEY,
                credit=amt,
                exchange_rate=ONE_RATE,
                rate_date=as_of_date,
            )
        )

    if ar_net > 0:
        _add_pair("1100", "7135", ar_net)
    elif ar_net < 0:
        _add_pair("7535", "1100", abs(ar_net))

    if ap_net > 0:
        _add_pair("2000", "7135", ap_net)
    elif ap_net < 0:
        _add_pair("7535", "2000", abs(ap_net))

    return lines


async def _lock_and_validate_run_periods(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    period_id: uuid.UUID,
    as_of_date: date | None,
    auto_reverse: bool,
) -> tuple[AccountingPeriod, date, date | None]:
    period = (
        await session.execute(
            select(AccountingPeriod)
            .where(AccountingPeriod.id == period_id)
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if period is None:
        raise NotFoundError("AccountingPeriod", period_id)
    if period.status is PeriodStatus.CLOSED:
        raise PeriodNotOpenError(period.year, period.month, reason="period is closed")

    effective_date = _validate_as_of_date(period, as_of_date)

    existing_run = (
        await session.execute(
            select(FxRevaluationRun.id).where(
                FxRevaluationRun.company_id == company_id,
                FxRevaluationRun.period_id == period.id,
            )
        )
    ).scalar_one_or_none()
    if existing_run is not None:
        raise ConflictError(
            f"FX revaluation has already been posted for period "
            f"{period.year:04d}-{period.month:02d}"
        )

    reversal_date: date | None = None
    if auto_reverse:
        reversal_date = _next_period_start(period.year, period.month)
        next_period = (
            await session.execute(
                select(AccountingPeriod)
                .where(
                    AccountingPeriod.company_id == company_id,
                    AccountingPeriod.year == reversal_date.year,
                    AccountingPeriod.month == reversal_date.month,
                )
                .with_for_update(read=True)
            )
        ).scalar_one_or_none()
        if next_period is None:
            raise PeriodNotOpenError(
                reversal_date.year,
                reversal_date.month,
                reason="next accounting period must exist and be open for FX auto-reversal",
            )
        if next_period.status is PeriodStatus.CLOSED:
            raise PeriodNotOpenError(
                reversal_date.year,
                reversal_date.month,
                reason="next accounting period is closed; cannot post FX auto-reversal",
            )
    return period, effective_date, reversal_date


def _required_revaluation_accounts(preview: FxRevaluationPreviewRead) -> set[str]:
    needed: set[str] = set()
    if preview.ar_net_adjustment > 0:
        needed.update({"1100", "7135"})
    elif preview.ar_net_adjustment < 0:
        needed.update({"1100", "7535"})
    if preview.ap_net_adjustment > 0:
        needed.update({"2000", "7135"})
    elif preview.ap_net_adjustment < 0:
        needed.update({"2000", "7535"})
    return needed


async def run_fx_revaluation(
    session: AsyncSession, data: FxRevaluationRunCreate
) -> FxRevaluationRun:
    """Post a period-end FX revaluation journal entry (and optional auto-reversal)."""
    require_permission("ledger.fx_revaluation.run")
    company_id = require_current_company_id()
    actor = current_actor_or_none()

    # Serialize per-company revaluation runs (seed=1 to stay orthogonal to stock locks).
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 1))"),
        {"lock_key": f"{company_id}:fx_revaluation"},
    )

    period, effective_date, reversal_date = await _lock_and_validate_run_periods(
        session,
        company_id=company_id,
        period_id=data.period_id,
        as_of_date=data.as_of_date,
        auto_reverse=data.auto_reverse,
    )

    functional_currency = await get_company_functional_currency(session, company_id)
    preview = await _collect_revaluation_items(
        session,
        company_id=company_id,
        functional_currency=functional_currency,
        as_of_date=effective_date,
    )
    if not preview.lines:
        raise DomainValidationError(
            "No open foreign-currency monetary items to revalue for this period"
        )
    if preview.ar_net_adjustment == 0 and preview.ap_net_adjustment == 0:
        raise DomainValidationError(
            "Net FX revaluation adjustment is zero for all control accounts; no entry posted"
        )

    account_ids = await _resolve_account_ids(
        session, company_id, _required_revaluation_accounts(preview)
    )
    run_id = uuid.uuid4()
    run_no = await _allocate_run_no(session, company_id, effective_date.year)

    je_lines = _build_revaluation_journal_lines(
        account_ids,
        functional_currency=functional_currency,
        as_of_date=effective_date,
        ar_net=preview.ar_net_adjustment,
        ap_net=preview.ap_net_adjustment,
        swap=False,
    )
    je = await post_journal_entry(
        session,
        JournalEntryCreate(
            entry_date=effective_date,
            source_type=FX_REVALUATION_SOURCE_TYPE,
            source_id=run_id,
            lines=je_lines,
        ),
    )

    reversal_je_id: uuid.UUID | None = None
    if data.auto_reverse and reversal_date is not None:
        rev_lines = _build_revaluation_journal_lines(
            account_ids,
            functional_currency=functional_currency,
            as_of_date=reversal_date,
            ar_net=preview.ar_net_adjustment,
            ap_net=preview.ap_net_adjustment,
            swap=True,
        )
        rev_je = await post_journal_entry(
            session,
            JournalEntryCreate(
                entry_date=reversal_date,
                source_type=FX_REVALUATION_REVERSAL_SOURCE_TYPE,
                source_id=run_id,
                lines=rev_lines,
            ),
        )
        reversal_je_id = rev_je.id

    run = FxRevaluationRun(
        id=run_id,
        company_id=company_id,
        run_no=run_no,
        period_id=period.id,
        as_of_date=effective_date,
        functional_currency_code=functional_currency,
        status=FxRevaluationStatus.POSTED.value,
        auto_reverse=data.auto_reverse,
        journal_entry_id=je.id,
        reversal_journal_entry_id=reversal_je_id,
        reversal_date=reversal_date,
        total_unrealized_gain=preview.total_unrealized_gain,
        total_unrealized_loss=preview.total_unrealized_loss,
        net_unrealized_gain_loss=preview.net_unrealized_gain_loss,
        created_by=actor.user_id if actor else None,
    )
    run.lines = [
        FxRevaluationLine(
            company_id=company_id,
            line_no=line.line_no,
            source_subledger=line.source_subledger,
            source_document_id=line.source_document_id,
            source_document_no=line.source_document_no,
            partner_id=line.partner_id,
            control_account_code=line.control_account_code,
            currency_code=line.currency_code,
            open_txn_amount=line.open_txn_amount,
            book_functional_amount=line.book_functional_amount,
            closing_rate=line.closing_rate,
            closing_rate_date=line.closing_rate_date,
            revalued_functional_amount=line.revalued_functional_amount,
            unrealized_gain_loss=line.unrealized_gain_loss,
        )
        for line in preview.lines
    ]
    session.add(run)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("FX revaluation violates a uniqueness constraint") from exc
    return await load_fx_revaluation_unchecked(session, run.id)


async def load_fx_revaluation_unchecked(
    session: AsyncSession, run_id: uuid.UUID
) -> FxRevaluationRun:
    result = await session.execute(
        select(FxRevaluationRun)
        .where(FxRevaluationRun.id == run_id)
        .options(selectinload(FxRevaluationRun.lines))
    )
    run = result.scalar_one_or_none()
    if run is None:
        raise NotFoundError("FxRevaluationRun", run_id)
    return run


async def list_fx_revaluations(session: AsyncSession) -> Sequence[FxRevaluationRun]:
    require_permission("ledger.fx_revaluation.read")
    result = await session.execute(
        select(FxRevaluationRun)
        .options(selectinload(FxRevaluationRun.lines))
        .order_by(FxRevaluationRun.run_no.desc())
    )
    return result.scalars().all()


async def get_fx_revaluation(session: AsyncSession, run_id: uuid.UUID) -> FxRevaluationRun:
    require_permission("ledger.fx_revaluation.read")
    return await load_fx_revaluation_unchecked(session, run_id)
