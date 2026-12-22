"""Posting engine — turns business events into balanced journal entries (ADR-003).

Lives in `ledger` (not `core`) per ADR-003 Decision 1: `core` must never
import business modules (import-linter contract), and turning events into
entries is ledger's own domain competence — it already owns entry creation,
periods, and numbering. Publishers (`sales`, future `receivables`) know
nothing about this module; they just call `app.core.events.publish`.
`app.core.events` itself knows nothing about `ledger` either — it dispatches
to whatever registered `event_type -> handler` mapping exists, which is
exactly the decoupling ADR-004 Decision 3 is built on.

Rule format (ADR-003 Decision 2): declarative, in code, referencing accounts
by `code` — resolved to this posting company's actual `accounts.id` at
posting time via a lightweight `sqlalchemy.table()` Core reference (same
pattern as `ledger.service._ACCOUNTS`; not an import of
`masterdata.models.Account`, which would cross the module-independence
boundary import-linter enforces).

Idempotency (ADR-003 Decision 3 / R2): duplicate delivery of the same
`(company_id, source_type, source_id)` is a DB-enforced no-op via migration
0003's partial unique index (`uq_journal_entries_source`), caught here
inside a `SAVEPOINT` so only the duplicate insert rolls back — never the
publisher's whole transaction.

Week 5: `sales.goods_shipped` is the first real posting event (ADR-007)
---------------------------------------------------------------------------
Week 3's `test.synthetic_sale` self-validation event — a synthetic,
self-contained stand-in whose only job was to prove the full pipeline works
end to end (publish -> outbox write -> handler dispatch -> rule lookup ->
per-company account resolution -> balanced journal entry -> idempotent
re-delivery) — is retired in this deploy: its schema, rule, and event_type
constant are deleted outright, not merely superseded (ADR-007 "Synthetic
event retirement"; see migration 0005's R1 for how already-outboxed rows of
that event_type are neutralized rather than left to poison replay forever).
`sales.goods_shipped` (published by `sales.service.ship_order`) takes its
place as the first posting rule driven by a real business event: debit
`5000 COGS` / credit `1300 Inventory`, amount = the event's `total_cost`.

`GoodsShippedPayload` is defined here, not in `sales.events` (where
`sales.order_confirmed`'s `SalesOrderConfirmedPayload` lives) — a deliberate
asymmetry, not an inconsistency: `sales.order_confirmed` has zero
subscribers and its schema is purely descriptive of what sales did.
`sales.goods_shipped` has two subscribers (`inventory`, this module) and
this module additionally needs the payload shape at rule-definition time
(`POSTING_RULES`'s `amount_field="total_cost"` reads a key that must exist
on whatever schema gets registered for this event_type) — so the schema
lives next to the rule that consumes it, exactly as `SyntheticSalePayload`
used to live next to its own rule. `sales.service.ship_order` never imports
this class: it publishes a plain `dict` shaped to match it, and
`app.core.events.publish` validates that dict against whichever schema
`app.main` registered for `"sales.goods_shipped"` (this one) — the
independence boundary holds because the *string* `event_type` is the only
thing both modules need to agree on, never a shared Python type.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import column as sa_column
from sqlalchemy import select
from sqlalchemy import table as sa_table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import EventHandler
from app.core.exceptions import DomainValidationError
from app.core.fx import get_company_functional_currency
from app.core.tenancy import require_current_company_id
from app.modules.ledger.schemas import JournalEntryCreate, JournalLineCreate
from app.modules.ledger.service import post_journal_entry

logger = logging.getLogger(__name__)

# Same Core-level reference pattern as `ledger.service._ACCOUNTS` — see that
# module's docstring for why this is not an import of
# `masterdata.models.Account`.
_ACCOUNTS = sa_table(
    "accounts",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("code"),
)


@dataclass(frozen=True)
class PostingRule:
    """One debit/credit pair a posting rule contributes to the journal entry.

    `amount_field` names the field in the event's (validated) payload model
    to read the line amount from.
    """

    debit_account_code: str
    credit_account_code: str
    amount_field: str


class PostingRuleNotFoundError(DomainValidationError):
    """No `PostingRule`s are registered for an event's `event_type`.

    ADR-003's normative posting flow: "an event with no valid posting
    configuration cannot half-succeed" — raising here aborts the whole
    publishing transaction (the event's business write included), it never
    silently drops the event.
    """


class AccountResolutionError(DomainValidationError):
    """A posting rule's account `code` has no matching account for this company.

    ADR-003 Decision 2: "missing account = the whole business transaction
    aborts" — kernel posting rules assume every company has seeded the
    standard chart-of-account codes documented below.
    """


# ---------------------------------------------------------------------------
# Standard chart-of-account codes the kernel rules assume (ADR-003 Action
# Item 4). Companies that want kernel-posted entries must seed accounts with
# these codes. Documented here, next to the rules that depend on them, since
# there is no seed-data module yet to own this list.
#
#   1000  Cash                (asset)     -- receivables.payment_received/_voided (ADR-008)
#   1100  Accounts Receivable (asset)     -- receivables.invoice_issued/_voided (ADR-008)
#                                             — also the one kernel-mandated
#                                             control account (ADR-008 R5/R11,
#                                             `ledger.service
#                                             .KERNEL_CONTROL_ACCOUNT_CODES`):
#                                             protected from manual entries
#                                             and manual reversal.
#   4000  Revenue             (revenue)   -- receivables.invoice_issued/_voided (ADR-008)
#   5000  COGS                (expense)   -- sales.goods_shipped (ADR-007)
#   1300  Inventory           (asset)     -- sales.goods_shipped / purchase.goods_received
#   1310  Work in Process     (asset)     -- mrp material/production events (ADR-017)
#   2000  Accounts Payable    (liability) -- payables bills/payments (Phase 3 / ADR-015)
#   2110  Accrued Purchases   (liability) -- purchase.goods_received GR/IR clearing (ADR-014)
#   5110  Purchase Price Variance (expense) -- costing PPV clearing & revaluation (ADR-016)
#   7130  Realized FX Gain    (revenue)   -- realized exchange gains on AR/AP/GR-IR (ADR-021)
#   7530  Realized FX Loss    (expense)   -- realized exchange losses on AR/AP/GR-IR (ADR-021)
#   7135  Unrealized FX Gain  (revenue)   -- period-end FX revaluation gains (ADR-021)
#   7535  Unrealized FX Loss  (expense)   -- period-end FX revaluation losses (ADR-021)
# ---------------------------------------------------------------------------

GOODS_SHIPPED_EVENT_TYPE = "sales.goods_shipped"
GOODS_RECEIVED_EVENT_TYPE = "purchase.goods_received"

# ADR-008: receivables' four posting events. Same "string is the only
# shared contract" pattern as `GOODS_SHIPPED_EVENT_TYPE` above — these
# literals are independently declared in `app.modules.receivables.events`
# too (never imported from there; see that module's docstring).
RECEIVABLES_INVOICE_ISSUED_EVENT_TYPE = "receivables.invoice_issued"
RECEIVABLES_INVOICE_VOIDED_EVENT_TYPE = "receivables.invoice_voided"
RECEIVABLES_PAYMENT_RECEIVED_EVENT_TYPE = "receivables.payment_received"
RECEIVABLES_PAYMENT_VOIDED_EVENT_TYPE = "receivables.payment_voided"
RECEIVABLES_FX_REALIZED_POSTED_EVENT_TYPE = "receivables.fx_realized_posted"

PAYABLES_BILL_ISSUED_EVENT_TYPE = "payables.bill_issued"
PAYABLES_BILL_VOIDED_EVENT_TYPE = "payables.bill_voided"
PAYABLES_PAYMENT_ISSUED_EVENT_TYPE = "payables.payment_issued"
PAYABLES_PAYMENT_VOIDED_EVENT_TYPE = "payables.payment_voided"
PAYABLES_FX_REALIZED_POSTED_EVENT_TYPE = "payables.fx_realized_posted"

COSTING_LANDED_COST_POSTED_EVENT_TYPE = "costing.landed_cost_posted"
COSTING_LANDED_COST_VOIDED_EVENT_TYPE = "costing.landed_cost_voided"
COSTING_PPV_UNFAVORABLE_POSTED_EVENT_TYPE = "costing.ppv_unfavorable_posted"
COSTING_PPV_UNFAVORABLE_VOIDED_EVENT_TYPE = "costing.ppv_unfavorable_voided"
COSTING_PPV_FAVORABLE_POSTED_EVENT_TYPE = "costing.ppv_favorable_posted"
COSTING_PPV_FAVORABLE_VOIDED_EVENT_TYPE = "costing.ppv_favorable_voided"
COSTING_REVALUATION_UP_POSTED_EVENT_TYPE = "costing.revaluation_up_posted"
COSTING_REVALUATION_UP_VOIDED_EVENT_TYPE = "costing.revaluation_up_voided"
COSTING_REVALUATION_DOWN_POSTED_EVENT_TYPE = "costing.revaluation_down_posted"
COSTING_REVALUATION_DOWN_VOIDED_EVENT_TYPE = "costing.revaluation_down_voided"

MRP_MATERIAL_ISSUED_EVENT_TYPE = "mrp.material_issued"
MRP_MATERIAL_RETURNED_EVENT_TYPE = "mrp.material_returned"
MRP_PRODUCTION_RECEIVED_EVENT_TYPE = "mrp.production_received"


class GoodsShippedLine(BaseModel):
    """One shipped line's cost detail — kept in the payload alongside the
    total (ADR-007 "per-line `unit_cost` + total `total_cost` payload
    redundancy is deliberate") so the entry is derivable from the event
    alone, forever, without re-querying `products.standard_cost` at replay
    time (a product's standard cost can change after the fact).
    """

    product_id: uuid.UUID
    qty: Decimal
    unit_cost: Decimal


class GoodsShippedPayload(BaseModel):
    """Payload contract for `sales.goods_shipped` (ADR-007). See module
    docstring for why this schema is defined here rather than in
    `sales.events`.
    """

    company_id: uuid.UUID
    source_id: uuid.UUID
    order_no: str
    lines: list[GoodsShippedLine]
    total_cost: Decimal
    shipped_at: datetime


class GoodsReceivedLine(BaseModel):
    """One received PO line's cost detail for `purchase.goods_received` (ADR-014 / ADR-021)."""

    product_id: uuid.UUID
    qty: Decimal
    unit_cost: Decimal
    line_cost: Decimal | None = None


class GoodsReceivedPayload(BaseModel):
    """Payload contract for `purchase.goods_received` (ADR-014 / ADR-021)."""

    company_id: uuid.UUID
    source_id: uuid.UUID
    order_no: str
    supplier_id: uuid.UUID
    lines: list[GoodsReceivedLine]
    total_cost: Decimal
    received_at: datetime
    currency_code: str | None = None
    txn_total: Decimal | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None


# ADR-008: receivables' four payload schemas. Defined here rather than in
# `receivables.events`, same asymmetry `GoodsShippedPayload` established —
# each schema needs to sit next to the rule that consumes it
# (`amount_field` reads a key that must exist on the shape registered for
# that event_type). `receivables.service` never imports these; it publishes
# plain dicts shaped to match, exactly like `sales.service.ship_order` does
# for `GoodsShippedPayload`.
#
# Every field is required (ADR-008 R1/R3): `source_id` feeds
# `uq_journal_entries_source`'s idempotency key, and `event_date` is the
# field `handle_posting_event`'s entry-date resolution already recognizes
# (checked before the `shipped_at` fallback) — set by the publisher to
# `invoice_date` / `received_at`'s date / the void date respectively. Note
# that a void event's `source_id` equals the *original* document's id: this
# is safe because the idempotency key includes `source_type` (the
# event_type string), so issue and void of the same invoice are distinct
# keys, while replaying either individually stays a no-op.


class InvoiceIssuedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    invoice_no: str
    order_id: uuid.UUID
    customer_id: uuid.UUID
    total: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_total: Decimal | None = None


class InvoiceVoidedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    invoice_no: str
    total: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_total: Decimal | None = None


class PaymentReceivedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    payment_no: str
    customer_id: uuid.UUID
    amount: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_amount: Decimal | None = None


class PaymentVoidedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    payment_no: str
    amount: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_amount: Decimal | None = None


class VendorBillIssuedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    bill_no: str
    order_id: uuid.UUID
    supplier_id: uuid.UUID
    total: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_total: Decimal | None = None
    receipt_functional_total: Decimal | None = None


class VendorBillVoidedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    bill_no: str
    total: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_total: Decimal | None = None
    receipt_functional_total: Decimal | None = None


class VendorPaymentIssuedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    payment_no: str
    supplier_id: uuid.UUID
    amount: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_amount: Decimal | None = None


class VendorPaymentVoidedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    payment_no: str
    amount: Decimal
    currency_code: str | None = None
    exchange_rate: Decimal = Decimal("1")
    rate_date: date | None = None
    functional_amount: Decimal | None = None


class RealizedFxPostedPayload(BaseModel):
    """Payload contract for realized FX gain/loss on AR/AP allocation (ADR-021)."""

    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    payment_id: uuid.UUID
    request_ref: str
    currency_code: str
    realized_fx_gain_loss: Decimal


class CostAdjustmentPostingPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    event_date: date
    adjustment_no: str
    product_id: uuid.UUID
    order_id: uuid.UUID | None = None
    amount: Decimal


class MaterialMoveLine(BaseModel):
    """One component line in an MRP material issue or return event (ADR-017)."""

    product_id: uuid.UUID
    qty: Decimal
    unit_cost: Decimal
    line_cost: Decimal


class MaterialIssuedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    wo_id: uuid.UUID
    wo_no: str
    event_date: date
    lines: list[MaterialMoveLine]
    total_cost: Decimal


class MaterialReturnedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    wo_id: uuid.UUID
    wo_no: str
    event_date: date
    lines: list[MaterialMoveLine]
    total_cost: Decimal


class ProductionReceivedPayload(BaseModel):
    company_id: uuid.UUID
    source_id: uuid.UUID
    wo_id: uuid.UUID
    wo_no: str
    product_id: uuid.UUID
    qty: Decimal
    unit_cost: Decimal
    total_cost: Decimal
    received_at: datetime


POSTING_RULES: dict[str, list[PostingRule]] = {
    GOODS_SHIPPED_EVENT_TYPE: [
        PostingRule(
            debit_account_code="5000",
            credit_account_code="1300",
            amount_field="total_cost",
        ),
    ],
    # ADR-014 Decision 3: two-stage GR/IR goods receipt accrual.
    GOODS_RECEIVED_EVENT_TYPE: [
        PostingRule(
            debit_account_code="1300",
            credit_account_code="2110",
            amount_field="total_cost",
        ),
    ],
    # ADR-008 Decision 1: revenue recognized at invoice issue.
    RECEIVABLES_INVOICE_ISSUED_EVENT_TYPE: [
        PostingRule(debit_account_code="1100", credit_account_code="4000", amount_field="total"),
    ],
    # ADR-008 Decision 4: void is a rule-driven contra entry, not a
    # `ledger` manual reversal — the accounts flip relative to issue.
    RECEIVABLES_INVOICE_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="4000", credit_account_code="1100", amount_field="total"),
    ],
    # ADR-008 Decision 2: receipt-time AR relief for the full receipt
    # amount; which invoice(s) it settles is subledger bookkeeping that
    # posts nothing.
    RECEIVABLES_PAYMENT_RECEIVED_EVENT_TYPE: [
        PostingRule(debit_account_code="1000", credit_account_code="1100", amount_field="amount"),
    ],
    RECEIVABLES_PAYMENT_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="1100", credit_account_code="1000", amount_field="amount"),
    ],
    # ADR-015 Decision 1 / Decision 4: two-stage GR/IR clearing -> 2000 AP.
    PAYABLES_BILL_ISSUED_EVENT_TYPE: [
        PostingRule(debit_account_code="2110", credit_account_code="2000", amount_field="total"),
    ],
    PAYABLES_BILL_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="2000", credit_account_code="2110", amount_field="total"),
    ],
    # ADR-015 Decision 2 / Decision 4: outgoing supplier payment & void.
    PAYABLES_PAYMENT_ISSUED_EVENT_TYPE: [
        PostingRule(debit_account_code="2000", credit_account_code="1000", amount_field="amount"),
    ],
    PAYABLES_PAYMENT_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="1000", credit_account_code="2000", amount_field="amount"),
    ],
    # ADR-016 (Week 16): landed cost capitalization, PPV clearing, and inventory revaluation.
    COSTING_LANDED_COST_POSTED_EVENT_TYPE: [
        PostingRule(debit_account_code="1300", credit_account_code="2110", amount_field="amount"),
    ],
    COSTING_LANDED_COST_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="2110", credit_account_code="1300", amount_field="amount"),
    ],
    COSTING_PPV_UNFAVORABLE_POSTED_EVENT_TYPE: [
        PostingRule(debit_account_code="5110", credit_account_code="2110", amount_field="amount"),
    ],
    COSTING_PPV_UNFAVORABLE_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="2110", credit_account_code="5110", amount_field="amount"),
    ],
    COSTING_PPV_FAVORABLE_POSTED_EVENT_TYPE: [
        PostingRule(debit_account_code="2110", credit_account_code="5110", amount_field="amount"),
    ],
    COSTING_PPV_FAVORABLE_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="5110", credit_account_code="2110", amount_field="amount"),
    ],
    COSTING_REVALUATION_UP_POSTED_EVENT_TYPE: [
        PostingRule(debit_account_code="1300", credit_account_code="5110", amount_field="amount"),
    ],
    COSTING_REVALUATION_UP_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="5110", credit_account_code="1300", amount_field="amount"),
    ],
    COSTING_REVALUATION_DOWN_POSTED_EVENT_TYPE: [
        PostingRule(debit_account_code="5110", credit_account_code="1300", amount_field="amount"),
    ],
    COSTING_REVALUATION_DOWN_VOIDED_EVENT_TYPE: [
        PostingRule(debit_account_code="1300", credit_account_code="5110", amount_field="amount"),
    ],
    # ADR-017 (Week 17): WIP material issue, material return, and production receipt.
    MRP_MATERIAL_ISSUED_EVENT_TYPE: [
        PostingRule(
            debit_account_code="1310",
            credit_account_code="1300",
            amount_field="total_cost",
        ),
    ],
    MRP_MATERIAL_RETURNED_EVENT_TYPE: [
        PostingRule(
            debit_account_code="1300",
            credit_account_code="1310",
            amount_field="total_cost",
        ),
    ],
    MRP_PRODUCTION_RECEIVED_EVENT_TYPE: [
        PostingRule(
            debit_account_code="1300",
            credit_account_code="1310",
            amount_field="total_cost",
        ),
    ],
}


