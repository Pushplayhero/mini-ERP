"""receivables service layer — business logic + transaction boundary (ADR-008).

Routers stay thin, same convention as every other module. Every write to a
tenant-scoped table stamps `company_id` from
`app.core.tenancy.require_current_company_id()`, never from the DTO.

Independence-boundary note (import-linter): this module must never import
`app.modules.sales`, `app.modules.masterdata`, or `app.modules.ledger`.
`sales_orders`/`customers` are resolved via lightweight
`sqlalchemy.table()` Core references — same pattern `sales.service`/
`ledger.service`/`ledger.posting` already use for `accounts`/`products`;
see those modules' docstrings for the full rationale. A DB foreign key
alone proves a referenced row exists, not that it belongs to the
requesting company, which is why every Core-table lookup below carries an
explicit `company_id` predicate.

**Transaction ownership (ADR-003 R1, applied here)**: every write function
in this module (`create_invoice`, `void_invoice`, `create_payment`,
`void_payment`, `allocate_payment`) is flush-only — none of them commit or
roll back. `receivables.router` owns the commit boundary and the
`IntegrityError` -> 409 translation for it, wrapping the *core call itself*
(not just the later `commit()`), matching the fix-#2 pattern this project
applies everywhere a flush-only core can raise `IntegrityError` on its own
(a duplicate `external_ref`, the `uq_invoices_order_live` partial index, a
reused `request_ref`, etc.).

**Money in this module never posts by accident**: `create_invoice`/
`void_invoice`/`create_payment`/`void_payment` each publish exactly one
event (`app.core.events.publish`), which is the only thing that ever turns
into a journal entry (`ledger.posting`'s registered handler for each
`event_type`). `allocate_payment` publishes nothing — allocation is
subledger bookkeeping (ADR-008 Decision 2), it moves no value between
accounts.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, literal, null, select, union_all
from sqlalchemy import cast as sa_cast
from sqlalchemy import column as sa_column
from sqlalchemy import table as sa_table
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Date as SA_Date
from sqlalchemy.types import Integer, String

from app.core import events, hooks
from app.core.authorization import require_permission
from app.core.customfields import CustomFieldEntityType, validate_and_normalize_custom_data
from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.core.fx import (
    ONE_RATE,
    allocate_functional_amount,
    company_functional_currency_subquery,
    convert_to_functional,
    get_company_functional_currency,
    resolve_exchange_rate,
    round_half_even_6dp,
)
from app.core.hooks import HookContext
from app.core.tenancy import require_current_company_id
from app.core.workflow import (
    WorkflowEntityType,
    WorkflowTransition,
    verify_workflow_approval,
)
from app.modules.receivables.events import (
    RECEIVABLES_FX_REALIZED_POSTED_EVENT_TYPE,
    RECEIVABLES_INVOICE_ISSUED_EVENT_TYPE,
    RECEIVABLES_INVOICE_VOIDED_EVENT_TYPE,
    RECEIVABLES_PAYMENT_RECEIVED_EVENT_TYPE,
    RECEIVABLES_PAYMENT_VOIDED_EVENT_TYPE,
)
from app.modules.receivables.models import (
    AMOUNT,
    Invoice,
    InvoiceStatus,
    Payment,
    PaymentAllocation,
    PaymentAllocationCommand,
    PaymentStatus,
    ReceivablesSequence,
)
from app.modules.receivables.schemas import (
    ARAgingRow,
    CustomerExposure,
    InvoiceCreate,
    InvoiceSnapshot,
    InvoiceSourceLineSnapshot,
    PaymentAllocationIn,
    PaymentCreate,
)

RECEIVABLES_INVOICE_VALIDATE_VOID = "receivables.invoice.validate_void"
hooks.define_hook_point(RECEIVABLES_INVOICE_VALIDATE_VOID, "1.0.0")

_ZERO = Decimal("0.000000")

_SALES_ORDERS = sa_table(
    "sales_orders",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("order_no"),
    sa_column("customer_id"),
    sa_column("status"),
    sa_column("currency_code"),
    sa_column("total", AMOUNT),
    sa_column("shipped_at"),
    sa_column("snapshot_customer_code"),
    sa_column("snapshot_customer_name"),
)

_CUSTOMERS = sa_table(
    "customers",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("code"),
    sa_column("name"),
    sa_column("currency_code"),
    sa_column("payment_terms_days"),
)

_SALES_ORDER_LINES = sa_table(
    "sales_order_lines",
    sa_column("id"),
    sa_column("company_id"),
    sa_column("order_id"),
    sa_column("line_no"),
    sa_column("product_id"),
    sa_column("uom_id"),
    sa_column("qty", AMOUNT),
    sa_column("unit_price", AMOUNT),
    sa_column("amount", AMOUNT),
    sa_column("snapshot_sku"),
    sa_column("snapshot_product_name"),
)

_UOM = sa_table(
    "uom",
    sa_column("id"),
    sa_column("code"),
)


# ---------------------------------------------------------------------------
# Order / customer resolution (Core-level references — see module docstring)
# ---------------------------------------------------------------------------


async def _fetch_order(session: AsyncSession, company_id: uuid.UUID, order_id: uuid.UUID) -> Any:
    result = await session.execute(
        select(
            _SALES_ORDERS.c.id,
            _SALES_ORDERS.c.order_no,
            _SALES_ORDERS.c.customer_id,
            _SALES_ORDERS.c.status,
            _SALES_ORDERS.c.currency_code,
            _SALES_ORDERS.c.total,
            _SALES_ORDERS.c.shipped_at,
            _SALES_ORDERS.c.snapshot_customer_code,
            _SALES_ORDERS.c.snapshot_customer_name,
        ).where(_SALES_ORDERS.c.id == order_id, _SALES_ORDERS.c.company_id == company_id)
    )
    row = result.first()
    if row is None:
        raise DomainValidationError(
            f"order_id {order_id} not found or does not belong to this company"
        )
    return row


async def _fetch_customer(
    session: AsyncSession, company_id: uuid.UUID, customer_id: uuid.UUID
) -> Any:
    result = await session.execute(
        select(
            _CUSTOMERS.c.id,
            _CUSTOMERS.c.code,
            _CUSTOMERS.c.name,
            _CUSTOMERS.c.currency_code,
            _CUSTOMERS.c.payment_terms_days,
        ).where(_CUSTOMERS.c.id == customer_id, _CUSTOMERS.c.company_id == company_id)
    )
    row = result.first()
    if row is None:
        raise DomainValidationError(
            f"customer_id {customer_id} not found or does not belong to this company"
        )
    return row


async def _fetch_customers(
    session: AsyncSession, company_id: uuid.UUID, customer_ids: set[uuid.UUID]
) -> dict[uuid.UUID, Any]:
    if not customer_ids:
        return {}
    result = await session.execute(
        select(_CUSTOMERS.c.id, _CUSTOMERS.c.code, _CUSTOMERS.c.name).where(
            _CUSTOMERS.c.id.in_(customer_ids), _CUSTOMERS.c.company_id == company_id
        )
    )
    return {row.id: row for row in result.all()}


# ---------------------------------------------------------------------------
# Document numbering (ADR-008 Decision 1 — not required to be gapless)
# ---------------------------------------------------------------------------


async def _allocate_doc_no(
    session: AsyncSession, company_id: uuid.UUID, year: int, doc_type: str
) -> str:
    """`(company_id, year, doc_type) -> next_no` allocation. Same

    get-or-create + `FOR UPDATE` pattern as `sales.service._allocate_order_no`
    / `ledger.service._allocate_entry_no` — see either's docstring for the
    full concurrency argument. Gaplessness is explicitly NOT required
    (ADR-008 Decision 1), same doctrine as `order_no`.
    """
    await session.execute(
        pg_insert(ReceivablesSequence)
        .values(company_id=company_id, year=year, doc_type=doc_type, next_no=1)
        .on_conflict_do_nothing(index_elements=["company_id", "year", "doc_type"])
    )
    result = await session.execute(
        select(ReceivablesSequence)
        .where(
            ReceivablesSequence.company_id == company_id,
            ReceivablesSequence.year == year,
            ReceivablesSequence.doc_type == doc_type,
        )
        .with_for_update()
    )
    seq = result.scalar_one()
    allocated_no = seq.next_no
    seq.next_no = allocated_no + 1
    prefix = "INV" if doc_type == "invoice" else "PAY"
    return f"{prefix}-{year:04d}-{allocated_no:06d}"


# ---------------------------------------------------------------------------
# Invoices (ADR-008 Decision 1, R13)
# ---------------------------------------------------------------------------


async def create_invoice(session: AsyncSession, data: InvoiceCreate) -> Invoice:
    """Non-committing core of invoice issue. Flush-only — see module

    docstring's transaction-ownership note.

    Flow: order must be SHIPPED (422) -> TWD-only defense in depth (422,
    R12) -> `invoice_date` cannot predate `order.shipped_at` (422, R13) ->
    `due_date` defaults from `customer.payment_terms_days` and cannot
    precede `invoice_date` (422) -> allocate `invoice_no` -> insert (the
    `uq_invoices_order_live` partial unique index is the double-invoice
    race's whole story — no order-row lock needed, see ADR-008 Decision 1)
    -> publish `receivables.invoice_issued` -> flush.
    """
    require_permission("receivables.invoice.create")
    company_id = require_current_company_id()
    order = await _fetch_order(session, company_id, data.order_id)

    if order.status != "SHIPPED":
        raise DomainValidationError(
            f"SalesOrder {data.order_id} is not shipped (status={order.status}); cannot invoice "
            "(ADR-008 Decision 1)"
        )

    customer = await _fetch_customer(session, company_id, order.customer_id)
    if order.currency_code != customer.currency_code:
        raise DomainValidationError(
            f"SalesOrder {data.order_id} currency ({order.currency_code!r}) does not match "
            f"customer {order.customer_id} currency ({customer.currency_code!r})"
        )

    order_shipped_at: datetime = order.shipped_at
    invoice_date = data.invoice_date or date.today()
    if invoice_date < order_shipped_at.date():
        raise DomainValidationError(
            f"invoice_date {invoice_date} cannot precede the order's shipment date "
            f"{order_shipped_at.date()} (ADR-008 R13 — revenue is recognized at/after delivery)"
        )

    due_date = data.due_date or (invoice_date + timedelta(days=customer.payment_terms_days))
    if due_date < invoice_date:
        raise DomainValidationError(
            f"due_date {due_date} cannot precede invoice_date {invoice_date}"
        )

    fn_currency = await get_company_functional_currency(session, company_id)
    resolved_fx = await resolve_exchange_rate(
        session,
        from_currency=order.currency_code,
        to_currency=fn_currency,
        as_of_date=data.rate_date or invoice_date,
        explicit_rate=data.exchange_rate,
        explicit_rate_date=data.rate_date,
    )
    eff_rate = ONE_RATE if order.currency_code == fn_currency else resolved_fx.rate
    functional_total = (
        round_half_even_6dp(order.total)
        if order.currency_code == fn_currency
        else convert_to_functional(order.total, eff_rate)
    )

    normalized_custom_data = await validate_and_normalize_custom_data(
        session,
        entity_type=CustomFieldEntityType.INVOICE,
        raw_custom_data=data.custom_data,
        is_create=True,
    )

    invoice_no = await _allocate_doc_no(session, company_id, invoice_date.year, "invoice")

    invoice = Invoice(
        company_id=company_id,
        invoice_no=invoice_no,
        order_id=order.id,
        customer_id=order.customer_id,
        status=InvoiceStatus.OPEN,
        currency_code=order.currency_code,
        order_shipped_at=order_shipped_at,
        invoice_date=invoice_date,
        due_date=due_date,
        total=order.total,
        settled_amount=_ZERO,
        exchange_rate=eff_rate,
        rate_date=resolved_fx.rate_date,
        functional_total=functional_total,
        functional_settled_amount=_ZERO,
        snapshot_customer_code=order.snapshot_customer_code,
        snapshot_customer_name=order.snapshot_customer_name,
        custom_data=normalized_custom_data,
    )
    session.add(invoice)
    # Flush now (not just at the end): a concurrent double-issue hits
    # `uq_invoices_order_live` right here, before anything else in this
    # function runs — the whole point of the partial unique index doing
    # the race-detection work instead of an order-row lock.
    await session.flush()

    await events.publish(
        session,
        RECEIVABLES_INVOICE_ISSUED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": invoice.id,
            "event_date": invoice_date,
            "invoice_no": invoice_no,
            "order_id": order.id,
            "customer_id": order.customer_id,
            "total": order.total,
            "currency_code": invoice.currency_code,
            "exchange_rate": eff_rate,
            "rate_date": resolved_fx.rate_date,
            "functional_total": functional_total,
        },
    )

    await session.flush()
    return invoice


async def load_invoice_unchecked(session: AsyncSession, invoice_id: uuid.UUID) -> Invoice:
    result = await session.execute(select(Invoice).where(Invoice.id == invoice_id))
    invoice = result.scalar_one_or_none()
    if invoice is None:
        raise NotFoundError("Invoice", invoice_id)
    return invoice


async def get_invoice(session: AsyncSession, invoice_id: uuid.UUID) -> Invoice:
    require_permission("receivables.invoice.read")
    return await load_invoice_unchecked(session, invoice_id)


async def list_invoices(session: AsyncSession) -> Sequence[Invoice]:
    require_permission("receivables.invoice.read")
    result = await session.execute(select(Invoice).order_by(Invoice.invoice_no))
    return result.scalars().all()


async def void_invoice(session: AsyncSession, invoice_id: uuid.UUID) -> Invoice:
    """Non-committing core (ADR-008 Decision 4). `SELECT ... FOR UPDATE`

    (R1 doctrine, applied for real here unlike `create_invoice`) then
    re-check `status`/`settled_amount` under the lock — a concurrent void
    and a concurrent allocation on the same invoice serialize on this row
    lock.
    """
    require_permission("receivables.invoice.void")
    result = await session.execute(
        select(Invoice).where(Invoice.id == invoice_id).with_for_update()
    )
    invoice = result.scalar_one_or_none()
    if invoice is None:
        raise NotFoundError("Invoice", invoice_id)
    if invoice.status == InvoiceStatus.VOIDED:
        raise ConflictError(f"Invoice {invoice_id} is already voided")
    if invoice.settled_amount != 0:
        raise ConflictError(
            f"Invoice {invoice_id} has settled_amount={invoice.settled_amount} != 0; "
            "cannot void a partially or fully settled invoice (ADR-008 Decision 4 — "
            "un-allocation is deferred to Phase 2)"
        )

    company_id = require_current_company_id()
    await hooks.run(
        RECEIVABLES_INVOICE_VALIDATE_VOID,
        session,
        HookContext(
            company_id=company_id,
            order_id=invoice.order_id,
            order_no=None,
            customer_id=invoice.customer_id,
            total=invoice.total,
            invoice_id=invoice.id,
            invoice_no=invoice.invoice_no,
        ),
    )

    await verify_workflow_approval(
        session,
        entity_type=WorkflowEntityType.INVOICE,
        entity_id=invoice.id,
        transition=WorkflowTransition.VOID,
        amount=invoice.functional_total,
    )

    invoice.status = InvoiceStatus.VOIDED
    invoice.voided_at = datetime.now(timezone.utc)  # noqa: UP017 — see sales.service's comment

    await events.publish(
        session,
        RECEIVABLES_INVOICE_VOIDED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": invoice.id,
            "event_date": invoice.voided_at.date(),
            "invoice_no": invoice.invoice_no,
            "total": invoice.total,
            "currency_code": invoice.currency_code,
            "exchange_rate": invoice.exchange_rate,
            "rate_date": invoice.rate_date,
            "functional_total": invoice.functional_total,
        },
    )

    await session.flush()
    return invoice


# ---------------------------------------------------------------------------
# Payments (ADR-008 Decision 2, R2)
# ---------------------------------------------------------------------------


async def create_payment(session: AsyncSession, data: PaymentCreate) -> Payment:
    """Non-committing core of payment receipt + optional inline allocation.

    `external_ref`'s `UNIQUE(company_id, external_ref)` constraint is the
    whole retry-safety story (R2) — a retried `POST /payments` hits it at
    `flush()` and 409s instead of double-posting Cash/AR; no pre-check
    needed here.
    """
    require_permission("receivables.payment.create")
    company_id = require_current_company_id()
    customer = await _fetch_customer(session, company_id, data.customer_id)

    normalized_custom_data = await validate_and_normalize_custom_data(
        session,
        entity_type=CustomFieldEntityType.PAYMENT,
        raw_custom_data=data.custom_data,
        is_create=True,
    )

    received_at = data.received_at or datetime.now(timezone.utc)  # noqa: UP017
    fn_currency = await get_company_functional_currency(session, company_id)
    resolved_fx = await resolve_exchange_rate(
        session,
        from_currency=customer.currency_code,
        to_currency=fn_currency,
        as_of_date=data.rate_date or received_at.date(),
        explicit_rate=data.exchange_rate,
        explicit_rate_date=data.rate_date,
    )
    eff_rate = ONE_RATE if customer.currency_code == fn_currency else resolved_fx.rate
    functional_amount = (
        round_half_even_6dp(data.amount)
        if customer.currency_code == fn_currency
        else convert_to_functional(data.amount, eff_rate)
    )
    payment_no = await _allocate_doc_no(session, company_id, received_at.year, "payment")

    payment = Payment(
        company_id=company_id,
        payment_no=payment_no,
        customer_id=data.customer_id,
        status=PaymentStatus.RECEIVED,
        external_ref=data.external_ref,
        currency_code=customer.currency_code,
        amount=data.amount,
        allocated_amount=_ZERO,
        exchange_rate=eff_rate,
        rate_date=resolved_fx.rate_date,
        functional_amount=functional_amount,
        functional_allocated_amount=_ZERO,
        received_at=received_at,
        custom_data=normalized_custom_data,
    )
    session.add(payment)
    await session.flush()

    await events.publish(
        session,
        RECEIVABLES_PAYMENT_RECEIVED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": payment.id,
            "event_date": received_at.date(),
            "payment_no": payment_no,
            "customer_id": data.customer_id,
            "amount": data.amount,
            "currency_code": payment.currency_code,
            "exchange_rate": eff_rate,
            "rate_date": resolved_fx.rate_date,
            "functional_amount": functional_amount,
        },
    )
    await session.flush()

    if data.allocations:
        require_permission("receivables.payment.allocate")
        await allocate_payment_core(
            session,
            payment.id,
            data.external_ref,
            data.allocations,
            allocation_date=data.allocation_date,
        )

    await session.flush()
    return payment


async def load_payment_unchecked(session: AsyncSession, payment_id: uuid.UUID) -> Payment:
    result = await session.execute(select(Payment).where(Payment.id == payment_id))
    payment = result.scalar_one_or_none()
    if payment is None:
        raise NotFoundError("Payment", payment_id)
    return payment


async def get_payment(session: AsyncSession, payment_id: uuid.UUID) -> Payment:
    require_permission("receivables.payment.read")
    return await load_payment_unchecked(session, payment_id)


async def load_payment_by_external_ref_unchecked(
    session: AsyncSession, external_ref: str
) -> Payment | None:
    result = await session.execute(select(Payment).where(Payment.external_ref == external_ref))
    return result.scalar_one_or_none()


async def get_payment_by_external_ref(session: AsyncSession, external_ref: str) -> Payment | None:
    """Tenant-scoped lookup used by `receivables.router` to identify the

    existing payment behind a `uq_payments_company_external_ref` conflict
    (ADR-008 R2: "the response body of the 409 identifies the existing
    payment"), so a client retrying an uncertain `POST /payments` can
    reconcile instead of just seeing a generic 409. `Payment` is
    `TenantScopedMixin` — auto-filtered to the active company, no explicit
    predicate needed here (unlike this module's `sqlalchemy.table()` Core
    references to other modules' tables).
    """
    require_permission("receivables.payment.read")
    return await load_payment_by_external_ref_unchecked(session, external_ref)


async def list_payments(session: AsyncSession) -> Sequence[Payment]:
    require_permission("receivables.payment.read")
    result = await session.execute(select(Payment).order_by(Payment.payment_no))
    return result.scalars().all()


async def void_payment(session: AsyncSession, payment_id: uuid.UUID) -> Payment:
    """Non-committing core (ADR-008 Decision 4) — mirrors `void_invoice`

    exactly, with the accounts swapped at the posting layer (see
    `ledger.posting.POSTING_RULES`).
    """
    require_permission("receivables.payment.void")
    result = await session.execute(
        select(Payment).where(Payment.id == payment_id).with_for_update()
    )
    payment = result.scalar_one_or_none()
    if payment is None:
        raise NotFoundError("Payment", payment_id)
    if payment.status == PaymentStatus.VOIDED:
        raise ConflictError(f"Payment {payment_id} is already voided")
    if payment.allocated_amount != 0:
        raise ConflictError(
            f"Payment {payment_id} has allocated_amount={payment.allocated_amount} != 0; "
            "cannot void a payment with active allocations (ADR-008 Decision 4 — "
            "un-allocation is deferred to Phase 2)"
        )

    await verify_workflow_approval(
        session,
        entity_type=WorkflowEntityType.PAYMENT,
        entity_id=payment.id,
        transition=WorkflowTransition.VOID,
        amount=payment.functional_amount,
    )

    company_id = require_current_company_id()
    payment.status = PaymentStatus.VOIDED
    payment.voided_at = datetime.now(timezone.utc)  # noqa: UP017

    await events.publish(
        session,
        RECEIVABLES_PAYMENT_VOIDED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": payment.id,
            "event_date": payment.voided_at.date(),
            "payment_no": payment.payment_no,
            "amount": payment.amount,
            "currency_code": payment.currency_code,
            "exchange_rate": payment.exchange_rate,
            "rate_date": payment.rate_date,
            "functional_amount": payment.functional_amount,
        },
    )

    await session.flush()
    return payment


# ---------------------------------------------------------------------------
# Allocation (沖帳) — ADR-008 Decision 3, R7, R14
# ---------------------------------------------------------------------------


def _fingerprint_allocations(
    allocations: Sequence[PaymentAllocationIn],
    *,
    allocation_date: date | None = None,
) -> str:
    """Deterministic hash of a normalized `{invoice_id, amount}` set (R14 / ADR-021)."""
    normalized = sorted((str(a.invoice_id), str(a.amount)) for a in allocations)
    raw = "|".join(f"{invoice_id}:{amount}" for invoice_id, amount in normalized)
    if allocation_date is not None:
        raw = f"date={allocation_date.isoformat()}|{raw}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _resolve_effective_allocation_date(
    payment: Payment,
    invoices_by_id: dict[uuid.UUID, Invoice],
    allocation_date: date | None,
) -> date:
    pay_date = payment.received_at.astimezone(timezone.utc).date()  # noqa: UP017
    min_alloc_date = max([pay_date, *(inv.invoice_date for inv in invoices_by_id.values())])
    if allocation_date is not None:
        if allocation_date < min_alloc_date:
            raise DomainValidationError(
                f"allocation_date {allocation_date} cannot precede latest document date "
                f"{min_alloc_date}"
            )
        return allocation_date
    return max(min_alloc_date, date.today())


def _apply_payment_allocations(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    command_id: uuid.UUID,
    payment: Payment,
    invoices_by_id: dict[uuid.UUID, Invoice],
    allocations_in: Sequence[PaymentAllocationIn],
    effective_alloc_date: date,
) -> Decimal:
    pay_remaining_txn = payment.amount - payment.allocated_amount
    pay_remaining_fn = payment.functional_amount - payment.functional_allocated_amount
    total_pay_fn = _ZERO
    net_realized_fx = _ZERO

    for a in allocations_in:
        inv = invoices_by_id[a.invoice_id]
        inv_fn = allocate_functional_amount(
            alloc_txn=a.amount,
            remaining_txn=inv.total - inv.settled_amount,
            remaining_functional=inv.functional_total - inv.functional_settled_amount,
            exchange_rate=inv.exchange_rate,
        )
        pay_fn = allocate_functional_amount(
            alloc_txn=a.amount,
            remaining_txn=pay_remaining_txn,
            remaining_functional=pay_remaining_fn,
            exchange_rate=payment.exchange_rate,
        )
        realized_fx = round_half_even_6dp(pay_fn - inv_fn)
        pay_remaining_txn -= a.amount
        pay_remaining_fn -= pay_fn
        total_pay_fn += pay_fn
        net_realized_fx += realized_fx

        session.add(
            PaymentAllocation(
                company_id=company_id,
                payment_id=payment.id,
                invoice_id=a.invoice_id,
                command_id=command_id,
                amount=a.amount,
                allocation_date=effective_alloc_date,
                invoice_functional_amount=inv_fn,
                payment_functional_amount=pay_fn,
                realized_fx_gain_loss=realized_fx,
            )
        )
        inv.settled_amount += a.amount
        inv.functional_settled_amount += inv_fn
        if inv.settled_amount >= inv.total:
            inv.status = InvoiceStatus.PAID
        elif inv.settled_amount > 0:
            inv.status = InvoiceStatus.PARTIAL

    payment.functional_allocated_amount += total_pay_fn
    return round_half_even_6dp(net_realized_fx)


async def allocate_payment_core(
    session: AsyncSession,
    payment_id: uuid.UUID,
    request_ref: str,
    allocations_in: Sequence[PaymentAllocationIn],
    *,
    allocation_date: date | None = None,
) -> Payment:
    company_id = require_current_company_id()
    if not allocations_in:
        raise DomainValidationError("allocations must be non-empty")

    invoice_ids = [a.invoice_id for a in allocations_in]
    if len(set(invoice_ids)) != len(invoice_ids):
        raise DomainValidationError(
            "duplicate invoice_id targets within one allocation request are not allowed "
            "(ADR-008 R7)"
        )

    result = await session.execute(
        select(Payment).where(Payment.id == payment_id).with_for_update()
    )
    payment = result.scalar_one_or_none()
    if payment is None:
        raise NotFoundError("Payment", payment_id)
    if payment.status == PaymentStatus.VOIDED:
        raise ConflictError(f"Payment {payment_id} is voided; cannot allocate")

    fingerprint = _fingerprint_allocations(allocations_in, allocation_date=allocation_date)
    existing_cmd = (
        await session.execute(
            select(PaymentAllocationCommand).where(
                PaymentAllocationCommand.payment_id == payment_id,
                PaymentAllocationCommand.request_ref == request_ref,
            )
        )
    ).scalar_one_or_none()
    if existing_cmd is not None:
        if existing_cmd.request_fingerprint == fingerprint:
            return payment
        raise ConflictError(
            f"request_ref {request_ref!r} was already used for payment {payment_id} with a "
            "different allocation set — reusing a reference for a different command body is "
            "not allowed (ADR-008 R14)"
        )

    sorted_ids = sorted(set(invoice_ids), key=str)
    invoices_result = await session.execute(
        select(Invoice).where(Invoice.id.in_(sorted_ids)).order_by(Invoice.id).with_for_update()
    )
    invoices_by_id = {inv.id: inv for inv in invoices_result.scalars().all()}
    missing = set(sorted_ids) - invoices_by_id.keys()
    if missing:
        missing_str = sorted(str(i) for i in missing)
        raise DomainValidationError(
            f"invoice_id(s) not found or do not belong to this company: {missing_str}"
        )

    for inv in invoices_by_id.values():
        if inv.status == InvoiceStatus.VOIDED:
            raise DomainValidationError(f"invoice {inv.id} is voided; cannot allocate to it")
        if inv.customer_id != payment.customer_id:
            raise DomainValidationError(
                f"invoice {inv.id} belongs to a different customer than payment {payment_id}"
            )
        if inv.currency_code != payment.currency_code:
            raise DomainValidationError(
                f"invoice {inv.id}'s currency ({inv.currency_code}) does not match payment "
                f"{payment_id}'s currency ({payment.currency_code})"
            )

    total_requested = sum((a.amount for a in allocations_in), Decimal("0"))
    if payment.allocated_amount + total_requested > payment.amount:
        raise ConflictError(
            f"allocation of {total_requested} would exceed payment {payment_id}'s remaining "
            f"capacity ({payment.amount - payment.allocated_amount})"
        )
    for a in allocations_in:
        inv = invoices_by_id[a.invoice_id]
        if inv.settled_amount + a.amount > inv.total:
            raise ConflictError(
                f"allocation of {a.amount} would exceed invoice {inv.id}'s remaining balance "
                f"({inv.total - inv.settled_amount})"
            )

    effective_alloc_date = _resolve_effective_allocation_date(
        payment, invoices_by_id, allocation_date
    )
    command = PaymentAllocationCommand(
        company_id=company_id,
        payment_id=payment_id,
        request_ref=request_ref,
        request_fingerprint=fingerprint,
    )
    session.add(command)
    await session.flush()

    net_realized_fx = _apply_payment_allocations(
        session,
        company_id=company_id,
        command_id=command.id,
        payment=payment,
        invoices_by_id=invoices_by_id,
        allocations_in=allocations_in,
        effective_alloc_date=effective_alloc_date,
    )
    payment.allocated_amount += total_requested

    if net_realized_fx != 0:
        await events.publish(
            session,
            RECEIVABLES_FX_REALIZED_POSTED_EVENT_TYPE,
            {
                "company_id": company_id,
                "source_id": command.id,
                "event_date": effective_alloc_date,
                "payment_id": payment.id,
                "request_ref": request_ref,
                "currency_code": payment.currency_code,
                "realized_fx_gain_loss": net_realized_fx,
            },
        )

    await session.flush()
    return payment


async def allocate_payment(
    session: AsyncSession,
    payment_id: uuid.UUID,
    request_ref: str,
    allocations_in: Sequence[PaymentAllocationIn],
    *,
    allocation_date: date | None = None,
) -> Payment:
    require_permission("receivables.payment.allocate")
    return await allocate_payment_core(
        session,
        payment_id,
        request_ref,
        allocations_in,
        allocation_date=allocation_date,
    )


# ---------------------------------------------------------------------------
# AR aging (ADR-008 Decision 5, R4, R15)
# ---------------------------------------------------------------------------


async def get_ar_aging(
    session: AsyncSession, *, bucket_date: date | None = None
) -> list[ARAgingRow]:
    """Current-state AR aging report (ADR-008 Decision 5, R4, R15).

    **This is NOT a historical as-of report** — it reads today's
    `settled_amount`/`allocated_amount` and today's set of open invoices;
    `bucket_date` (default today) only moves the days-past-due boundary
    that classifies buckets, never a historical cutoff. Population is the
    UNION (R15) of customers with a qualifying open invoice and customers
    with nonzero unapplied credit — not an invoice-anchored query, which
    would silently drop payment-only customers and break the tie-out
    property for exactly the customers who most need to appear in it.
    """
    require_permission("receivables.report.read")
    company_id = require_current_company_id()
    effective_bucket_date = bucket_date or date.today()

    # Codex diff review (2026-08-15, finding 1): the invoice-balance side and
    # unapplied-credit side of this report MUST reflect one consistent
    # instant for Decision 5's tie-out property to hold — two separate
    # `session.execute()` calls (the original implementation) each get their
    # own READ COMMITTED statement snapshot, so an `allocate_payment` that
    # commits between them (e.g. moving 60 from unapplied credit into
    # settled_amount) is only half-visible to this report, producing a
    # stale total that does not tie to the ledger. A single compound SELECT
    # (UNION ALL) is one statement to PostgreSQL and therefore one snapshot
    # for both sides.
    invoice_rows = select(
        Invoice.customer_id.label("customer_id"),
        literal("invoice").label("kind"),
        (Invoice.functional_total - Invoice.functional_settled_amount).label("amount"),
        (Invoice.total - Invoice.settled_amount).label("txn_amount"),
        Invoice.currency_code.label("currency_code"),
        Invoice.due_date.label("due_date"),
    ).where(
        Invoice.company_id == company_id,
        Invoice.status != InvoiceStatus.VOIDED,
        (Invoice.total - Invoice.settled_amount) > 0,
    )
    payment_rows = select(
        Payment.customer_id.label("customer_id"),
        literal("credit").label("kind"),
        (Payment.functional_amount - Payment.functional_allocated_amount).label("amount"),
        (Payment.amount - Payment.allocated_amount).label("txn_amount"),
        Payment.currency_code.label("currency_code"),
        sa_cast(null(), SA_Date).label("due_date"),
    ).where(
        Payment.company_id == company_id,
        Payment.status != PaymentStatus.VOIDED,
        (Payment.amount - Payment.allocated_amount) > 0,
    )
    # Week 7 slice 4 (Decision 3): bucketing moved from a Python loop over
    # the fetched rows into the SQL itself — conditional aggregation
    # (`SUM(CASE WHEN ... THEN amount ELSE 0 END)`), grouped by
    # `customer_id`, over the SAME `UNION ALL` above kept as a derived
    # table. This still preserves the Week 6 single-statement-snapshot
    # property (the union is now the FROM of one outer SELECT — still one
    # statement to PostgreSQL) and R15 population: the unapplied-credit sum
    # is computed independently of whether the customer has any
    # `kind='invoice'` row, so a payment-only customer still produces a
    # group (an inner-joined/invoice-anchored rewrite would silently drop
    # exactly that customer — the R15 trap this shape avoids).
    inner = union_all(invoice_rows, payment_rows).subquery("ar_aging_union")
    # PostgreSQL's `date - date` returns a plain integer day count, and
    # SQLAlchemy 2.0's `Date._expression_adaptations` already maps `Date -
    # Date -> Integer` for exactly this reason (see
    # `sqlalchemy/sql/sqltypes.py`), so this explicit `Integer` cast is not
    # working around a mistyping — it's belt-and-braces self-documentation
    # at the call site, kept in case that library mapping ever changes.
    # (Codex diff review, Week 7 slice 4: an earlier version of this
    # comment incorrectly claimed SQLAlchemy defaults to `Interval` here —
    # verified against the installed SQLAlchemy source and corrected.) For
    # `kind='credit'` rows `inner.c.due_date` is NULL, so `days_past_due` is
    # NULL and every `days_past_due <= N` comparison is unknown/false on its
    # own — the bucket CASE expressions below still carry an explicit
    # `kind == 'invoice'` guard anyway, both for readability and as a
    # forward guard against a future non-invoice union member that happens
    # to carry a non-null `due_date`.
    days_past_due = sa_cast(
        sa_cast(literal(effective_bucket_date), SA_Date) - inner.c.due_date, Integer
    )

    def _bucket_sum(*conditions: Any, col: Any = None) -> Any:
        zero = sa_cast(0, AMOUNT)
        target_col = inner.c.amount if col is None else col
        return func.coalesce(func.sum(case((and_(*conditions), target_col), else_=zero)), zero)

    outer_stmt = select(
        inner.c.customer_id,
        _bucket_sum(inner.c.kind == "invoice", days_past_due <= 0).label("current"),
        _bucket_sum(inner.c.kind == "invoice", days_past_due > 0, days_past_due <= 30).label(
            "d1_30"
        ),
        _bucket_sum(inner.c.kind == "invoice", days_past_due > 30, days_past_due <= 60).label(
            "d31_60"
        ),
        _bucket_sum(inner.c.kind == "invoice", days_past_due > 60, days_past_due <= 90).label(
            "d61_90"
        ),
        _bucket_sum(inner.c.kind == "invoice", days_past_due > 90).label("d90_plus"),
        _bucket_sum(inner.c.kind == "credit").label("unapplied"),
        _bucket_sum(inner.c.kind == "invoice", col=inner.c.txn_amount).label("txn_open"),
        _bucket_sum(inner.c.kind == "credit", col=inner.c.txn_amount).label("txn_unapplied"),
        func.max(inner.c.currency_code).label("txn_currency_code"),
        company_functional_currency_subquery(company_id).label("functional_currency_code"),
    ).group_by(inner.c.customer_id)

    fetched = (await session.execute(outer_stmt)).all()

    customer_ids = {row.customer_id for row in fetched}
    customers = await _fetch_customers(session, company_id, customer_ids)

    rows: list[ARAgingRow] = []
    for r in fetched:
        customer = customers[r.customer_id]
        net_total = r.current + r.d1_30 + r.d31_60 + r.d61_90 + r.d90_plus - r.unapplied
        txn_net_total = r.txn_open - r.txn_unapplied
        rows.append(
            ARAgingRow(
                customer_id=r.customer_id,
                customer_code=customer.code,
                customer_name=customer.name,
                current=r.current,
                days_1_30=r.d1_30,
                days_31_60=r.d31_60,
                days_61_90=r.d61_90,
                days_90_plus=r.d90_plus,
                unapplied_credits=r.unapplied,
                net_total=net_total,
                functional_currency_code=str(r.functional_currency_code).strip().upper(),
                txn_currency_code=str(r.txn_currency_code),
                txn_net_total=txn_net_total,
            )
        )
    rows.sort(key=lambda r: r.customer_code)
    return rows


# ---------------------------------------------------------------------------
# Customer Exposure (ADR-010 §5.1)
# ---------------------------------------------------------------------------


async def get_customer_exposure_unchecked(
    session: AsyncSession, customer_id: uuid.UUID
) -> CustomerExposure:
    """Compute customer uninvoiced-order and open-invoice exposure in one SELECT (ADR-010 §5.1).

    Enforces fail-closed tenancy (`require_current_company_id()`) and explicitly
    scopes all three subquery clauses by `company_id` because `_SALES_ORDERS` is
    a lightweight Core `sqlalchemy.table()` construct.
    """
    company_id = require_current_company_id()

    uninvoiced_subquery = (
        select(func.coalesce(func.sum(_SALES_ORDERS.c.total), _ZERO))
        .where(
            _SALES_ORDERS.c.company_id == company_id,
            _SALES_ORDERS.c.customer_id == customer_id,
            sa_cast(_SALES_ORDERS.c.status, String).in_(("CONFIRMED", "SHIPPED")),
            ~_SALES_ORDERS.c.id.in_(
                select(Invoice.order_id).where(
                    Invoice.company_id == company_id,
                    Invoice.status != InvoiceStatus.VOIDED,
                )
            ),
        )
        .scalar_subquery()
    )
    open_invoice_subquery = (
        select(func.coalesce(func.sum(Invoice.total - Invoice.settled_amount), _ZERO))
        .where(
            Invoice.company_id == company_id,
            Invoice.customer_id == customer_id,
            Invoice.status != InvoiceStatus.VOIDED,
        )
        .scalar_subquery()
    )
    exposure_result = await session.execute(
        select(
            uninvoiced_subquery.label("uninvoiced_orders_total"),
            open_invoice_subquery.label("open_invoices_total"),
        )
    )
    exposure_row = exposure_result.one()
    return CustomerExposure(
        uninvoiced_orders_total=exposure_row.uninvoiced_orders_total,
        open_invoices_total=exposure_row.open_invoices_total,
    )


async def get_invoice_for_localization_unchecked(
    session: AsyncSession, invoice_id: uuid.UUID, *, for_share: bool = False
) -> InvoiceSnapshot:
    """Return read-only receivables invoice + order-line snapshot for localization plugins."""
    company_id = require_current_company_id()
    if for_share:
        locked = (
            await session.execute(
                select(Invoice)
                .where(Invoice.id == invoice_id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked is None:
            raise NotFoundError("Invoice", invoice_id)
        invoice = locked
    else:
        invoice = await load_invoice_unchecked(session, invoice_id)
    lines_stmt = (
        select(
            _SALES_ORDER_LINES.c.line_no,
            _SALES_ORDER_LINES.c.product_id,
            _SALES_ORDER_LINES.c.snapshot_sku,
            _SALES_ORDER_LINES.c.snapshot_product_name,
            _UOM.c.code.label("uom_code"),
            _SALES_ORDER_LINES.c.qty,
            _SALES_ORDER_LINES.c.unit_price,
            _SALES_ORDER_LINES.c.amount,
        )
        .select_from(_SALES_ORDER_LINES)
        .join(_UOM, _SALES_ORDER_LINES.c.uom_id == _UOM.c.id)
        .where(
            _SALES_ORDER_LINES.c.order_id == invoice.order_id,
            _SALES_ORDER_LINES.c.company_id == company_id,
        )
        .order_by(_SALES_ORDER_LINES.c.line_no)
    )
    line_rows = (await session.execute(lines_stmt)).all()
    lines = [
        InvoiceSourceLineSnapshot(
            line_no=row.line_no,
            product_id=row.product_id,
            sku=row.snapshot_sku or "",
            description=row.snapshot_product_name or "",
            uom_code=row.uom_code,
            qty=row.qty,
            unit_price=row.unit_price,
            amount=row.amount,
        )
        for row in line_rows
    ]
    return InvoiceSnapshot(
        id=invoice.id,
        invoice_no=invoice.invoice_no,
        order_id=invoice.order_id,
        customer_id=invoice.customer_id,
        status=invoice.status,
        currency_code=invoice.currency_code,
        invoice_date=invoice.invoice_date,
        due_date=invoice.due_date,
        total=invoice.total,
        snapshot_customer_code=invoice.snapshot_customer_code,
        snapshot_customer_name=invoice.snapshot_customer_name,
        custom_data=dict(invoice.custom_data),
        lines=lines,
    )
