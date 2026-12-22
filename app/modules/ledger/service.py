"""ledger service layer — business logic + transaction boundary (ADR-005).

Routers stay thin, same as masterdata. Every write to a tenant-scoped table
stamps `company_id` from `app.core.tenancy.require_current_company_id()`,
never from the DTO — see `app.modules.ledger.schemas` module docstring.

Independence-boundary note (import-linter): this module must never import
`app.modules.masterdata`. Two places would ordinarily want to — validating
that a line's `account_id` belongs to the caller's company, and joining
`accounts` for the trial balance report's code/name/type columns — so both
use a lightweight `sqlalchemy.table()`/`column()` reference to the physical
`accounts` table instead of importing `masterdata.models.Account`. This is a
Core-level reference to shared schema (fine in a modular monolith with one
database), not a Python import across the module boundary, so it keeps the
independence contract green. See the Week 2 completion report point 4 for
the full trade-off discussion, including why the DB foreign key alone is
*not* sufficient here (it proves the account exists, not that it belongs to
the posting company).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy import cast as sa_cast
from sqlalchemy import column as sa_column
from sqlalchemy import table as sa_table
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.authorization import require_permission
from app.core.customfields import CustomFieldEntityType, validate_and_normalize_custom_data
from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
    PeriodNotOpenError,
    ReversalNotAllowedError,
)
from app.core.fx import (
    ONE_RATE,
    convert_to_functional,
    ensure_active_currency,
    get_company_functional_currency,
)
from app.core.tenancy import require_current_company_id
from app.core.workflow import (
    WorkflowEntityType,
    WorkflowTransition,
    verify_workflow_approval,
)
from app.modules.ledger.models import (
    AMOUNT,
    AccountingPeriod,
    JournalEntry,
    JournalLine,
    LedgerSequence,
    PeriodStatus,
)
from app.modules.ledger.schemas import (
    AccountBalanceRow,
    AccountingPeriodCreate,
    GeneralLedgerLineRow,
    JournalEntryCreate,
    JournalLineCreate,
    TrialBalanceLine,
)

# Kept for backward reference only; runtime validation resolves each company's
# actual `companies.functional_currency_code` via `app.core.fx` (ADR-021).
FUNCTIONAL_CURRENCY = "TWD"

_ACCOUNTS = sa_table(
    "accounts",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("code"),
    sa_column("name"),
    sa_column("type"),
    sa_column("is_control"),
)

# ADR-008 R5/R11 + ADR-015 Decision 4 + ADR-017: kernel-owned control-account
# codes, protected from manual journal entries and manual reversal regardless of
# whether a given company's chart happens to have `accounts.is_control` set on
# the matching row:
#   - 1100 Accounts Receivable (receivables)
#   - 1310 Work in Process     (mrp WIP control account)
#   - 2000 Accounts Payable    (payables)
#   - 2110 Accrued Purchases   (GR/IR clearing between purchase receipt & bill)
KERNEL_CONTROL_ACCOUNT_CODES: frozenset[str] = frozenset({"1100", "1310", "2000", "2110"})


async def _commit_or_conflict(session: AsyncSession, *, entity: str) -> None:
    """Same choke point as `masterdata.service._commit_or_conflict`.

    Also catches the deferred balance constraint trigger (ADR-005 Decision
    2 / R1): Postgres raises it with `ERRCODE 23514` (`check_violation`),
    which SQLAlchemy/asyncpg classify as `IntegrityError` — so an unbalanced
    entry that somehow slipped past `_validate_lines` (defense in depth)
    surfaces as a 409 here too, not a raw 500.
    """
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(f"{entity} violates a uniqueness or reference constraint") from exc


# ---------------------------------------------------------------------------
# Line validation (fast fail, before anything touches the DB)
# ---------------------------------------------------------------------------


def _validate_lines(
    lines: Sequence[JournalLineCreate],
    *,
    functional_currency: str = FUNCTIONAL_CURRENCY,
) -> None:
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    fn_currency = functional_currency.strip().upper()
    for idx, line in enumerate(lines, start=1):
        line_currency = line.currency_code.strip().upper()
        if line.txn_debit < 0 or line.txn_credit < 0 or line.debit < 0 or line.credit < 0:
            raise DomainValidationError(f"line {idx}: amounts must be >= 0")
        if line.txn_debit > 0 and line.txn_credit > 0:
            raise DomainValidationError(
                f"line {idx}: cannot have both txn_debit and txn_credit set"
            )
        if line.debit > 0 and line.credit > 0:
            raise DomainValidationError(f"line {idx}: cannot have both debit and credit set")
        if line.debit == 0 and line.credit == 0:
            raise DomainValidationError(f"line {idx}: must have a nonzero debit or credit")
        if (line.debit > 0) != (line.txn_debit > 0) or (line.credit > 0) != (line.txn_credit > 0):
            raise DomainValidationError(
                f"line {idx}: transaction-currency and functional-currency sides must agree"
            )
        if line.exchange_rate <= 0:
            raise DomainValidationError(
                f"line {idx}: exchange_rate must be > 0 (got {line.exchange_rate})"
            )
        if line_currency == fn_currency:
            if line.exchange_rate != ONE_RATE:
                raise DomainValidationError(
                    f"line {idx}: exchange_rate must be 1 when currency_code equals functional "
                    f"currency {fn_currency!r} (got {line.exchange_rate})"
                )
            if line.debit != line.txn_debit or line.credit != line.txn_credit:
                raise DomainValidationError(
                    f"line {idx}: txn amounts must equal functional amounts when currency_code is "
                    f"the functional currency {fn_currency!r}"
                )
        else:
            expected_debit = (
                convert_to_functional(line.txn_debit, line.exchange_rate)
                if line.txn_debit > 0
                else Decimal("0")
            )
            expected_credit = (
                convert_to_functional(line.txn_credit, line.exchange_rate)
                if line.txn_credit > 0
                else Decimal("0")
            )
            if line.debit != expected_debit or line.credit != expected_credit:
                raise DomainValidationError(
                    f"line {idx}: functional amounts (debit={line.debit}, credit={line.credit}) "
                    f"do not match txn * exchange_rate ({line.exchange_rate}) -> "
                    f"(debit={expected_debit}, credit={expected_credit}) for {line_currency}"
                )
        total_debit += line.debit
        total_credit += line.credit

    if total_debit != total_credit:
        raise DomainValidationError(
            f"entry does not balance: total debit {total_debit} != total credit {total_credit}"
        )
    if total_debit == 0:
        raise DomainValidationError("entry has no nonzero lines")


async def _ensure_accounts_belong_to_company(
    session: AsyncSession, company_id: uuid.UUID, account_ids: set[uuid.UUID]
) -> None:
    if not account_ids:
        return
    result = await session.execute(
        select(_ACCOUNTS.c.id).where(
            _ACCOUNTS.c.id.in_(account_ids), _ACCOUNTS.c.company_id == company_id
        )
    )
    found = {row[0] for row in result.all()}
    missing = account_ids - found
    if missing:
        missing_str = ", ".join(str(a) for a in sorted(missing, key=str))
        raise DomainValidationError(
            f"account_id(s) not found or do not belong to this company: {missing_str}"
        )


async def _reject_control_account_lines(
    session: AsyncSession, company_id: uuid.UUID, account_ids: set[uuid.UUID]
) -> None:
    """Raise if any of `account_ids` is a control account (ADR-008 R5/R11).

    An account is "control" if `accounts.is_control` is set OR its `code`
    is in `KERNEL_CONTROL_ACCOUNT_CODES` — either is sufficient. Two call
    sites, with different conditions (see each for why):
    `post_journal_entry` (only for manual entries, `data.source_type is
    None`) and `_post_reversal` (unconditionally, against the *original*
    entry's accounts).
    """
    if not account_ids:
        return
    result = await session.execute(
        select(_ACCOUNTS.c.code).where(
            _ACCOUNTS.c.id.in_(account_ids),
            _ACCOUNTS.c.company_id == company_id,
            (_ACCOUNTS.c.is_control.is_(True))
            | (_ACCOUNTS.c.code.in_(KERNEL_CONTROL_ACCOUNT_CODES)),
        )
    )
    hit_codes = sorted({row[0] for row in result.all()})
    if hit_codes:
        raise DomainValidationError(
            f"cannot post/reverse a manual entry touching control account(s) {hit_codes} — "
            "control accounts are only postable through their owning module's rule-driven "
            "events (ADR-008 R5/R11); use that module's correction path instead (e.g. "
            "receivables' invoice/payment void)"
        )


# ---------------------------------------------------------------------------
# Period resolution (ADR-005 R4) + gapless numbering (ADR-005 R2)
# ---------------------------------------------------------------------------


async def _resolve_and_lock_period(
    session: AsyncSession, company_id: uuid.UUID, entry_date: date
) -> AccountingPeriod:
    """`SELECT ... FOR SHARE` on the target period row (ADR-005 R4).

    Holding a `FOR SHARE` lock here means a concurrent `close_period`
    (which needs `FOR UPDATE` on the same row) cannot commit while this
    transaction is still in flight — it blocks until this transaction
    commits or rolls back. Either the close wins the race (commits before
    this call even runs, so this lookup already observes `status=closed`
    and this function raises), or this posting wins (locks first, close
    blocks until this transaction ends) — either way, no entry can land in
    a period that is closed by the time its transaction commits.
    """
    year, month = entry_date.year, entry_date.month
    result = await session.execute(
        select(AccountingPeriod)
        .where(
            AccountingPeriod.company_id == company_id,
            AccountingPeriod.year == year,
            AccountingPeriod.month == month,
        )
        .with_for_update(read=True)
    )
    period = result.scalar_one_or_none()
    if period is None:
        raise PeriodNotOpenError(year, month, reason="no accounting period exists for this month")
    if period.status is PeriodStatus.CLOSED:
        raise PeriodNotOpenError(year, month, reason="period is closed")
    return period


async def _allocate_entry_no(session: AsyncSession, company_id: uuid.UUID, year: int) -> str:
    """Gapless `entry_no` allocation (ADR-005 R2).

    `INSERT ... ON CONFLICT DO NOTHING` followed by `SELECT ... FOR UPDATE`
    is the standard race-free "get-or-create, then lock" pattern: two
    transactions racing to allocate the first number of a company's first
    entry in a given year cannot both `INSERT` successfully (the second
    hits the `(company_id, year)` primary key and no-ops instead of
    raising), and whichever one performs the following `SELECT ... FOR
    UPDATE` first blocks the other until it commits — so the counter
    increment is always serialized per `(company_id, year)`, and a rollback
    of the caller's transaction rolls the increment back too (no gaps).
    """
    await session.execute(
        pg_insert(LedgerSequence)
        .values(company_id=company_id, year=year, next_no=1)
        .on_conflict_do_nothing(index_elements=["company_id", "year"])
    )
    result = await session.execute(
        select(LedgerSequence)
        .where(LedgerSequence.company_id == company_id, LedgerSequence.year == year)
        .with_for_update()
    )
    seq = result.scalar_one()
    allocated_no = seq.next_no
    seq.next_no = allocated_no + 1
    return f"JE-{year:04d}-{allocated_no:06d}"


def _build_lines(
    company_id: uuid.UUID,
    lines: Sequence[JournalLineCreate],
    *,
    entry_date: date,
    swap: bool = False,
) -> list[JournalLine]:
    built: list[JournalLine] = []
    for idx, line in enumerate(lines, start=1):
        debit, credit = (line.credit, line.debit) if swap else (line.debit, line.credit)
        txn_debit, txn_credit = (
            (line.txn_credit, line.txn_debit) if swap else (line.txn_debit, line.txn_credit)
        )
        built.append(
            JournalLine(
                company_id=company_id,
                account_id=line.account_id,
                line_no=idx,
                currency_code=line.currency_code,
                txn_debit=txn_debit,
                txn_credit=txn_credit,
                debit=debit,
                credit=credit,
                exchange_rate=line.exchange_rate,
                rate_date=line.rate_date or entry_date,
            )
        )
    return built


# ---------------------------------------------------------------------------
# Accounting periods
# ---------------------------------------------------------------------------


async def create_period(session: AsyncSession, data: AccountingPeriodCreate) -> AccountingPeriod:
    require_permission("ledger.period.create")
    company_id = require_current_company_id()
    normalized_custom_data = await validate_and_normalize_custom_data(
        session,
        entity_type=CustomFieldEntityType.ACCOUNTING_PERIOD,
        raw_custom_data=data.custom_data,
        is_create=True,
    )
    period = AccountingPeriod(
        company_id=company_id,
        year=data.year,
        month=data.month,
        status=PeriodStatus.OPEN,
        custom_data=normalized_custom_data,
    )
    session.add(period)
    await _commit_or_conflict(session, entity="AccountingPeriod")
    await session.refresh(period)
    return period


async def list_periods(session: AsyncSession) -> Sequence[AccountingPeriod]:
    require_permission("ledger.period.read")
    result = await session.execute(
        select(AccountingPeriod).order_by(AccountingPeriod.year, AccountingPeriod.month)
    )
    return result.scalars().all()


async def load_period_unchecked(session: AsyncSession, period_id: uuid.UUID) -> AccountingPeriod:
    result = await session.execute(select(AccountingPeriod).where(AccountingPeriod.id == period_id))
    period = result.scalar_one_or_none()
    if period is None:
        raise NotFoundError("AccountingPeriod", period_id)
    return period


async def get_period(session: AsyncSession, period_id: uuid.UUID) -> AccountingPeriod:
    require_permission("ledger.period.read")
    return await load_period_unchecked(session, period_id)


async def close_period(session: AsyncSession, period_id: uuid.UUID) -> AccountingPeriod:
    """Close a period. `SELECT ... FOR UPDATE` is the R4 lock — see

    `_resolve_and_lock_period`'s docstring for the race analysis from the
    posting side.

    Idempotent: closing an already-closed period is a no-op returning the
    period unchanged rather than a 409. Week 2 has no reopen workflow (out
    of scope per the ADR), so there is no conflicting state transition to
    reject here — a repeat close request is simply satisfied twice.
    """
    require_permission("ledger.period.close")
    result = await session.execute(
        select(AccountingPeriod).where(AccountingPeriod.id == period_id).with_for_update()
    )
    period = result.scalar_one_or_none()
    if period is None:
        raise NotFoundError("AccountingPeriod", period_id)
    if period.status is PeriodStatus.OPEN:
        period.status = PeriodStatus.CLOSED
        await session.commit()
        await session.refresh(period)
    return period


# ---------------------------------------------------------------------------
# Journal entries
# ---------------------------------------------------------------------------


async def post_journal_entry(session: AsyncSession, data: JournalEntryCreate) -> JournalEntry:
    """Non-committing core of journal-entry creation (ADR-003 R1).

    Validates balance, locks the target period (R4), allocates the gapless
    entry number (R2), builds the entry + its lines, and `flush()`es —
    **never commits or rolls back**. Normative rule (ADR-003 R1): "the
    transaction is owned by whoever opened it" — the HTTP route
    (`create_journal_entry` below), the posting engine's SAVEPOINT
    (`ledger.posting.handle_posting_event`), or a future job all decide
    their own commit/rollback boundary around this call.

    Raises `DomainValidationError`/`PeriodNotOpenError` (fast-fail, before
    any write) exactly as the pre-refactor `create_journal_entry` did; those
    are unchanged for both callers.
    """
    company_id = require_current_company_id()
    functional_currency = await get_company_functional_currency(session, company_id)
    for currency_code in {line.currency_code for line in data.lines}:
        if currency_code != functional_currency:
            await ensure_active_currency(session, currency_code)

    _validate_lines(data.lines, functional_currency=functional_currency)
    account_ids = {line.account_id for line in data.lines}
    await _ensure_accounts_belong_to_company(session, company_id, account_ids)
    if data.source_type is None:
        # ADR-008 R5/R11: only manual entries (no source event) are subject
        # to the control-account restriction — rule-driven postings
        # (`source_type` set, by internal callers only — see
        # `JournalEntryCreateRequest`) are exactly how control accounts are
        # meant to move.
        await _reject_control_account_lines(session, company_id, account_ids)

    custom_data: dict[str, Any] = data.custom_data
    if data.source_type is None or data.custom_data:
        custom_data = await validate_and_normalize_custom_data(
            session,
            entity_type=CustomFieldEntityType.JOURNAL_ENTRY,
            raw_custom_data=data.custom_data,
            is_create=True,
        )

    period = await _resolve_and_lock_period(session, company_id, data.entry_date)
    entry_no = await _allocate_entry_no(session, company_id, data.entry_date.year)

    entry = JournalEntry(
        company_id=company_id,
        entry_no=entry_no,
        entry_date=data.entry_date,
        period_id=period.id,
        source_type=data.source_type,
        source_id=data.source_id,
        reversal_of_id=None,
        custom_data=custom_data,
    )
    entry.lines = _build_lines(company_id, data.lines, entry_date=data.entry_date)
    session.add(entry)
    await session.flush()
    return entry


async def create_journal_entry(session: AsyncSession, data: JournalEntryCreate) -> JournalEntry:
    """HTTP-facing wrapper: `post_journal_entry` core + commit/409 semantics.

    ADR-003 R1: this is a *thin* wrapper — same conflict-handling behavior
    as Week 2, so the API contract (and all Week 2 tests) are unaffected by
    the R1 refactor. The posting engine calls the core (`post_journal_entry`)
    directly and never this wrapper, because it owns its own (SAVEPOINT)
    transaction boundary instead.

    Diff-review fix: the try/except must wrap `post_journal_entry` itself,
    not just the later `commit()` — `post_journal_entry`'s own `flush()`
    can raise `IntegrityError` on its own (e.g. a duplicate
    `(company_id, source_type, source_id)` submitted directly through this
    HTTP path). `_commit_or_conflict` alone only ever saw exceptions from
    `session.commit()`; a flush-time failure bypassed it entirely and
    surfaced as an unhandled 500 instead of the promised 409.
    """
    require_permission("ledger.journal_entry.create")
    try:
        entry = await post_journal_entry(session, data)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("JournalEntry violates a uniqueness or reference constraint") from exc
    await session.refresh(entry, attribute_names=["lines"])
    return entry


async def load_journal_entry_unchecked(
    session: AsyncSession,
    entry_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> JournalEntry:
    stmt = (
        select(JournalEntry)
        .where(JournalEntry.id == entry_id)
        .options(selectinload(JournalEntry.lines))
    )
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    entry = result.scalar_one_or_none()
    if entry is None:
        raise NotFoundError("JournalEntry", entry_id)
    return entry


async def get_journal_entry(session: AsyncSession, entry_id: uuid.UUID) -> JournalEntry:
    require_permission("ledger.journal_entry.read")
    return await load_journal_entry_unchecked(session, entry_id)


async def list_journal_entries(session: AsyncSession) -> Sequence[JournalEntry]:
    require_permission("ledger.journal_entry.read")
    result = await session.execute(
        select(JournalEntry)
        .options(selectinload(JournalEntry.lines))
        .order_by(JournalEntry.entry_no)
    )
    return result.scalars().all()


async def _post_reversal(session: AsyncSession, entry_id: uuid.UUID) -> JournalEntry:
    """Non-committing core of ADR-005 R3 reversal creation (ADR-003 R1).

    Same "never commit" contract as `post_journal_entry` — extracted so
    both `reverse_journal_entry` (HTTP wrapper, below) and any future
    non-HTTP caller (e.g. a posting-engine reversal path) can reuse it
    without owning the transaction boundary themselves.

    `entry_date` choice: the reversal is dated *today* (the day the
    correction is made), not backdated into the original entry's period —
    the original period may well be closed by the time someone notices the
    mistake (that is, in fact, the common real-world trigger for wanting a
    reversal in the first place), and ADR-005's period model has no reopen
    workflow. Dating the reversal "as of discovery" also matches standard
    accounting practice for correcting entries. This means reversing an
    entry requires an *open* period for today's year/month to already
    exist, same as any other posting — documented as a judgment call in the
    Week 2 completion report (the brief left this an open choice).

    `source_type`/`source_id` are deliberately left `None` on the reversal
    (diff-review fix), never copied from `original` — migration 0003's
    `uq_journal_entries_source` is scoped to `(company_id, source_type,
    source_id)`, so copying the original's non-null source would make the
    reversal collide with the very entry it reverses (they'd share the same
    triple) and every reversal of an event-sourced entry would fail with a
    unique-violation, defeating ADR-005 R3's "reversal is the only
    correction mechanism" for any entry the posting engine ever created.
    No traceability is lost: `reversal_of_id` already links the reversal to
    `original`, and `original.source_type`/`original.source_id` are reached
    by following that FK — a reversal has no source *event* of its own (a
    human/service action triggered it directly, not a replayed event), so
    `None` here is also the semantically honest value, matching the partial
    index's own `WHERE source_type IS NOT NULL` exclusion for exactly this
    "no source event" case (the same reasoning already applied to manual,
    non-event-sourced entries).
    """
    company_id = require_current_company_id()
    original = await load_journal_entry_unchecked(session, entry_id, for_update=True)

    if original.reversal_of_id is not None:
        raise ReversalNotAllowedError(
            f"JournalEntry {entry_id} is itself a reversal entry and cannot be reversed"
        )

    already_reversed = await session.execute(
        select(JournalEntry.id).where(JournalEntry.reversal_of_id == original.id)
    )
    if already_reversed.scalar_one_or_none() is not None:
        raise ReversalNotAllowedError(f"JournalEntry {entry_id} has already been reversed")

    # ADR-008 R16: unconditional — even an event-sourced entry that posted
    # to a control account (e.g. receivables' AR/Revenue postings) cannot
    # be reversed through this generic path; it must go through that
    # module's own correction path (invoice/payment void). Checked against
    # the *original* entry's accounts, regardless of `original.source_type`
    # — this is what closes the bypass `POST /journal-entries/{id}/reverse`
    # left open even after R11's public-DTO fix, since this function builds
    # its lines directly and never goes through `post_journal_entry`'s own
    # (source_type-conditional) check.
    await _reject_control_account_lines(
        session, company_id, {line.account_id for line in original.lines}
    )

    total_debit = sum((line.debit for line in original.lines), Decimal("0"))
    await verify_workflow_approval(
        session,
        entity_type=WorkflowEntityType.JOURNAL_ENTRY,
        entity_id=original.id,
        transition=WorkflowTransition.REVERSE,
        amount=total_debit,
    )

    reversal_date = date.today()
    period = await _resolve_and_lock_period(session, company_id, reversal_date)
    entry_no = await _allocate_entry_no(session, company_id, reversal_date.year)

    swapped_inputs = [
        JournalLineCreate(
            account_id=line.account_id,
            currency_code=line.currency_code,
            txn_debit=line.txn_debit,
            txn_credit=line.txn_credit,
            debit=line.debit,
            credit=line.credit,
            exchange_rate=line.exchange_rate,
            rate_date=line.rate_date,
        )
        for line in original.lines
    ]

    reversal = JournalEntry(
        company_id=company_id,
        entry_no=entry_no,
        entry_date=reversal_date,
        period_id=period.id,
        source_type=None,
        source_id=None,
        reversal_of_id=original.id,
        custom_data={},
    )
    reversal.lines = _build_lines(company_id, swapped_inputs, entry_date=reversal_date, swap=True)
    session.add(reversal)
    await session.flush()
    return reversal


async def reverse_journal_entry(session: AsyncSession, entry_id: uuid.UUID) -> JournalEntry:
    """HTTP-facing wrapper around `_post_reversal` — commit/409 semantics,

    same pattern as `create_journal_entry` (ADR-003 R1), including that
    diff-review fix: the try/except wraps `_post_reversal` itself, not just
    the later `commit()`, so an `IntegrityError` from `_post_reversal`'s own
    `flush()` still gets translated to a 409 instead of bypassing conflict
    handling and surfacing as an unhandled 500.
    """
    require_permission("ledger.journal_entry.reverse")
    try:
        reversal = await _post_reversal(session, entry_id)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "JournalEntry (reversal) violates a uniqueness or reference constraint"
        ) from exc
    await session.refresh(reversal, attribute_names=["lines"])
    return reversal


# ---------------------------------------------------------------------------
# Trial balance (ADR-005 Decision 4 — computed on the fly, no snapshot table)
# ---------------------------------------------------------------------------


async def get_trial_balance(
    session: AsyncSession, *, period_id: uuid.UUID | None = None
) -> list[TrialBalanceLine]:
    """Aggregate `journal_lines` by account, in the functional currency.

    Query parameter design (ADR-005 P3, left to implementation): supports
    exactly the two modes the brief asks for — `period_id=None` aggregates
    the company's entire journal history, `period_id=<uuid>` restricts to
    one accounting period. A date-range filter was considered and dropped
    for Week 2 scope (no stated caller needs it yet, and `period_id` already
    covers the month-end trial balance workflow that matters at Phase 1);
    revisit if/when a caller needs an arbitrary as-of-date report.

    `company_id` is filtered explicitly on *both* `JournalEntry` and
    `_ACCOUNTS` (rather than relying solely on the automatic
    `do_orm_execute` tenant filter) — diff-review fix: this predicate used
    to only cover `JournalEntry`, and the docstring claimed the `_ACCOUNTS`
    half existed when it didn't. `JournalLine.account_id` has only a plain
    (cross-company) foreign key to `accounts.id` — the application-layer
    `_ensure_accounts_belong_to_company` check normally prevents a line from
    ever referencing another company's account, but this query's
    FROM-clause anchor is a plain `sqlalchemy.table()` reference to
    `accounts`, not an ORM-mapped, `TenantScopedMixin`-registered class (see
    module docstring on why), so it is NOT covered by the automatic
    `do_orm_execute` tenant filter the way `JournalEntry`/`JournalLine`
    (still ORM-mapped) are. Filtering `_ACCOUNTS.c.company_id` explicitly
    closes that gap for any bypass writer that skips the application-layer
    check — the same defense-in-depth doctrine `_ensure_accounts_belong_to_company`
    itself already applies at write time, now also applied at read time.
    """
    require_permission("ledger.report.read")
    company_id = require_current_company_id()
    stmt = (
        select(
            _ACCOUNTS.c.id.label("account_id"),
            _ACCOUNTS.c.code.label("account_code"),
            _ACCOUNTS.c.name.label("account_name"),
            _ACCOUNTS.c.type.label("account_type"),
            func.coalesce(func.sum(JournalLine.debit), 0).label("total_debit"),
            func.coalesce(func.sum(JournalLine.credit), 0).label("total_credit"),
        )
        .select_from(JournalLine)
        .join(JournalEntry, JournalLine.entry_id == JournalEntry.id)
        .join(_ACCOUNTS, JournalLine.account_id == _ACCOUNTS.c.id)
        .where(JournalEntry.company_id == company_id, _ACCOUNTS.c.company_id == company_id)
        .group_by(_ACCOUNTS.c.id, _ACCOUNTS.c.code, _ACCOUNTS.c.name, _ACCOUNTS.c.type)
        .order_by(_ACCOUNTS.c.code)
    )
    if period_id is not None:
        stmt = stmt.where(JournalEntry.period_id == period_id)

    result = await session.execute(stmt)
    return [
        TrialBalanceLine(
            account_id=row.account_id,
            account_code=row.account_code,
            account_name=row.account_name,
            account_type=row.account_type,
            total_debit=row.total_debit,
            total_credit=row.total_credit,
        )
        for row in result.all()
    ]


# ---------------------------------------------------------------------------
# Date-range & audit register queries for localization reporting plugins (ADR-019)
# ---------------------------------------------------------------------------


async def get_journal_entry_id_by_source_unchecked(
    session: AsyncSession,
    *,
    source_type: str,
    source_id: uuid.UUID,
) -> uuid.UUID | None:
    """Resolve a posted journal entry ID by idempotency `(company_id, source_type, source_id)`."""
    company_id = require_current_company_id()
    result = await session.execute(
        select(JournalEntry.id).where(
            JournalEntry.company_id == company_id,
            JournalEntry.source_type == source_type,
            JournalEntry.source_id == source_id,
        )
    )
    return result.scalar_one_or_none()


async def get_account_balances_in_range_unchecked(
    session: AsyncSession,
    *,
    start_date: date | None,
    end_date: date,
) -> list[AccountBalanceRow]:
    """Compute opening (before `start_date`) and in-range totals in a single snapshot SELECT."""
    company_id = require_current_company_id()
    if start_date is not None and end_date < start_date:
        raise DomainValidationError(
            f"end_date ({end_date}) cannot precede start_date ({start_date})"
        )

    zero = sa_cast(0, AMOUNT)
    eligible_lines = (
        select(
            JournalLine.account_id.label("account_id"),
            JournalLine.debit.label("debit"),
            JournalLine.credit.label("credit"),
            JournalEntry.entry_date.label("entry_date"),
        )
        .select_from(JournalLine)
        .join(JournalEntry, JournalLine.entry_id == JournalEntry.id)
        .where(
            JournalLine.company_id == company_id,
            JournalEntry.company_id == company_id,
            JournalEntry.entry_date <= end_date,
        )
        .subquery("eligible_gl_lines")
    )

    opening_debit_expr: Any
    opening_credit_expr: Any
    period_debit_expr: Any
    period_credit_expr: Any
    if start_date is not None:
        opening_debit_expr = func.coalesce(
            func.sum(
                case((eligible_lines.c.entry_date < start_date, eligible_lines.c.debit), else_=zero)
            ),
            zero,
        )
        opening_credit_expr = func.coalesce(
            func.sum(
                case(
                    (eligible_lines.c.entry_date < start_date, eligible_lines.c.credit),
                    else_=zero,
                )
            ),
            zero,
        )
        period_debit_expr = func.coalesce(
            func.sum(
                case(
                    (eligible_lines.c.entry_date >= start_date, eligible_lines.c.debit), else_=zero
                )
            ),
            zero,
        )
        period_credit_expr = func.coalesce(
            func.sum(
                case(
                    (eligible_lines.c.entry_date >= start_date, eligible_lines.c.credit),
                    else_=zero,
                )
            ),
            zero,
        )
    else:
        opening_debit_expr = zero
        opening_credit_expr = zero
        period_debit_expr = func.coalesce(func.sum(eligible_lines.c.debit), zero)
        period_credit_expr = func.coalesce(func.sum(eligible_lines.c.credit), zero)

    stmt = (
        select(
            _ACCOUNTS.c.id.label("account_id"),
            _ACCOUNTS.c.code.label("account_code"),
            _ACCOUNTS.c.name.label("account_name"),
            _ACCOUNTS.c.type.label("account_type"),
            opening_debit_expr.label("opening_debit"),
            opening_credit_expr.label("opening_credit"),
            period_debit_expr.label("period_debit"),
            period_credit_expr.label("period_credit"),
        )
        .select_from(_ACCOUNTS)
        .outerjoin(eligible_lines, _ACCOUNTS.c.id == eligible_lines.c.account_id)
        .where(_ACCOUNTS.c.company_id == company_id)
        .group_by(_ACCOUNTS.c.id, _ACCOUNTS.c.code, _ACCOUNTS.c.name, _ACCOUNTS.c.type)
        .order_by(_ACCOUNTS.c.code)
    )

    rows = (await session.execute(stmt)).all()
    return [
        AccountBalanceRow(
            account_id=row.account_id,
            account_code=row.account_code,
            account_name=row.account_name,
            account_type=str(
                row.account_type.value if hasattr(row.account_type, "value") else row.account_type
            ).lower(),
            opening_debit=row.opening_debit,
            opening_credit=row.opening_credit,
            period_debit=row.period_debit,
            period_credit=row.period_credit,
            closing_debit=row.opening_debit + row.period_debit,
            closing_credit=row.opening_credit + row.period_credit,
        )
        for row in rows
    ]


async def list_general_ledger_lines_unchecked(
    session: AsyncSession,
    *,
    start_date: date,
    end_date: date,
    account_code: str | None = None,
) -> list[GeneralLedgerLineRow]:
    """List posted journal lines within `[start_date, end_date]` ordered for ledger audit export."""
    company_id = require_current_company_id()
    if end_date < start_date:
        raise DomainValidationError(
            f"end_date ({end_date}) cannot precede start_date ({start_date})"
        )

    stmt = (
        select(
            JournalEntry.id.label("entry_id"),
            JournalEntry.entry_no,
            JournalEntry.entry_date,
            JournalEntry.source_type,
            JournalEntry.source_id,
            JournalEntry.reversal_of_id,
            JournalLine.line_no,
            _ACCOUNTS.c.id.label("account_id"),
            _ACCOUNTS.c.code.label("account_code"),
            _ACCOUNTS.c.name.label("account_name"),
            _ACCOUNTS.c.type.label("account_type"),
            JournalLine.debit,
            JournalLine.credit,
            JournalEntry.custom_data,
        )
        .select_from(JournalLine)
        .join(JournalEntry, JournalLine.entry_id == JournalEntry.id)
        .join(_ACCOUNTS, JournalLine.account_id == _ACCOUNTS.c.id)
        .where(
            JournalEntry.company_id == company_id,
            JournalLine.company_id == company_id,
            _ACCOUNTS.c.company_id == company_id,
            JournalEntry.entry_date >= start_date,
            JournalEntry.entry_date <= end_date,
        )
        .order_by(
            _ACCOUNTS.c.code,
            JournalEntry.entry_date,
            JournalEntry.entry_no,
            JournalLine.line_no,
        )
    )
    if account_code is not None:
        stmt = stmt.where(_ACCOUNTS.c.code == account_code.strip())

    rows = (await session.execute(stmt)).all()
    return [
        GeneralLedgerLineRow(
            entry_id=row.entry_id,
            entry_no=row.entry_no,
            entry_date=row.entry_date,
            source_type=row.source_type,
            source_id=row.source_id,
            reversal_of_id=row.reversal_of_id,
            line_no=row.line_no,
            account_id=row.account_id,
            account_code=row.account_code,
            account_name=row.account_name,
            account_type=str(
                row.account_type.value if hasattr(row.account_type, "value") else row.account_type
            ).lower(),
            debit=row.debit,
            credit=row.credit,
            custom_data=dict(row.custom_data or {}),
        )
        for row in rows
    ]