async def _resolve_account_ids(
    session: AsyncSession, company_id: uuid.UUID, codes: set[str]
) -> dict[str, uuid.UUID]:
    if not codes:
        return {}
    result = await session.execute(
        select(_ACCOUNTS.c.code, _ACCOUNTS.c.id).where(
            _ACCOUNTS.c.company_id == company_id, _ACCOUNTS.c.code.in_(codes)
        )
    )
    found: dict[str, uuid.UUID] = {row.code: row.id for row in result.all()}
    missing = codes - found.keys()
    if missing:
        raise AccountResolutionError(
            f"company {company_id} has no account(s) with code(s) {sorted(missing)} "
            "required by posting rules — see the standard chart-of-account codes "
            "documented in ledger.posting (ADR-003 Decision 2)"
        )
    return found


def _is_source_conflict(exc: IntegrityError) -> bool:
    """True iff `exc` is the `uq_journal_entries_source` unique-index conflict.

    Any other `IntegrityError` (a different constraint, a genuinely broken
    write) must NOT be swallowed here — only this one specific, expected
    "duplicate delivery" conflict is a no-op (ADR-003 R2).
    """
    orig = getattr(exc, "orig", None)
    constraint_name = getattr(orig, "constraint_name", None)
    if constraint_name:
        return str(constraint_name) == "uq_journal_entries_source"
    return "uq_journal_entries_source" in str(exc)


