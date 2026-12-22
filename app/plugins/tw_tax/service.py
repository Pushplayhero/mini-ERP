"""Service layer for `tw_tax` Taiwan VAT ledger, 401 calculation, and GL reclass (ADR-019).

Import-linter compliant: imports only `app.core.*`,
`app.modules.{masterdata,receivables,payables,ledger}.{service,schemas}`,
`app.plugins.tw_common`, and `app.plugins.tw_tax` modules.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import current_actor_or_none, require_permission
from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.core.plugins import get_current_plugin_config, resolve_plugin_config_or_raise
from app.core.tenancy import require_current_company_id
from app.modules.ledger import service as ledger_service
from app.modules.ledger.schemas import JournalEntryCreate, JournalLineCreate
from app.modules.masterdata import service as masterdata_service
from app.modules.payables import service as payables_service
from app.modules.receivables import service as receivables_service
from app.plugins.tw_common.validators import (
    compute_twd_vat_exclusive,
    date_to_roc_bimonth,
    parse_bounded_decimal,
    prev_roc_bimonth,
    round_twd_integer_money,
    split_twd_vat_inclusive,
    validate_gui_number,
    validate_tax_registration_no,
    validate_tw_ban,
)
from app.plugins.tw_tax.media_401 import build_401_media_txt
from app.plugins.tw_tax.models import (
    TaxDeclarationStatus,
    TaxDirection,
    TaxType,
    TaxVoucherStatus,
    TwTaxDeclaration,
    TwTaxVoucher,
)
from app.plugins.tw_tax.schemas import (
    Declaration401Summary,
    DeclarationFinalizeRequest,
    TaxVoucherCreate,
    TaxVoucherUpdate,
    TaxVoucherVoidRequest,
    TwTaxPluginConfig,
    is_allowance_format,
    validate_roc_ym_param,
)

PLUGIN_NAME = "tw_tax"
_ZERO = Decimal("0.000000")
_DEDUCTIBLE_CODES = frozenset({"1", "2"})
_PRINTABLE_ASCII_CERT_MAX = 64


def _is_entry_source_conflict(exc: IntegrityError) -> bool:
    orig = getattr(exc, "orig", None)
    constraint = getattr(orig, "constraint_name", None)
    if constraint:
        return str(constraint) == "uq_journal_entries_source"
    return "uq_journal_entries_source" in str(exc)


def _sanitize_ascii_cert_no(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = "".join(ch for ch in raw.strip() if 32 <= ord(ch) <= 126)
    if not cleaned:
        return None
    return cleaned[:_PRINTABLE_ASCII_CERT_MAX]


async def _ensure_period_not_finalized(
    session: AsyncSession, company_id: uuid.UUID, roc_ym: str
) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"{company_id}:tw_tax_decl:{roc_ym}"},
    )
    decl = (
        await session.execute(
            select(TwTaxDeclaration.status).where(TwTaxDeclaration.roc_year_month == roc_ym)
        )
    ).scalar_one_or_none()
    if decl == TaxDeclarationStatus.FINALIZED:
        raise ConflictError(
            f"VAT declaration for ROC period {roc_ym} is already FINALIZED and locked"
        )


async def _allocate_voucher_no(session: AsyncSession, company_id: uuid.UUID, roc_ym: str) -> str:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"{company_id}:tw_tax_voucher:{roc_ym}"},
    )
    prefix = f"TXV-{roc_ym}-"
    max_no = (
        await session.execute(
            select(func.max(TwTaxVoucher.voucher_no)).where(
                TwTaxVoucher.voucher_no.like(f"{prefix}%")
            )
        )
    ).scalar_one()
    next_seq = 1 if max_no is None else int(str(max_no).rsplit("-", 1)[-1]) + 1
    return f"{prefix}{next_seq:06d}"


async def _post_vat_reclass_je(
    session: AsyncSession,
    *,
    entry_date: date,
    source_type: str,
    source_id: uuid.UUID,
    debit_code: str,
    credit_code: str,
    amount: Decimal,
) -> uuid.UUID | None:
    if amount <= 0:
        return None
    debit_acc = await masterdata_service.resolve_account_id_by_code_unchecked(
        session, debit_code, reject_control=True
    )
    credit_acc = await masterdata_service.resolve_account_id_by_code_unchecked(
        session, credit_code, reject_control=True
    )

    def _jl(account_id: uuid.UUID, *, debit: Decimal, credit: Decimal) -> JournalLineCreate:
        return JournalLineCreate(
            account_id=account_id,
            currency_code="TWD",
            txn_debit=debit,
            txn_credit=credit,
            debit=debit,
            credit=credit,
            exchange_rate=Decimal("1"),
            rate_date=entry_date,
        )

    je_data = JournalEntryCreate(
        entry_date=entry_date,
        source_type=source_type,
        source_id=source_id,
        lines=[
            _jl(debit_acc, debit=amount, credit=_ZERO),
            _jl(credit_acc, debit=_ZERO, credit=amount),
        ],
    )
    try:
        async with session.begin_nested():
            je = await ledger_service.post_journal_entry(session, je_data)
            return je.id
    except IntegrityError as exc:
        if not _is_entry_source_conflict(exc):
            raise
        return await ledger_service.get_journal_entry_id_by_source_unchecked(
            session, source_type=source_type, source_id=source_id
        )


def _voucher_gl_accounts(
    cfg: TwTaxPluginConfig, *, direction: TaxDirection, is_allowance: bool
) -> tuple[str, str]:
    """Return `(debit_code, credit_code)` when posting VAT recognition for a voucher."""
    if direction == TaxDirection.INPUT:
        if is_allowance:
            return cfg.input_vat_offset_account_code, cfg.input_vat_account_code
        return cfg.input_vat_account_code, cfg.input_vat_offset_account_code
    if is_allowance:
        return cfg.output_vat_account_code, cfg.revenue_account_code
    return cfg.revenue_account_code, cfg.output_vat_account_code


def _extract_valid_ban(custom_data: dict[str, Any]) -> str | None:
    raw = custom_data.get("tax_id")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return validate_tw_ban(raw.strip())
    except ValueError:
        return None


def _maybe_gui_number(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    try:
        return validate_gui_number(raw)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Event Handlers (Run in Publisher's Transaction / replay_outbox Compatible)
# ---------------------------------------------------------------------------


async def handle_ar_invoice_issued(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    source_id = uuid.UUID(str(data["source_id"]))
    event_date: date = data["event_date"]
    total_amt = Decimal(str(data["total"]))
    roc_ym = date_to_roc_bimonth(event_date)

    existing = (
        await session.execute(
            select(TwTaxVoucher).where(
                TwTaxVoucher.source_type == "receivables.invoice",
                TwTaxVoucher.source_id == source_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return

    company = await masterdata_service.get_company_snapshot_unchecked(session, company_id)
    if company.functional_currency_code != "TWD":
        return

    inv_currency = str(data.get("currency_code") or "TWD").strip().upper()
    if inv_currency != "TWD":
        return

    await _ensure_period_not_finalized(session, company_id, roc_ym)
    ar_inv = await receivables_service.get_invoice_for_localization_unchecked(session, source_id)
    if ar_inv.currency_code != "TWD":
        return
    customer = await masterdata_service.get_customer_snapshot_unchecked(session, ar_inv.customer_id)
    buyer_ban = _extract_valid_ban(customer.custom_data)

    if cfg.ar_invoice_tax_inclusive:
        sales_amt, tax_amt = split_twd_vat_inclusive(total_amt, rate=cfg.vat_rate)
    else:
        sales_amt = round_twd_integer_money(total_amt)
        tax_amt = compute_twd_vat_exclusive(sales_amt, rate=cfg.vat_rate)

    je_id: uuid.UUID | None = None
    if cfg.auto_post_vat_journal and cfg.ar_invoice_tax_inclusive and tax_amt > 0:
        je_id = await _post_vat_reclass_je(
            session,
            entry_date=event_date,
            source_type="tw_tax.ar_invoice_vat",
            source_id=source_id,
            debit_code=cfg.revenue_account_code,
            credit_code=cfg.output_vat_account_code,
            amount=tax_amt,
        )

    actor = current_actor_or_none()
    voucher_no = await _allocate_voucher_no(session, company_id, roc_ym)
    voucher = TwTaxVoucher(
        company_id=company_id,
        voucher_no=voucher_no,
        direction=TaxDirection.OUTPUT,
        roc_year_month=roc_ym,
        voucher_date=event_date,
        format_code="31" if buyer_ban else "35",
        tax_type=TaxType.TAXABLE,
        deduction_code=None,
        gui_number=None,
        other_cert_no=_sanitize_ascii_cert_no(ar_inv.invoice_no),
        counterparty_tax_id=buyer_ban,
        counterparty_name=ar_inv.snapshot_customer_name,
        sales_amount=sales_amt,
        tax_amount=tax_amt,
        total_amount=sales_amt + tax_amt,
        is_allowance=False,
        source_type="receivables.invoice",
        source_id=source_id,
        status=TaxVoucherStatus.ACTIVE,
        vat_journal_entry_id=je_id,
        custom_data={"gl_reclass_eligible": cfg.ar_invoice_tax_inclusive},
        created_by=actor.user_id if actor else None,
        updated_by=actor.user_id if actor else None,
    )
    session.add(voucher)
    await session.flush()


async def handle_ar_invoice_voided(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    source_id = uuid.UUID(str(data["source_id"]))
    void_date: date = data["event_date"]
    actor = current_actor_or_none()

    vouchers = (
        (
            await session.execute(
                select(TwTaxVoucher)
                .where(
                    or_(
                        (TwTaxVoucher.source_type == "receivables.invoice")
                        & (TwTaxVoucher.source_id == source_id),
                        (TwTaxVoucher.source_type == "tw_einvoice.document")
                        & (
                            TwTaxVoucher.custom_data["receivables_invoice_id"].astext
                            == str(source_id)
                        ),
                    )
                )
                .order_by(TwTaxVoucher.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    if not vouchers:
        return

    for voucher in vouchers:
        if voucher.status == TaxVoucherStatus.VOIDED and voucher.vat_journal_entry_id is None:
            continue
        await _ensure_period_not_finalized(session, company_id, voucher.roc_year_month)
        if voucher.status != TaxVoucherStatus.VOIDED:
            voucher.status = TaxVoucherStatus.VOIDED
            voucher.voided_at = datetime.now(timezone.utc)  # noqa: UP017
            voucher.updated_by = actor.user_id if actor else None
        if voucher.vat_journal_entry_id is not None and voucher.tax_amount > 0:
            rev_source_id = (
                source_id
                if voucher.source_type == "receivables.invoice"
                else (voucher.source_id or voucher.id)
            )
            await _post_vat_reclass_je(
                session,
                entry_date=void_date,
                source_type="tw_tax.ar_invoice_vat_void",
                source_id=rev_source_id,
                debit_code=cfg.output_vat_account_code,
                credit_code=cfg.revenue_account_code,
                amount=voucher.tax_amount,
            )
            voucher.vat_journal_entry_id = None
    await session.flush()


async def handle_ap_bill_issued(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    source_id = uuid.UUID(str(data["source_id"]))
    event_date: date = data["event_date"]
    total_amt = Decimal(str(data["total"]))
    roc_ym = date_to_roc_bimonth(event_date)

    existing = (
        await session.execute(
            select(TwTaxVoucher).where(
                TwTaxVoucher.source_type == "payables.bill",
                TwTaxVoucher.source_id == source_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return

    company = await masterdata_service.get_company_snapshot_unchecked(session, company_id)
    if company.functional_currency_code != "TWD":
        return

    bill_currency = str(data.get("currency_code") or "TWD").strip().upper()
    if bill_currency != "TWD":
        return

    await _ensure_period_not_finalized(session, company_id, roc_ym)
    bill = await payables_service.get_vendor_bill_for_localization_unchecked(session, source_id)
    if bill.currency_code != "TWD":
        return
    supplier = await masterdata_service.get_supplier_snapshot_unchecked(session, bill.supplier_id)
    supplier_ban = _extract_valid_ban(supplier.custom_data)
    gui_num = _maybe_gui_number(bill.supplier_invoice_no)

    if cfg.ap_bill_tax_inclusive:
        sales_amt, tax_amt = split_twd_vat_inclusive(total_amt, rate=cfg.vat_rate)
    else:
        sales_amt = round_twd_integer_money(total_amt)
        tax_amt = compute_twd_vat_exclusive(sales_amt, rate=cfg.vat_rate)

    deduction_code = cfg.default_input_deduction_code
    je_id: uuid.UUID | None = None
    if (
        cfg.auto_post_vat_journal
        and cfg.ap_bill_tax_inclusive
        and deduction_code in _DEDUCTIBLE_CODES
        and tax_amt > 0
    ):
        je_id = await _post_vat_reclass_je(
            session,
            entry_date=event_date,
            source_type="tw_tax.ap_bill_vat",
            source_id=source_id,
            debit_code=cfg.input_vat_account_code,
            credit_code=cfg.input_vat_offset_account_code,
            amount=tax_amt,
        )

    actor = current_actor_or_none()
    voucher_no = await _allocate_voucher_no(session, company_id, roc_ym)
    voucher = TwTaxVoucher(
        company_id=company_id,
        voucher_no=voucher_no,
        direction=TaxDirection.INPUT,
        roc_year_month=roc_ym,
        voucher_date=event_date,
        format_code="25" if gui_num else "21",
        tax_type=TaxType.TAXABLE,
        deduction_code=deduction_code,
        gui_number=gui_num,
        other_cert_no=_sanitize_ascii_cert_no(bill.supplier_invoice_no) if not gui_num else None,
        counterparty_tax_id=supplier_ban,
        counterparty_name=bill.snapshot_supplier_name,
        sales_amount=sales_amt,
        tax_amount=tax_amt,
        total_amount=sales_amt + tax_amt,
        is_allowance=False,
        source_type="payables.bill",
        source_id=source_id,
        status=TaxVoucherStatus.ACTIVE,
        vat_journal_entry_id=je_id,
        custom_data={"gl_reclass_eligible": cfg.ap_bill_tax_inclusive},
        created_by=actor.user_id if actor else None,
        updated_by=actor.user_id if actor else None,
    )
    session.add(voucher)
    await session.flush()


async def handle_ap_bill_voided(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    source_id = uuid.UUID(str(data["source_id"]))
    void_date: date = data["event_date"]

    voucher = (
        await session.execute(
            select(TwTaxVoucher)
            .where(
                TwTaxVoucher.source_type == "payables.bill",
                TwTaxVoucher.source_id == source_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if voucher is None:
        return
    if voucher.status == TaxVoucherStatus.VOIDED and voucher.vat_journal_entry_id is None:
        return

    await _ensure_period_not_finalized(session, company_id, voucher.roc_year_month)
    if voucher.status != TaxVoucherStatus.VOIDED:
        voucher.status = TaxVoucherStatus.VOIDED
        voucher.voided_at = datetime.now(timezone.utc)  # noqa: UP017
        actor = current_actor_or_none()
        voucher.updated_by = actor.user_id if actor else None

    if voucher.vat_journal_entry_id is not None and voucher.tax_amount > 0:
        await _post_vat_reclass_je(
            session,
            entry_date=void_date,
            source_type="tw_tax.ap_bill_vat_void",
            source_id=source_id,
            debit_code=cfg.input_vat_offset_account_code,
            credit_code=cfg.input_vat_account_code,
            amount=voucher.tax_amount,
        )
        voucher.vat_journal_entry_id = None
    await session.flush()


async def _enrich_linked_ar_voucher_on_einvoice(
    session: AsyncSession,
    *,
    linked: TwTaxVoucher,
    doc_id: uuid.UUID,
    gui_number: str,
    roc_ym: str,
    issued_date: date,
    tax_type: TaxType,
    buyer_tax_id: str | None,
    buyer_name: str,
    sales_amt: Decimal,
    tax_amt: Decimal,
    total_amt: Decimal,
    cfg: TwTaxPluginConfig,
) -> None:
    company_id = require_current_company_id()
    if linked.roc_year_month != roc_ym:
        await _ensure_period_not_finalized(session, company_id, linked.roc_year_month)

    old_tax = linked.tax_amount
    linked.gui_number = gui_number
    linked.format_code = "35"
    linked.roc_year_month = roc_ym
    linked.voucher_date = issued_date
    linked.tax_type = tax_type
    linked.counterparty_tax_id = buyer_tax_id
    linked.counterparty_name = buyer_name
    linked.sales_amount = sales_amt
    linked.tax_amount = tax_amt
    linked.total_amount = total_amt
    linked.custom_data = {**linked.custom_data, "einvoice_document_id": str(doc_id)}
    actor = current_actor_or_none()
    linked.updated_by = actor.user_id if actor else None

    if linked.vat_journal_entry_id is not None and old_tax != tax_amt:
        delta = old_tax - tax_amt
        if delta > 0:
            await _post_vat_reclass_je(
                session,
                entry_date=issued_date,
                source_type="tw_tax.einvoice_tax_adjust",
                source_id=doc_id,
                debit_code=cfg.output_vat_account_code,
                credit_code=cfg.revenue_account_code,
                amount=delta,
            )
            if tax_amt == 0:
                linked.vat_journal_entry_id = None
        elif delta < 0:
            await _post_vat_reclass_je(
                session,
                entry_date=issued_date,
                source_type="tw_tax.einvoice_tax_adjust",
                source_id=doc_id,
                debit_code=cfg.revenue_account_code,
                credit_code=cfg.output_vat_account_code,
                amount=-delta,
            )


async def handle_einvoice_issued(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    doc_id = uuid.UUID(str(data["source_id"]))
    gui_number = str(data["gui_number"])
    ar_inv_raw = data.get("receivables_invoice_id")
    ar_inv_id = uuid.UUID(str(ar_inv_raw)) if ar_inv_raw else None
    roc_ym = str(data["roc_year_month"])
    issued_date: date = data["issued_date"]
    tax_type = TaxType(str(data["tax_type"]))
    sales_amt = Decimal(str(data["sales_amount"]))
    tax_amt = Decimal(str(data["tax_amount"]))
    total_amt = Decimal(str(data["total_amount"]))

    already_recorded = (
        await session.execute(
            select(TwTaxVoucher.id).where(
                or_(
                    (TwTaxVoucher.source_type == "tw_einvoice.document")
                    & (TwTaxVoucher.source_id == doc_id),
                    (TwTaxVoucher.direction == TaxDirection.OUTPUT)
                    & TwTaxVoucher.is_allowance.is_(False)
                    & (TwTaxVoucher.gui_number == gui_number),
                )
            )
        )
    ).first()
    if already_recorded is not None:
        return

    await _ensure_period_not_finalized(session, company_id, roc_ym)
    actor = current_actor_or_none()

    if ar_inv_id is not None:
        linked = (
            await session.execute(
                select(TwTaxVoucher)
                .where(
                    TwTaxVoucher.source_type == "receivables.invoice",
                    TwTaxVoucher.source_id == ar_inv_id,
                    TwTaxVoucher.status == TaxVoucherStatus.ACTIVE,
                    TwTaxVoucher.gui_number.is_(None),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if linked is not None:
            await _enrich_linked_ar_voucher_on_einvoice(
                session,
                linked=linked,
                doc_id=doc_id,
                gui_number=gui_number,
                roc_ym=roc_ym,
                issued_date=issued_date,
                tax_type=tax_type,
                buyer_tax_id=data.get("buyer_tax_id"),
                buyer_name=str(data["buyer_name"]),
                sales_amt=sales_amt,
                tax_amt=tax_amt,
                total_amt=total_amt,
                cfg=cfg,
            )
            await session.flush()
            return

    je_id: uuid.UUID | None = None
    custom_meta: dict[str, Any] = {}
    if ar_inv_id is not None:
        custom_meta["receivables_invoice_id"] = str(ar_inv_id)
        if cfg.auto_post_vat_journal and cfg.ar_invoice_tax_inclusive and tax_amt > 0:
            je_id = await _post_vat_reclass_je(
                session,
                entry_date=issued_date,
                source_type="tw_tax.einvoice_vat",
                source_id=doc_id,
                debit_code=cfg.revenue_account_code,
                credit_code=cfg.output_vat_account_code,
                amount=tax_amt,
            )

    voucher_no = await _allocate_voucher_no(session, company_id, roc_ym)
    voucher = TwTaxVoucher(
        company_id=company_id,
        voucher_no=voucher_no,
        direction=TaxDirection.OUTPUT,
        roc_year_month=roc_ym,
        voucher_date=issued_date,
        format_code="35",
        tax_type=tax_type,
        deduction_code=None,
        gui_number=gui_number,
        other_cert_no=None,
        counterparty_tax_id=data.get("buyer_tax_id"),
        counterparty_name=str(data["buyer_name"]),
        sales_amount=sales_amt,
        tax_amount=tax_amt,
        total_amount=total_amt,
        is_allowance=False,
        source_type="tw_einvoice.document",
        source_id=doc_id,
        status=TaxVoucherStatus.ACTIVE,
        vat_journal_entry_id=je_id,
        custom_data=custom_meta,
        created_by=actor.user_id if actor else None,
        updated_by=actor.user_id if actor else None,
    )
    session.add(voucher)
    await session.flush()


async def handle_einvoice_voided(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    doc_id = uuid.UUID(str(data["source_id"]))
    gui_number = str(data["gui_number"])
    void_date: date = data["void_date"]
    ar_inv_raw = data.get("receivables_invoice_id")
    ar_inv_id = uuid.UUID(str(ar_inv_raw)) if ar_inv_raw else None

    match_clauses = [
        (TwTaxVoucher.source_type == "tw_einvoice.document") & (TwTaxVoucher.source_id == doc_id),
        (TwTaxVoucher.direction == TaxDirection.OUTPUT)
        & TwTaxVoucher.is_allowance.is_(False)
        & (TwTaxVoucher.gui_number == gui_number),
    ]
    if ar_inv_id is not None:
        match_clauses.append(
            (TwTaxVoucher.source_type == "receivables.invoice")
            & (TwTaxVoucher.source_id == ar_inv_id)
            & (TwTaxVoucher.gui_number == gui_number)
        )

    voucher = (
        await session.execute(
            select(TwTaxVoucher)
            .where(or_(*match_clauses))
            .order_by(TwTaxVoucher.created_at.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if voucher is None:
        return
    if voucher.status == TaxVoucherStatus.VOIDED and voucher.vat_journal_entry_id is None:
        return

    await _ensure_period_not_finalized(session, company_id, voucher.roc_year_month)
    if voucher.status != TaxVoucherStatus.VOIDED:
        voucher.status = TaxVoucherStatus.VOIDED
        voucher.voided_at = datetime.now(timezone.utc)  # noqa: UP017
        actor = current_actor_or_none()
        voucher.updated_by = actor.user_id if actor else None

    if voucher.vat_journal_entry_id is not None and voucher.tax_amount > 0:
        await _post_vat_reclass_je(
            session,
            entry_date=void_date,
            source_type="tw_tax.einvoice_vat_void",
            source_id=doc_id,
            debit_code=cfg.output_vat_account_code,
            credit_code=cfg.revenue_account_code,
            amount=voucher.tax_amount,
        )
        voucher.vat_journal_entry_id = None
    await session.flush()


async def handle_einvoice_allowance_issued(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    alw_id = uuid.UUID(str(data["source_id"]))
    doc_id = uuid.UUID(str(data["document_id"]))
    orig_gui = str(data["original_gui_number"])
    roc_ym = str(data["roc_year_month"])
    alw_date: date = data["allowance_date"]
    sales_amt = Decimal(str(data["sales_amount"]))
    tax_amt = Decimal(str(data["tax_amount"]))
    total_amt = Decimal(str(data["total_amount"]))

    existing = (
        await session.execute(
            select(TwTaxVoucher).where(
                TwTaxVoucher.source_type == "tw_einvoice.allowance",
                TwTaxVoucher.source_id == alw_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return

    await _ensure_period_not_finalized(session, company_id, roc_ym)

    parent_voucher = (
        await session.execute(
            select(TwTaxVoucher)
            .where(
                TwTaxVoucher.direction == TaxDirection.OUTPUT,
                TwTaxVoucher.is_allowance.is_(False),
                or_(
                    (TwTaxVoucher.source_type == "tw_einvoice.document")
                    & (TwTaxVoucher.source_id == doc_id),
                    TwTaxVoucher.gui_number == orig_gui,
                ),
            )
            .order_by(TwTaxVoucher.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    je_id: uuid.UUID | None = None
    if (
        cfg.auto_post_vat_journal
        and tax_amt > 0
        and parent_voucher is not None
        and parent_voucher.vat_journal_entry_id is not None
    ):
        je_id = await _post_vat_reclass_je(
            session,
            entry_date=alw_date,
            source_type="tw_tax.einvoice_allowance_vat",
            source_id=alw_id,
            debit_code=cfg.output_vat_account_code,
            credit_code=cfg.revenue_account_code,
            amount=tax_amt,
        )

    actor = current_actor_or_none()
    voucher_no = await _allocate_voucher_no(session, company_id, roc_ym)
    voucher = TwTaxVoucher(
        company_id=company_id,
        voucher_no=voucher_no,
        direction=TaxDirection.OUTPUT,
        roc_year_month=roc_ym,
        voucher_date=alw_date,
        format_code="33",
        tax_type=TaxType(str(data["tax_type"])),
        deduction_code=None,
        gui_number=orig_gui,
        other_cert_no=_sanitize_ascii_cert_no(str(data["allowance_no"])),
        counterparty_tax_id=data.get("buyer_tax_id"),
        counterparty_name=str(data["buyer_name"]),
        sales_amount=sales_amt,
        tax_amount=tax_amt,
        total_amount=total_amt,
        is_allowance=True,
        source_type="tw_einvoice.allowance",
        source_id=alw_id,
        status=TaxVoucherStatus.ACTIVE,
        vat_journal_entry_id=je_id,
        created_by=actor.user_id if actor else None,
        updated_by=actor.user_id if actor else None,
    )
    session.add(voucher)
    await session.flush()


async def handle_einvoice_allowance_voided(session: AsyncSession, payload: BaseModel) -> None:
    company_id = require_current_company_id()
    cfg = get_current_plugin_config(TwTaxPluginConfig)
    data = payload.model_dump()
    alw_id = uuid.UUID(str(data["source_id"]))
    void_date: date = data["void_date"]

    voucher = (
        await session.execute(
            select(TwTaxVoucher)
            .where(
                TwTaxVoucher.source_type == "tw_einvoice.allowance",
                TwTaxVoucher.source_id == alw_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if voucher is None:
        return
    if voucher.status == TaxVoucherStatus.VOIDED and voucher.vat_journal_entry_id is None:
        return

    await _ensure_period_not_finalized(session, company_id, voucher.roc_year_month)
    if voucher.status != TaxVoucherStatus.VOIDED:
        voucher.status = TaxVoucherStatus.VOIDED
        voucher.voided_at = datetime.now(timezone.utc)  # noqa: UP017
        actor = current_actor_or_none()
        voucher.updated_by = actor.user_id if actor else None

    if voucher.vat_journal_entry_id is not None and voucher.tax_amount > 0:
        await _post_vat_reclass_je(
            session,
            entry_date=void_date,
            source_type="tw_tax.einvoice_allowance_vat_void",
            source_id=alw_id,
            debit_code=cfg.revenue_account_code,
            credit_code=cfg.output_vat_account_code,
            amount=voucher.tax_amount,
        )
        voucher.vat_journal_entry_id = None
    await session.flush()


# ---------------------------------------------------------------------------
# Manual Tax Voucher CRUD, Void & Deduction Reclassification
# ---------------------------------------------------------------------------


async def create_manual_voucher(session: AsyncSession, data: TaxVoucherCreate) -> TwTaxVoucher:
    require_permission("tw_tax.voucher.manage")
    company_id = require_current_company_id()
    actor = current_actor_or_none()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwTaxPluginConfig)
    try:
        roc_ym = date_to_roc_bimonth(data.voucher_date)
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc
    await _ensure_period_not_finalized(session, company_id, roc_ym)

    is_alw = is_allowance_format(data.format_code)
    tax_amt = (
        data.tax_amount
        if data.tax_amount is not None
        else (
            compute_twd_vat_exclusive(data.sales_amount, rate=cfg.vat_rate)
            if data.tax_type == TaxType.TAXABLE
            else _ZERO
        )
    )
    voucher_id = uuid.uuid4()
    je_id: uuid.UUID | None = None
    should_post = (
        data.post_vat_journal
        and tax_amt > 0
        and (
            data.direction == TaxDirection.OUTPUT
            or (data.direction == TaxDirection.INPUT and data.deduction_code in _DEDUCTIBLE_CODES)
        )
    )
    if should_post:
        debit_code, credit_code = _voucher_gl_accounts(
            cfg, direction=data.direction, is_allowance=is_alw
        )
        je_id = await _post_vat_reclass_je(
            session,
            entry_date=data.voucher_date,
            source_type="tw_tax.manual_voucher",
            source_id=voucher_id,
            debit_code=debit_code,
            credit_code=credit_code,
            amount=tax_amt,
        )

    voucher_no = await _allocate_voucher_no(session, company_id, roc_ym)
    voucher = TwTaxVoucher(
        id=voucher_id,
        company_id=company_id,
        voucher_no=voucher_no,
        direction=data.direction,
        roc_year_month=roc_ym,
        voucher_date=data.voucher_date,
        format_code=data.format_code,
        tax_type=data.tax_type,
        deduction_code=data.deduction_code,
        gui_number=data.gui_number,
        other_cert_no=data.other_cert_no,
        counterparty_tax_id=data.counterparty_tax_id,
        counterparty_name=data.counterparty_name,
        sales_amount=data.sales_amount,
        tax_amount=tax_amt,
        total_amount=data.sales_amount + tax_amt,
        is_allowance=is_alw,
        source_type=None,
        source_id=None,
        status=TaxVoucherStatus.ACTIVE,
        vat_journal_entry_id=je_id,
        reclass_seq=0,
        custom_data={**data.custom_data, "gl_reclass_eligible": data.post_vat_journal},
        created_by=actor.user_id if actor else None,
        updated_by=actor.user_id if actor else None,
    )
    session.add(voucher)
    await session.commit()
    await session.refresh(voucher)
    return voucher


async def list_vouchers(
    session: AsyncSession,
    *,
    roc_year_month: str | None = None,
    direction: TaxDirection | None = None,
) -> Sequence[TwTaxVoucher]:
    require_permission("tw_tax.voucher.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwTaxPluginConfig)
    stmt = select(TwTaxVoucher).order_by(TwTaxVoucher.voucher_date, TwTaxVoucher.voucher_no)
    if roc_year_month is not None:
        stmt = stmt.where(TwTaxVoucher.roc_year_month == roc_year_month.strip())
    if direction is not None:
        stmt = stmt.where(TwTaxVoucher.direction == direction)
    return (await session.execute(stmt)).scalars().all()


async def _reclassify_input_voucher_deduction(
    session: AsyncSession,
    voucher: TwTaxVoucher,
    new_code: str,
    cfg: TwTaxPluginConfig,
) -> None:
    was_deductible = voucher.deduction_code in _DEDUCTIBLE_CODES
    now_deductible = new_code in _DEDUCTIBLE_CODES
    if was_deductible == now_deductible or voucher.tax_amount <= 0:
        return

    claim_debit, claim_credit = _voucher_gl_accounts(
        cfg, direction=TaxDirection.INPUT, is_allowance=voucher.is_allowance
    )
    if was_deductible and voucher.vat_journal_entry_id is not None:
        voucher.reclass_seq += 1
        reclass_id = uuid.uuid5(voucher.id, f"reclass:{voucher.reclass_seq}")
        await _post_vat_reclass_je(
            session,
            entry_date=voucher.voucher_date,
            source_type="tw_tax.input_deduction_rev",
            source_id=reclass_id,
            debit_code=claim_credit,
            credit_code=claim_debit,
            amount=voucher.tax_amount,
        )
        voucher.vat_journal_entry_id = None
    elif (
        now_deductible
        and voucher.vat_journal_entry_id is None
        and cfg.auto_post_vat_journal
        and bool(voucher.custom_data.get("gl_reclass_eligible", True))
    ):
        voucher.reclass_seq += 1
        reclass_id = uuid.uuid5(voucher.id, f"reclass:{voucher.reclass_seq}")
        voucher.vat_journal_entry_id = await _post_vat_reclass_je(
            session,
            entry_date=voucher.voucher_date,
            source_type="tw_tax.input_deduction_claim",
            source_id=reclass_id,
            debit_code=claim_debit,
            credit_code=claim_credit,
            amount=voucher.tax_amount,
        )


async def update_voucher(
    session: AsyncSession, voucher_id: uuid.UUID, data: TaxVoucherUpdate
) -> TwTaxVoucher:
    require_permission("tw_tax.voucher.manage")
    company_id = require_current_company_id()
    actor = current_actor_or_none()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwTaxPluginConfig)

    voucher = (
        await session.execute(
            select(TwTaxVoucher)
            .where(TwTaxVoucher.id == voucher_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if voucher is None:
        raise NotFoundError("TwTaxVoucher", voucher_id)
    if voucher.status == TaxVoucherStatus.VOIDED:
        raise ConflictError(f"Tax voucher {voucher.voucher_no} is voided")
    await _ensure_period_not_finalized(session, company_id, voucher.roc_year_month)

    if "deduction_code" in data.model_fields_set:
        if voucher.direction != TaxDirection.INPUT:
            raise DomainValidationError("deduction_code applies only to INPUT tax vouchers")
        if data.deduction_code is None:
            raise DomainValidationError("INPUT voucher cannot clear deduction_code")
        await _reclassify_input_voucher_deduction(session, voucher, data.deduction_code, cfg)
        voucher.deduction_code = data.deduction_code

    if "gui_number" in data.model_fields_set:
        voucher.gui_number = data.gui_number
    if "other_cert_no" in data.model_fields_set:
        voucher.other_cert_no = data.other_cert_no
    if "counterparty_tax_id" in data.model_fields_set:
        voucher.counterparty_tax_id = data.counterparty_tax_id

    voucher.updated_by = actor.user_id if actor else None
    await session.commit()
    await session.refresh(voucher)
    return voucher


async def void_manual_voucher(
    session: AsyncSession,
    voucher_id: uuid.UUID,
    data: TaxVoucherVoidRequest | None = None,
) -> TwTaxVoucher:
    require_permission("tw_tax.voucher.manage")
    company_id = require_current_company_id()
    actor = current_actor_or_none()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwTaxPluginConfig)

    voucher = (
        await session.execute(
            select(TwTaxVoucher)
            .where(TwTaxVoucher.id == voucher_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if voucher is None:
        raise NotFoundError("TwTaxVoucher", voucher_id)
    if voucher.source_type is not None:
        raise DomainValidationError(
            f"Source-linked tax voucher {voucher.voucher_no} ({voucher.source_type}) must be "
            "voided via its originating source document"
        )
    if voucher.status == TaxVoucherStatus.VOIDED:
        raise ConflictError(f"Tax voucher {voucher.voucher_no} is already voided")
    await _ensure_period_not_finalized(session, company_id, voucher.roc_year_month)

    voucher.status = TaxVoucherStatus.VOIDED
    voucher.voided_at = datetime.now(timezone.utc)  # noqa: UP017
    if data is not None and data.reason:
        voucher.custom_data = {**voucher.custom_data, "void_reason": data.reason}
    voucher.updated_by = actor.user_id if actor else None

    if voucher.vat_journal_entry_id is not None and voucher.tax_amount > 0:
        orig_debit, orig_credit = _voucher_gl_accounts(
            cfg, direction=voucher.direction, is_allowance=voucher.is_allowance
        )
        await _post_vat_reclass_je(
            session,
            entry_date=voucher.voucher_date,
            source_type="tw_tax.manual_voucher_void",
            source_id=voucher.id,
            debit_code=orig_credit,
            credit_code=orig_debit,
            amount=voucher.tax_amount,
        )
        voucher.vat_journal_entry_id = None

    await session.commit()
    await session.refresh(voucher)
    return voucher


# ---------------------------------------------------------------------------
# 401 Declaration Preview, Finalization, and 81-Byte Media Export
# ---------------------------------------------------------------------------


async def _resolve_declarant_ids(
    session: AsyncSession,
    cfg: TwTaxPluginConfig,
    *,
    override_ban: str | None = None,
    override_reg: str | None = None,
) -> tuple[str, str]:
    company_id = require_current_company_id()
    company = await masterdata_service.get_company_snapshot_unchecked(session, company_id)
    if company.functional_currency_code != "TWD":
        raise DomainValidationError(
            f"Taiwan 401 tax declaration requires functional_currency_code 'TWD' "
            f"(got {company.functional_currency_code!r})"
        )
    ban = override_ban or cfg.seller_tax_id
    if ban is None:
        ban = _extract_valid_ban(company.custom_data)
    if ban is None:
        ban = "00000000"
    reg = override_reg or cfg.tax_registration_no or "000000000"
    try:
        if ban != "00000000":
            validate_tw_ban(ban)
        if reg != "000000000":
            validate_tax_registration_no(reg)
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc
    return ban, reg


async def _previous_period_carry_forward(session: AsyncSession, roc_ym: str) -> Decimal:
    prev_ym = prev_roc_bimonth(roc_ym)
    if prev_ym is None:
        return _ZERO
    prior = (
        await session.execute(
            select(TwTaxDeclaration.carry_forward_offset_tax).where(
                TwTaxDeclaration.roc_year_month == prev_ym,
                TwTaxDeclaration.status == TaxDeclarationStatus.FINALIZED,
            )
        )
    ).scalar_one_or_none()
    return prior if prior is not None else _ZERO


def _accumulate_401_buckets(vouchers: Sequence[TwTaxVoucher]) -> dict[str, Decimal]:
    b: dict[str, Decimal] = {
        "out_taxable": _ZERO,
        "out_zero": _ZERO,
        "out_exempt": _ZERO,
        "out_alw_sales": _ZERO,
        "out_tax": _ZERO,
        "out_alw_tax": _ZERO,
        "in_goods": _ZERO,
        "in_assets": _ZERO,
        "in_alw_amt": _ZERO,
        "in_ded_tax": _ZERO,
        "in_alw_tax": _ZERO,
        "in_nonded_amt": _ZERO,
        "in_nonded_tax": _ZERO,
    }
    for v in vouchers:
        if v.status == TaxVoucherStatus.VOIDED:
            continue
        if v.direction == TaxDirection.OUTPUT:
            if v.is_allowance:
                b["out_alw_sales"] += v.sales_amount
                b["out_alw_tax"] += v.tax_amount
            else:
                if v.tax_type in (TaxType.TAXABLE, TaxType.SPECIAL):
                    b["out_taxable"] += v.sales_amount
                elif v.tax_type == TaxType.ZERO_RATED:
                    b["out_zero"] += v.sales_amount
                elif v.tax_type == TaxType.EXEMPT:
                    b["out_exempt"] += v.sales_amount
                b["out_tax"] += v.tax_amount
        elif v.is_allowance:
            if v.deduction_code in _DEDUCTIBLE_CODES:
                b["in_alw_amt"] += v.sales_amount
                b["in_alw_tax"] += v.tax_amount
            else:
                b["in_nonded_amt"] -= v.sales_amount
                b["in_nonded_tax"] -= v.tax_amount
        elif v.deduction_code == "1":
            b["in_goods"] += v.sales_amount
            b["in_ded_tax"] += v.tax_amount
        elif v.deduction_code == "2":
            b["in_assets"] += v.sales_amount
            b["in_ded_tax"] += v.tax_amount
        else:
            b["in_nonded_amt"] += v.sales_amount
            b["in_nonded_tax"] += v.tax_amount
    b["in_nonded_amt"] = max(_ZERO, b["in_nonded_amt"])
    b["in_nonded_tax"] = max(_ZERO, b["in_nonded_tax"])
    return b


def _compute_401_metrics(
    vouchers: Sequence[TwTaxVoucher],
    *,
    roc_ym: str,
    seller_ban: str,
    tax_reg_no: str,
    previous_offset_tax: Decimal,
    status: TaxDeclarationStatus,
) -> tuple[Declaration401Summary, str]:
    b = _accumulate_401_buckets(vouchers)
    net_out_tax = b["out_tax"] - b["out_alw_tax"]
    net_in_tax = b["in_ded_tax"] - b["in_alw_tax"]
    balance = net_out_tax - net_in_tax - previous_offset_tax
    if balance >= 0:
        net_payable = balance
        carry_forward = _ZERO
    else:
        net_payable = _ZERO
        carry_forward = -balance

    try:
        media_txt = build_401_media_txt(
            vouchers,
            declarant_tax_reg_no=tax_reg_no,
            declarant_ban=seller_ban,
        )
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc
    media_count = len([ln for ln in media_txt.splitlines() if ln])

    summary = Declaration401Summary(
        roc_year_month=roc_ym,
        status=status,
        seller_tax_id=seller_ban,
        tax_registration_no=tax_reg_no,
        previous_offset_tax=previous_offset_tax,
        output_taxable_sales=b["out_taxable"],
        output_zero_rated_sales=b["out_zero"],
        output_exempt_sales=b["out_exempt"],
        output_allowance_sales=b["out_alw_sales"],
        output_tax=b["out_tax"],
        output_allowance_tax=b["out_alw_tax"],
        input_deductible_goods_amount=b["in_goods"],
        input_deductible_assets_amount=b["in_assets"],
        input_deductible_allowance_amount=b["in_alw_amt"],
        input_deductible_tax=b["in_ded_tax"],
        input_allowance_tax=b["in_alw_tax"],
        input_nondeductible_amount=b["in_nonded_amt"],
        input_nondeductible_tax=b["in_nonded_tax"],
        net_output_tax=net_out_tax,
        net_input_deductible_tax=net_in_tax,
        net_tax_payable=net_payable,
        carry_forward_offset_tax=carry_forward,
        media_record_count=media_count,
    )
    return summary, media_txt


async def preview_declaration_401(
    session: AsyncSession,
    roc_year_month: str,
    *,
    previous_offset_tax: Decimal | str | int | None = None,
) -> tuple[Declaration401Summary, str]:
    require_permission("tw_tax.declaration.read")
    require_current_company_id()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwTaxPluginConfig)
    try:
        roc_ym = validate_roc_ym_param(roc_year_month)
        parsed_prev = (
            parse_bounded_decimal(previous_offset_tax, field_name="previous_offset_tax")
            if previous_offset_tax is not None
            else None
        )
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc
    if parsed_prev is not None and parsed_prev < 0:
        raise DomainValidationError("previous_offset_tax cannot be negative")

    finalized = (
        await session.execute(
            select(TwTaxDeclaration).where(
                TwTaxDeclaration.roc_year_month == roc_ym,
                TwTaxDeclaration.status == TaxDeclarationStatus.FINALIZED,
            )
        )
    ).scalar_one_or_none()
    if finalized is not None and parsed_prev is None:
        return (
            Declaration401Summary.model_validate(finalized.summary_snapshot),
            finalized.media_txt_content,
        )

    seller_ban, tax_reg = await _resolve_declarant_ids(session, cfg)
    prev_offset = (
        parsed_prev
        if parsed_prev is not None
        else await _previous_period_carry_forward(session, roc_ym)
    )
    vouchers = (
        (
            await session.execute(
                select(TwTaxVoucher)
                .where(TwTaxVoucher.roc_year_month == roc_ym)
                .order_by(
                    TwTaxVoucher.direction, TwTaxVoucher.voucher_date, TwTaxVoucher.voucher_no
                )
            )
        )
        .scalars()
        .all()
    )
    return _compute_401_metrics(
        vouchers,
        roc_ym=roc_ym,
        seller_ban=seller_ban,
        tax_reg_no=tax_reg,
        previous_offset_tax=prev_offset,
        status=TaxDeclarationStatus.DRAFT,
    )


def _apply_finalized_fields(
    decl: TwTaxDeclaration,
    *,
    seller_ban: str,
    tax_reg: str,
    prev_offset: Decimal,
    summary: Declaration401Summary,
    media_txt: str,
    now: datetime,
    actor_user_id: uuid.UUID | None,
) -> None:
    decl.status = TaxDeclarationStatus.FINALIZED
    decl.seller_tax_id = seller_ban
    decl.tax_registration_no = tax_reg
    decl.previous_offset_tax = prev_offset
    decl.output_taxable_sales = summary.output_taxable_sales
    decl.output_zero_rated_sales = summary.output_zero_rated_sales
    decl.output_exempt_sales = summary.output_exempt_sales
    decl.output_allowance_sales = summary.output_allowance_sales
    decl.output_tax = summary.output_tax
    decl.output_allowance_tax = summary.output_allowance_tax
    decl.input_deductible_goods_amount = summary.input_deductible_goods_amount
    decl.input_deductible_assets_amount = summary.input_deductible_assets_amount
    decl.input_deductible_allowance_amount = summary.input_deductible_allowance_amount
    decl.input_deductible_tax = summary.input_deductible_tax
    decl.input_allowance_tax = summary.input_allowance_tax
    decl.net_tax_payable = summary.net_tax_payable
    decl.carry_forward_offset_tax = summary.carry_forward_offset_tax
    decl.summary_snapshot = summary.model_dump(mode="json")
    decl.media_txt_content = media_txt
    decl.finalized_at = now
    decl.finalized_by = actor_user_id
    decl.updated_by = actor_user_id


async def finalize_declaration_401(
    session: AsyncSession,
    roc_year_month: str,
    data: DeclarationFinalizeRequest,
) -> TwTaxDeclaration:
    require_permission("tw_tax.declaration.manage")
    company_id = require_current_company_id()
    actor = current_actor_or_none()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwTaxPluginConfig)
    try:
        roc_ym = validate_roc_ym_param(roc_year_month)
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc

    await masterdata_service.lock_company_unchecked(session, company_id)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"{company_id}:tw_tax_decl:{roc_ym}"},
    )
    existing = (
        await session.execute(
            select(TwTaxDeclaration)
            .where(TwTaxDeclaration.roc_year_month == roc_ym)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if existing is not None and existing.status == TaxDeclarationStatus.FINALIZED:
        raise ConflictError(f"VAT declaration for period {roc_ym} is already FINALIZED")

    later_finalized = (
        await session.execute(
            select(TwTaxDeclaration.roc_year_month)
            .where(
                TwTaxDeclaration.roc_year_month > roc_ym,
                TwTaxDeclaration.status == TaxDeclarationStatus.FINALIZED,
            )
            .order_by(TwTaxDeclaration.roc_year_month)
            .limit(1)
        )
    ).scalar_one_or_none()
    if later_finalized is not None:
        raise ConflictError(
            f"Cannot finalize period {roc_ym} after later period {later_finalized} is FINALIZED"
        )

    seller_ban, tax_reg = await _resolve_declarant_ids(
        session,
        cfg,
        override_ban=data.seller_tax_id,
        override_reg=data.tax_registration_no,
    )
    if seller_ban == "00000000" or tax_reg == "000000000":
        raise DomainValidationError(
            "Valid 8-digit seller_tax_id and 9-digit tax_registration_no are required to finalize "
            "401 declaration"
        )

    prev_offset = (
        data.previous_offset_tax
        if data.previous_offset_tax is not None
        else await _previous_period_carry_forward(session, roc_ym)
    )
    vouchers = (
        (
            await session.execute(
                select(TwTaxVoucher)
                .where(TwTaxVoucher.roc_year_month == roc_ym)
                .order_by(
                    TwTaxVoucher.direction, TwTaxVoucher.voucher_date, TwTaxVoucher.voucher_no
                )
            )
        )
        .scalars()
        .all()
    )
    summary, media_txt = _compute_401_metrics(
        vouchers,
        roc_ym=roc_ym,
        seller_ban=seller_ban,
        tax_reg_no=tax_reg,
        previous_offset_tax=prev_offset,
        status=TaxDeclarationStatus.FINALIZED,
    )
    now = datetime.now(timezone.utc)  # noqa: UP017
    actor_id = actor.user_id if actor else None
    if existing is not None:
        decl = existing
    else:
        decl = TwTaxDeclaration(
            company_id=company_id,
            roc_year_month=roc_ym,
            status=TaxDeclarationStatus.FINALIZED,
            seller_tax_id=seller_ban,
            tax_registration_no=tax_reg,
            previous_offset_tax=prev_offset,
            output_taxable_sales=_ZERO,
            output_zero_rated_sales=_ZERO,
            output_exempt_sales=_ZERO,
            output_allowance_sales=_ZERO,
            output_tax=_ZERO,
            output_allowance_tax=_ZERO,
            input_deductible_goods_amount=_ZERO,
            input_deductible_assets_amount=_ZERO,
            input_deductible_allowance_amount=_ZERO,
            input_deductible_tax=_ZERO,
            input_allowance_tax=_ZERO,
            net_tax_payable=_ZERO,
            carry_forward_offset_tax=_ZERO,
            summary_snapshot={},
            media_txt_content="",
            created_by=actor_id,
        )
        session.add(decl)

    _apply_finalized_fields(
        decl,
        seller_ban=seller_ban,
        tax_reg=tax_reg,
        prev_offset=prev_offset,
        summary=summary,
        media_txt=media_txt,
        now=now,
        actor_user_id=actor_id,
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(f"VAT declaration for period {roc_ym} is already FINALIZED") from exc
    await session.refresh(decl)
    return decl