def _line(
    account_id: uuid.UUID,
    *,
    debit: Decimal,
    credit: Decimal,
    currency_code: str,
    txn_debit: Decimal | None = None,
    txn_credit: Decimal | None = None,
    exchange_rate: Decimal = Decimal("1"),
    rate_date: date | None = None,
) -> JournalLineCreate:
    return JournalLineCreate(
        account_id=account_id,
        currency_code=currency_code,
        txn_debit=debit if txn_debit is None else txn_debit,
        txn_credit=credit if txn_credit is None else txn_credit,
        debit=debit,
        credit=credit,
        exchange_rate=exchange_rate,
        rate_date=rate_date,
    )


async def _post_entry_idempotent(session: AsyncSession, data: JournalEntryCreate) -> None:
    company_id = require_current_company_id()
    try:
        async with session.begin_nested():
            await post_journal_entry(session, data)
    except IntegrityError as exc:
        if not _is_source_conflict(exc):
            raise
        logger.info(
            "event %s source_id=%s already posted for company %s; skipping duplicate delivery",
            data.source_type,
            data.source_id,
            company_id,
        )


async def _handle_realized_fx_event(
    session: AsyncSession,
    event_type: str,
    payload: RealizedFxPostedPayload,
    *,
    control_code: str,
) -> None:
    amount = Decimal(str(payload.realized_fx_gain_loss))
    if amount == 0:
        logger.info(
            "event %s source_id=%s has zero realized FX gain/loss; skipping journal entry",
            event_type,
            payload.source_id,
        )
        return
    company_id = require_current_company_id()
    functional_currency = await get_company_functional_currency(session, company_id)
    abs_amt = abs(amount)
    zero = Decimal("0")
    if amount > 0:
        debit_code, credit_code = control_code, "7130"
    else:
        debit_code, credit_code = "7530", control_code
    account_ids = await _resolve_account_ids(session, company_id, {debit_code, credit_code})
    lines = [
        _line(
            account_ids[debit_code],
            debit=abs_amt,
            credit=zero,
            currency_code=functional_currency,
            rate_date=payload.event_date,
        ),
        _line(
            account_ids[credit_code],
            debit=zero,
            credit=abs_amt,
            currency_code=functional_currency,
            rate_date=payload.event_date,
        ),
    ]
    await _post_entry_idempotent(
        session,
        JournalEntryCreate(
            entry_date=payload.event_date,
            source_type=event_type,
            source_id=payload.source_id,
            lines=lines,
        ),
    )


async def _handle_vendor_bill_fx_event(
    session: AsyncSession,
    event_type: str,
    payload_dict: dict[str, object],
    *,
    entry_date: date,
    is_void: bool,
) -> None:
    company_id = require_current_company_id()
    functional_currency = await get_company_functional_currency(session, company_id)
    txn_total = Decimal(str(payload_dict["total"]))
    bill_func = Decimal(
        str(
            payload_dict["functional_total"]
            if payload_dict.get("functional_total") is not None
            else txn_total
        )
    )
    rcpt_func = Decimal(
        str(
            payload_dict["receipt_functional_total"]
            if payload_dict.get("receipt_functional_total") is not None
            else bill_func
        )
    )
    if bill_func == 0 and rcpt_func == 0:
        return

    fx_diff = bill_func - rcpt_func
    line_currency = str(payload_dict.get("currency_code") or functional_currency).strip().upper()
    line_rate = Decimal(str(payload_dict.get("exchange_rate") or "1"))
    line_rate_date_raw = payload_dict.get("rate_date")
    line_rate_date = line_rate_date_raw if isinstance(line_rate_date_raw, date) else entry_date

    needed_codes = {"2110", "2000"}
    if fx_diff > 0:
        needed_codes.add("7530")
    elif fx_diff < 0:
        needed_codes.add("7130")
    account_ids = await _resolve_account_ids(session, company_id, needed_codes)
    zero = Decimal("0")

    lines: list[JournalLineCreate] = []
    if not is_void:
        # Clear 2110 at receipt functional cost
        lines.append(
            _line(
                account_ids["2110"],
                debit=rcpt_func,
                credit=zero,
                currency_code=functional_currency,
                rate_date=line_rate_date,
            )
        )
        # Recognize FX variance between receipt rate and bill rate
        if fx_diff > 0:
            lines.append(
                _line(
                    account_ids["7530"],
                    debit=fx_diff,
                    credit=zero,
                    currency_code=functional_currency,
                    rate_date=line_rate_date,
                )
            )
        elif fx_diff < 0:
            lines.append(
                _line(
                    account_ids["7130"],
                    debit=zero,
                    credit=abs(fx_diff),
                    currency_code=functional_currency,
                    rate_date=line_rate_date,
                )
            )
        # Book 2000 AP in bill currency & functional total
        lines.append(
            _line(
                account_ids["2000"],
                debit=zero,
                credit=bill_func,
                currency_code=line_currency,
                txn_debit=zero,
                txn_credit=txn_total,
                exchange_rate=line_rate,
                rate_date=line_rate_date,
            )
        )
    else:
        lines.append(
            _line(
                account_ids["2000"],
                debit=bill_func,
                credit=zero,
                currency_code=line_currency,
                txn_debit=txn_total,
                txn_credit=zero,
                exchange_rate=line_rate,
                rate_date=line_rate_date,
            )
        )
        if fx_diff > 0:
            lines.append(
                _line(
                    account_ids["7530"],
                    debit=zero,
                    credit=fx_diff,
                    currency_code=functional_currency,
                    rate_date=line_rate_date,
                )
            )
        elif fx_diff < 0:
            lines.append(
                _line(
                    account_ids["7130"],
                    debit=abs(fx_diff),
                    credit=zero,
                    currency_code=functional_currency,
                    rate_date=line_rate_date,
                )
            )
        lines.append(
            _line(
                account_ids["2110"],
                debit=zero,
                credit=rcpt_func,
                currency_code=functional_currency,
                rate_date=line_rate_date,
            )
        )

    await _post_entry_idempotent(
        session,
        JournalEntryCreate(
            entry_date=entry_date,
            source_type=event_type,
            source_id=payload_dict.get("source_id"),
            lines=lines,
        ),
    )


async def handle_posting_event(session: AsyncSession, event_type: str, payload: BaseModel) -> None:
    """Turn one event into (at most) one balanced journal entry (ADR-003 / ADR-021)."""
    if event_type == RECEIVABLES_FX_REALIZED_POSTED_EVENT_TYPE:
        assert isinstance(payload, RealizedFxPostedPayload)
        await _handle_realized_fx_event(session, event_type, payload, control_code="1100")
        return
    if event_type == PAYABLES_FX_REALIZED_POSTED_EVENT_TYPE:
        assert isinstance(payload, RealizedFxPostedPayload)
        await _handle_realized_fx_event(session, event_type, payload, control_code="2000")
        return

    rules = POSTING_RULES.get(event_type)
    if not rules:
        raise PostingRuleNotFoundError(
            f"no posting rule registered for event_type {event_type!r} — the whole "
            "business transaction aborts rather than half-posting (ADR-003 Decision 2)"
        )

    company_id = require_current_company_id()
    payload_dict = payload.model_dump()

    entry_date = payload_dict.get("event_date")
    if entry_date is None:
        occurred_at_dt = payload_dict.get("shipped_at") or payload_dict.get("received_at")
        if isinstance(occurred_at_dt, datetime):
            entry_date = occurred_at_dt.date()
    if entry_date is None:
        entry_date = date.today()

    if event_type in (PAYABLES_BILL_ISSUED_EVENT_TYPE, PAYABLES_BILL_VOIDED_EVENT_TYPE):
        await _handle_vendor_bill_fx_event(
            session,
            event_type,
            payload_dict,
            entry_date=entry_date,
            is_void=(event_type == PAYABLES_BILL_VOIDED_EVENT_TYPE),
        )
        return

    amounts = {rule.amount_field: Decimal(str(payload_dict[rule.amount_field])) for rule in rules}
    if all(amount == 0 for amount in amounts.values()):
        logger.info(
            "event %s source_id=%s has zero posting amount(s) %s; skipping journal entry "
            "(ADR-007 Decision 3 zero-cost skip)",
            event_type,
            payload_dict.get("source_id"),
            amounts,
        )
        return

    functional_currency = await get_company_functional_currency(session, company_id)

    codes = {code for rule in rules for code in (rule.debit_account_code, rule.credit_account_code)}
    account_ids = await _resolve_account_ids(session, company_id, codes)

    line_currency = str(payload_dict.get("currency_code") or functional_currency).strip().upper()
    line_rate = Decimal(str(payload_dict.get("exchange_rate") or "1"))
    line_rate_date_raw = payload_dict.get("rate_date")
    line_rate_date = line_rate_date_raw if isinstance(line_rate_date_raw, date) else entry_date

    lines: list[JournalLineCreate] = []
    zero = Decimal("0")
    for rule in rules:
        txn_amount = amounts[rule.amount_field]
        debit_account_id = account_ids[rule.debit_account_code]
        credit_account_id = account_ids[rule.credit_account_code]

        if event_type == GOODS_RECEIVED_EVENT_TYPE:
            # 1300 Inventory carries functional total_cost; 2110 carries PO currency snapshot.
            gr_txn = (
                Decimal(str(payload_dict["txn_total"]))
                if payload_dict.get("txn_total") is not None
                else txn_amount
            )
            lines.append(
                _line(
                    debit_account_id,
                    debit=txn_amount,
                    credit=zero,
                    currency_code=functional_currency,
                    rate_date=line_rate_date,
                )
            )
            lines.append(
                _line(
                    credit_account_id,
                    debit=zero,
                    credit=txn_amount,
                    currency_code=line_currency,
                    txn_debit=zero,
                    txn_credit=gr_txn,
                    exchange_rate=line_rate,
                    rate_date=line_rate_date,
                )
            )
            continue

        func_override = payload_dict.get("functional_total") or payload_dict.get(
            "functional_amount"
        )
        func_amount = Decimal(str(func_override)) if func_override is not None else txn_amount
        lines.append(
            _line(
                debit_account_id,
                debit=func_amount,
                credit=zero,
                currency_code=line_currency,
                txn_debit=txn_amount,
                txn_credit=zero,
                exchange_rate=line_rate,
                rate_date=line_rate_date,
            )
        )
        lines.append(
            _line(
                credit_account_id,
                debit=zero,
                credit=func_amount,
                currency_code=line_currency,
                txn_debit=zero,
                txn_credit=txn_amount,
                exchange_rate=line_rate,
                rate_date=line_rate_date,
            )
        )

    data = JournalEntryCreate(
        entry_date=entry_date,
        source_type=event_type,
        source_id=payload_dict.get("source_id"),
        lines=lines,
    )
    await _post_entry_idempotent(session, data)


def make_posting_handler(event_type: str) -> EventHandler:
    """Bind `event_type` into a bus-shaped handler (`(session, payload) -> None`).

    `handle_posting_event` takes `event_type` explicitly, so one function
    handles every event_type in `POSTING_RULES` — but
    `app.core.events.subscribe` expects a handler with exactly the
    `(session, payload)` signature (`EventHandler`). This factory closes
    over `event_type` to bridge the two; called once per event_type at
    startup (see `app.main`).
    """

    async def _handler(session: AsyncSession, payload: BaseModel) -> None:
        await handle_posting_event(session, event_type, payload)

    return _handler
