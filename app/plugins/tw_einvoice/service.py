"""Service layer for `tw_einvoice` Taiwan electronic invoice plugin (ADR-019).

Import-linter compliant: uses only `app.core.*`, `app.modules.{masterdata,receivables}`,
`app.plugins.tw_common`, and `app.plugins.tw_einvoice` (no cross-module models/routers).
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import events
from app.core.authorization import require_current_actor, require_permission
from app.core.crypto import (
    decrypt_secret,
    encrypt_secret,
    needs_reencryption,
    rotate_encrypted_secret,
)
from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
    SecretDecryptionError,
)
from app.core.hooks import HookContext
from app.core.plugins import get_current_plugin_config, resolve_plugin_config_or_raise
from app.core.tenancy import require_current_company_id
from app.modules.masterdata import service as masterdata_service
from app.modules.receivables import service as receivables_service
from app.plugins.tw_common.validators import (
    compute_twd_vat_exclusive,
    date_to_roc_bimonth,
    roc_bimonth_date_range,
    round_twd_integer_money,
    split_twd_vat_inclusive,
    taiwan_today,
    to_taiwan_datetime,
    validate_tw_ban,
)
from app.plugins.tw_einvoice.events import (
    TW_EINVOICE_ALLOWANCE_ISSUED_EVENT_TYPE,
    TW_EINVOICE_ALLOWANCE_VOIDED_EVENT_TYPE,
    TW_EINVOICE_ISSUED_EVENT_TYPE,
    TW_EINVOICE_VOIDED_EVENT_TYPE,
)
from app.plugins.tw_einvoice.gateway import resolve_gateway_adapter
from app.plugins.tw_einvoice.models import (
    EInvoiceAllowanceStatus,
    EInvoiceCarrierType,
    EInvoiceDocStatus,
    EInvoiceTaxType,
    EInvoiceTransmissionStatus,
    EInvoiceXmlMessageType,
    TwEInvoiceAllowance,
    TwEInvoiceAllowanceLine,
    TwEInvoiceDocument,
    TwEInvoiceGatewayConfig,
    TwEInvoiceLine,
    TwEInvoiceTrack,
    TwEInvoiceTransmission,
)
from app.plugins.tw_einvoice.schemas import (
    EInvoiceAllowanceCreate,
    EInvoiceIssueRequest,
    EInvoiceTrackCreate,
    EInvoiceTrackRead,
    GatewayConfigRead,
    GatewayConfigUpsert,
    TwEInvoicePluginConfig,
)
from app.plugins.tw_einvoice.xml_mig40 import (
    build_f0401_xml,
    build_f0501_xml,
    build_g0401_xml,
    build_g0501_xml,
    compute_xml_sha256,
)

PLUGIN_NAME = "tw_einvoice"
_ZERO = Decimal("0.000000")
_MONEY_QUANTUM = Decimal("0.000001")


def _validate_ban_or_422(tax_id: str, *, strict_legacy_mod10: bool, label: str) -> str:
    try:
        return validate_tw_ban(tax_id, strict_legacy_mod10=strict_legacy_mod10)
    except ValueError as exc:
        raise DomainValidationError(f"{label}: {exc}") from exc


def _to_gateway_read(row: TwEInvoiceGatewayConfig) -> GatewayConfigRead:
    return GatewayConfigRead(
        id=row.id,
        company_id=row.company_id,
        seller_tax_id=row.seller_tax_id,
        seller_name=row.seller_name,
        seller_address=row.seller_address,
        gateway_mode=row.gateway_mode,
        turnkey_routing_id=row.turnkey_routing_id,
        api_endpoint=row.api_endpoint,
        has_api_secret=bool(row.encrypted_api_secret),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_track_read(row: TwEInvoiceTrack) -> EInvoiceTrackRead:
    remaining = max(0, row.end_no - row.next_no + 1)
    return EInvoiceTrackRead(
        id=row.id,
        company_id=row.company_id,
        roc_year_month=row.roc_year_month,
        track_prefix=row.track_prefix,
        start_no=row.start_no,
        end_no=row.end_no,
        next_no=row.next_no,
        remaining_count=remaining,
        last_issued_date=row.last_issued_date,
        is_active=row.is_active,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _record_xml_transmission(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    gw_config: TwEInvoiceGatewayConfig,
    cfg: TwEInvoicePluginConfig,
    message_type: EInvoiceXmlMessageType,
    xml_payload: str,
    document_id: uuid.UUID | None = None,
    allowance_id: uuid.UUID | None = None,
) -> TwEInvoiceTransmission:
    digest = compute_xml_sha256(xml_payload)
    if cfg.auto_transmit_xml:
        adapter = resolve_gateway_adapter(gw_config.gateway_mode)
        dispatch = await adapter.transmit(
            config=gw_config,
            message_type=message_type,
            payload_sha256=digest,
        )
        tx_status = dispatch.status
        gateway_ref = dispatch.gateway_ref
        error_message = dispatch.error_message
        transmitted_at = dispatch.transmitted_at
    else:
        tx_status = EInvoiceTransmissionStatus.GENERATED
        gateway_ref = None
        error_message = None
        transmitted_at = None

    tx = TwEInvoiceTransmission(
        company_id=company_id,
        document_id=document_id,
        allowance_id=allowance_id,
        message_type=message_type,
        status=tx_status,
        xml_payload=xml_payload,
        payload_sha256=digest,
        gateway_ref=gateway_ref,
        error_message=error_message,
        transmitted_at=transmitted_at,
        created_by=actor_id,
    )
    session.add(tx)
    await session.flush()
    return tx


# ---------------------------------------------------------------------------
# Seller Profile & Encrypted Gateway Config
# ---------------------------------------------------------------------------


async def upsert_gateway_config(
    session: AsyncSession, data: GatewayConfigUpsert
) -> GatewayConfigRead:
    require_permission("tw_einvoice.config.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    seller_tax_id = _validate_ban_or_422(
        data.seller_tax_id,
        strict_legacy_mod10=cfg.strict_legacy_ban_mod10,
        label="seller_tax_id",
    )

    await masterdata_service.lock_company_unchecked(session, company_id)
    res = await session.execute(
        select(TwEInvoiceGatewayConfig).with_for_update().execution_options(populate_existing=True)
    )
    existing = res.scalar_one_or_none()

    if existing is None:
        encrypted_secret = encrypt_secret(data.api_secret) if data.api_secret else None
        row = TwEInvoiceGatewayConfig(
            company_id=company_id,
            seller_tax_id=seller_tax_id,
            seller_name=data.seller_name,
            seller_address=data.seller_address,
            gateway_mode=data.gateway_mode,
            turnkey_routing_id=data.turnkey_routing_id,
            api_endpoint=data.api_endpoint,
            encrypted_api_secret=encrypted_secret,
            created_by=actor.user_id,
            updated_by=actor.user_id,
        )
        session.add(row)
    else:
        existing.seller_tax_id = seller_tax_id
        existing.seller_name = data.seller_name
        existing.seller_address = data.seller_address
        existing.gateway_mode = data.gateway_mode
        existing.turnkey_routing_id = data.turnkey_routing_id
        existing.api_endpoint = data.api_endpoint
        if data.clear_api_secret:
            existing.encrypted_api_secret = None
        elif data.api_secret is not None:
            existing.encrypted_api_secret = encrypt_secret(data.api_secret)
        existing.updated_by = actor.user_id
        row = existing

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("E-invoice gateway config conflicts with existing record") from exc
    await session.refresh(row)
    return _to_gateway_read(row)


async def get_gateway_config(session: AsyncSession) -> GatewayConfigRead:
    require_permission("tw_einvoice.config.manage")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    res = await session.execute(select(TwEInvoiceGatewayConfig))
    row = res.scalar_one_or_none()
    if row is None:
        raise NotFoundError("TwEInvoiceGatewayConfig", "active_company")
    return _to_gateway_read(row)


async def _lock_gateway_config_for_company(
    session: AsyncSession, company_id: uuid.UUID
) -> TwEInvoiceGatewayConfig | None:
    await masterdata_service.lock_company_unchecked(session, company_id)
    return (
        await session.execute(
            select(TwEInvoiceGatewayConfig)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def rotate_gateway_secret(session: AsyncSession) -> GatewayConfigRead:
    """Re-encrypt `encrypted_api_secret` using primary `MultiFernet` key (ADR-018/019)."""
    require_permission("tw_einvoice.config.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)

    row = await _lock_gateway_config_for_company(session, company_id)
    if row is None:
        await session.rollback()
        raise NotFoundError("TwEInvoiceGatewayConfig", "active_company")
    if not row.encrypted_api_secret:
        await session.commit()
        return _to_gateway_read(row)
    try:
        plaintext = decrypt_secret(row.encrypted_api_secret)
        row.encrypted_api_secret = encrypt_secret(plaintext)
    except SecretDecryptionError as exc:
        await session.rollback()
        raise ConflictError(
            "Cannot rotate gateway secret: current secret cannot be decrypted with active keys"
        ) from exc
    except Exception:
        await session.rollback()
        raise
    row.updated_by = actor.user_id
    await session.commit()
    await session.refresh(row)
    return _to_gateway_read(row)


async def reencrypt_gateway_secrets(session: AsyncSession) -> int:
    """Encrypt plaintext or rotate retired-key gateway API secret to active primary key."""
    require_permission("tw_einvoice.config.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()

    row = await _lock_gateway_config_for_company(session, company_id)
    if row is None or not row.encrypted_api_secret:
        await session.commit()
        return 0
    try:
        if not needs_reencryption(row.encrypted_api_secret):
            await session.commit()
            return 0
        row.encrypted_api_secret = rotate_encrypted_secret(row.encrypted_api_secret)
    except SecretDecryptionError as exc:
        await session.rollback()
        raise ConflictError(
            "Cannot re-encrypt gateway secret: current secret cannot be decrypted with active keys"
        ) from exc
    except Exception:
        await session.rollback()
        raise
    row.updated_by = actor.user_id
    await session.commit()
    return 1


# ---------------------------------------------------------------------------
# Number Tracks (字軌管理)
# ---------------------------------------------------------------------------


async def create_track(session: AsyncSession, data: EInvoiceTrackCreate) -> EInvoiceTrackRead:
    require_permission("tw_einvoice.track.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)

    await masterdata_service.lock_company_unchecked(session, company_id)
    overlap_stmt = select(TwEInvoiceTrack).where(
        TwEInvoiceTrack.roc_year_month == data.roc_year_month,
        TwEInvoiceTrack.track_prefix == data.track_prefix,
        TwEInvoiceTrack.start_no <= data.end_no,
        TwEInvoiceTrack.end_no >= data.start_no,
    )
    existing_overlap = (await session.execute(overlap_stmt)).scalar_one_or_none()
    if existing_overlap is not None:
        raise ConflictError(
            f"Track range {data.track_prefix} [{data.start_no:08d}-{data.end_no:08d}] "
            f"for period {data.roc_year_month} overlaps existing track {existing_overlap.id}"
        )

    track = TwEInvoiceTrack(
        company_id=company_id,
        roc_year_month=data.roc_year_month,
        track_prefix=data.track_prefix,
        start_no=data.start_no,
        end_no=data.end_no,
        next_no=data.start_no,
        last_issued_date=None,
        is_active=data.is_active,
        created_by=actor.user_id,
        updated_by=actor.user_id,
    )
    session.add(track)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("E-invoice track conflicts with existing track") from exc
    await session.refresh(track)
    return _to_track_read(track)


async def list_tracks(
    session: AsyncSession, *, roc_year_month: str | None = None
) -> list[EInvoiceTrackRead]:
    require_permission("tw_einvoice.track.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    stmt = select(TwEInvoiceTrack).order_by(
        TwEInvoiceTrack.roc_year_month,
        TwEInvoiceTrack.track_prefix,
        TwEInvoiceTrack.start_no,
    )
    if roc_year_month is not None:
        stmt = stmt.where(TwEInvoiceTrack.roc_year_month == roc_year_month.strip())
    rows = (await session.execute(stmt)).scalars().all()
    return [_to_track_read(r) for r in rows]


# ---------------------------------------------------------------------------
# E-Invoice Issue & Void
# ---------------------------------------------------------------------------


def _resolve_carrier_and_print_mark(
    data: EInvoiceIssueRequest, *, buyer_tax_id: str | None
) -> tuple[EInvoiceCarrierType, str | None, str | None, str]:
    if buyer_tax_id is not None:
        if data.love_code is not None or data.carrier_type == EInvoiceCarrierType.LOVE_CODE:
            raise DomainValidationError("B2B invoice with buyer_tax_id cannot be donated")
        if (
            data.carrier_type
            in (
                EInvoiceCarrierType.MOBILE_BARCODE,
                EInvoiceCarrierType.CDC_BARCODE,
            )
            or data.carrier_id is not None
        ):
            raise DomainValidationError(
                "B2B invoice with buyer_tax_id cannot use B2C personal carrier"
            )
        c_type = data.carrier_type or EInvoiceCarrierType.PAPER_B2B
        print_mark = data.print_mark or ("Y" if c_type == EInvoiceCarrierType.PAPER_B2B else "N")
        return c_type, None, None, print_mark

    if data.carrier_type == EInvoiceCarrierType.PAPER_B2B:
        raise DomainValidationError("PAPER_B2B carrier requires buyer_tax_id")

    if data.carrier_type == EInvoiceCarrierType.LOVE_CODE or data.love_code is not None:
        if data.carrier_id is not None:
            raise DomainValidationError("Cannot combine donation love_code with carrier_id")
        if not data.love_code:
            raise DomainValidationError("love_code is required for LOVE_CODE carrier")
        if data.print_mark == "Y":
            raise DomainValidationError("Donated invoice must have print_mark='N'")
        return EInvoiceCarrierType.LOVE_CODE, None, data.love_code, "N"

    if data.carrier_type in (EInvoiceCarrierType.MOBILE_BARCODE, EInvoiceCarrierType.CDC_BARCODE):
        if data.print_mark == "Y":
            raise DomainValidationError("Carrier-bound invoice must have print_mark='N'")
        return data.carrier_type, data.carrier_id, None, "N"

    if data.carrier_id is not None:
        raise DomainValidationError("Specify carrier_type when providing carrier_id")

    if data.print_mark == "N":
        raise DomainValidationError(
            "B2C invoice without carrier or donation love_code must be printed (print_mark='Y')"
        )
    return EInvoiceCarrierType.NONE, None, None, "Y"


def _compute_amounts(
    *,
    gross_or_net_sum: Decimal,
    tax_type: EInvoiceTaxType,
    tax_inclusive: bool,
    vat_rate: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    if tax_type != EInvoiceTaxType.TAXABLE:
        amt = round_twd_integer_money(gross_or_net_sum)
        return amt, _ZERO, amt
    if tax_inclusive:
        sales_amt, tax_amt = split_twd_vat_inclusive(gross_or_net_sum, rate=vat_rate)
        return sales_amt, tax_amt, (sales_amt + tax_amt).quantize(_MONEY_QUANTUM)
    sales_amt = round_twd_integer_money(gross_or_net_sum)
    tax_amt = compute_twd_vat_exclusive(sales_amt, rate=vat_rate)
    return sales_amt, tax_amt, (sales_amt + tax_amt).quantize(_MONEY_QUANTUM)


async def _lock_track_for_issue(
    session: AsyncSession,
    *,
    track_id: uuid.UUID | None,
    roc_ym: str,
    issued_date: date,
) -> TwEInvoiceTrack:
    if track_id is not None:
        track = (
            await session.execute(
                select(TwEInvoiceTrack)
                .where(TwEInvoiceTrack.id == track_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if track is None:
            raise NotFoundError("TwEInvoiceTrack", track_id)
        if not track.is_active:
            raise ConflictError(f"E-invoice track {track_id} is inactive")
        if track.roc_year_month != roc_ym:
            raise DomainValidationError(
                f"issued_date {issued_date} (period {roc_ym}) does not match track period "
                f"{track.roc_year_month}"
            )
    else:
        track = (
            await session.execute(
                select(TwEInvoiceTrack)
                .where(
                    TwEInvoiceTrack.roc_year_month == roc_ym,
                    TwEInvoiceTrack.is_active.is_(True),
                    TwEInvoiceTrack.next_no <= TwEInvoiceTrack.end_no,
                    or_(
                        TwEInvoiceTrack.last_issued_date.is_(None),
                        TwEInvoiceTrack.last_issued_date <= issued_date,
                    ),
                )
                .order_by(TwEInvoiceTrack.track_prefix, TwEInvoiceTrack.start_no)
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if track is None:
            raise ConflictError(
                f"No active chronologically eligible e-invoice track available for period {roc_ym} "
                f"on {issued_date}"
            )

    if track.next_no > track.end_no:
        raise ConflictError(
            f"E-invoice track {track.track_prefix} ({track.roc_year_month}) is exhausted"
        )
    if track.last_issued_date is not None and issued_date < track.last_issued_date:
        raise DomainValidationError(
            f"issued_date {issued_date} cannot precede track {track.track_prefix}'s "
            f"last_issued_date {track.last_issued_date} (chronological GUI order violation)"
        )

    prior_max_date = (
        await session.execute(
            select(func.max(TwEInvoiceTrack.last_issued_date)).where(
                TwEInvoiceTrack.roc_year_month == track.roc_year_month,
                TwEInvoiceTrack.track_prefix == track.track_prefix,
                TwEInvoiceTrack.start_no < track.start_no,
            )
        )
    ).scalar_one()
    if prior_max_date is not None and issued_date < prior_max_date:
        raise DomainValidationError(
            f"issued_date {issued_date} cannot precede earlier {track.track_prefix} range "
            f"last_issued_date {prior_max_date}"
        )
    return track


async def _prepare_issue_source_context(
    session: AsyncSession,
    data: EInvoiceIssueRequest,
    cfg: TwEInvoicePluginConfig,
) -> tuple[
    date,
    str | None,
    str,
    list[tuple[str, Decimal, str | None, Decimal, Decimal]],
    Decimal,
    bool,
]:
    buyer_tax_id = data.buyer_tax_id
    buyer_name = data.buyer_name.strip() if data.buyer_name else None
    lines_data: list[tuple[str, Decimal, str | None, Decimal, Decimal]] = []

    company_id = require_current_company_id()
    company = await masterdata_service.get_company_snapshot_unchecked(session, company_id)
    if company.functional_currency_code != "TWD":
        raise DomainValidationError(
            f"Taiwan e-invoice requires functional_currency_code 'TWD' "
            f"(got {company.functional_currency_code!r})"
        )

    if data.receivables_invoice_id is not None:
        ar_inv = await receivables_service.get_invoice_for_localization_unchecked(
            session, data.receivables_invoice_id, for_share=True
        )
        if ar_inv.currency_code != "TWD":
            raise DomainValidationError(
                f"Cannot issue Taiwan e-invoice for non-TWD invoice {ar_inv.invoice_no} "
                f"(currency_code={ar_inv.currency_code!r})"
            )
        inv_status = str(ar_inv.status.value if hasattr(ar_inv.status, "value") else ar_inv.status)
        if inv_status == "voided":
            raise DomainValidationError(
                f"Cannot issue e-invoice for voided receivables invoice {ar_inv.invoice_no}"
            )
        issued_date = data.issued_date or ar_inv.invoice_date
        if issued_date < ar_inv.invoice_date:
            raise DomainValidationError(
                f"E-invoice issued_date {issued_date} cannot precede AR invoice_date "
                f"{ar_inv.invoice_date}"
            )
        if buyer_tax_id is None:
            customer = await masterdata_service.get_customer_snapshot_unchecked(
                session, ar_inv.customer_id
            )
            raw_ban = customer.custom_data.get("tax_id")
            if isinstance(raw_ban, str) and raw_ban.strip():
                buyer_tax_id = raw_ban.strip()
        if not buyer_name:
            buyer_name = ar_inv.snapshot_customer_name
        for ln in ar_inv.lines:
            lines_data.append((ln.description, ln.qty, ln.uom_code, ln.unit_price, ln.amount))
        lines_sum = ar_inv.total
        effective_tax_inclusive = (
            data.tax_inclusive if data.tax_inclusive is not None else cfg.ar_invoice_tax_inclusive
        )
    else:
        issued_date = data.issued_date or taiwan_today()
        lines_sum = _ZERO
        for ln_in in data.lines:
            line_amt = (
                ln_in.amount
                if ln_in.amount is not None
                else (ln_in.qty * ln_in.unit_price).quantize(
                    _MONEY_QUANTUM, rounding=ROUND_HALF_EVEN
                )
            )
            lines_data.append(
                (ln_in.description, ln_in.qty, ln_in.unit, ln_in.unit_price, line_amt)
            )
            lines_sum += line_amt
        effective_tax_inclusive = data.tax_inclusive if data.tax_inclusive is not None else True

    if buyer_tax_id is not None:
        buyer_tax_id = _validate_ban_or_422(
            buyer_tax_id,
            strict_legacy_mod10=cfg.strict_legacy_ban_mod10,
            label="buyer_tax_id",
        )
        if not buyer_name:
            raise DomainValidationError("buyer_name is required for B2B invoice with buyer_tax_id")
    elif not buyer_name:
        buyer_name = "消費者"

    if lines_sum <= 0:
        raise DomainValidationError("Invoice lines sum must be positive")

    return (
        issued_date,
        buyer_tax_id,
        buyer_name,
        lines_data,
        lines_sum,
        effective_tax_inclusive,
    )


async def issue_document(session: AsyncSession, data: EInvoiceIssueRequest) -> TwEInvoiceDocument:
    require_permission("tw_einvoice.document.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)

    gw_config = (await session.execute(select(TwEInvoiceGatewayConfig))).scalar_one_or_none()
    if gw_config is None:
        raise DomainValidationError(
            "Configure /api/v1/tw/einvoice/gateway-config before issuing e-invoices"
        )

    (
        issued_date,
        buyer_tax_id,
        buyer_name,
        lines_data,
        lines_sum,
        effective_tax_inclusive,
    ) = await _prepare_issue_source_context(session, data, cfg)

    carrier_type, carrier_id, love_code, print_mark = _resolve_carrier_and_print_mark(
        data, buyer_tax_id=buyer_tax_id
    )
    sales_amount, tax_amount, total_amount = _compute_amounts(
        gross_or_net_sum=lines_sum,
        tax_type=data.tax_type,
        tax_inclusive=effective_tax_inclusive,
        vat_rate=cfg.vat_rate,
    )
    if total_amount <= 0:
        raise DomainValidationError("Invoice total_amount must be at least 1 TWD")

    try:
        roc_ym = date_to_roc_bimonth(issued_date)
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc

    track = await _lock_track_for_issue(
        session, track_id=data.track_id, roc_ym=roc_ym, issued_date=issued_date
    )
    seq_no = track.next_no
    track.next_no = seq_no + 1
    track.last_issued_date = issued_date
    track.updated_by = actor.user_id
    gui_number = f"{track.track_prefix}{seq_no:08d}"

    doc = TwEInvoiceDocument(
        company_id=company_id,
        track_id=track.id,
        receivables_invoice_id=data.receivables_invoice_id,
        gui_number=gui_number,
        roc_year_month=roc_ym,
        issued_date=issued_date,
        issued_at=datetime.now(timezone.utc),  # noqa: UP017
        seller_tax_id=gw_config.seller_tax_id,
        seller_name=gw_config.seller_name,
        buyer_tax_id=buyer_tax_id,
        buyer_name=buyer_name,
        tax_type=data.tax_type,
        sales_amount=sales_amount,
        tax_amount=tax_amount,
        total_amount=total_amount,
        carrier_type=carrier_type,
        carrier_id=carrier_id,
        love_code=love_code,
        print_mark=print_mark,
        random_number=f"{secrets.randbelow(10000):04d}",
        status=EInvoiceDocStatus.ISSUED,
        custom_data=data.custom_data,
        created_by=actor.user_id,
        updated_by=actor.user_id,
    )
    doc.lines = [
        TwEInvoiceLine(
            company_id=company_id,
            line_no=idx,
            description=desc,
            qty=qty,
            unit=unit,
            unit_price=unit_price,
            amount=line_amt,
        )
        for idx, (desc, qty, unit, unit_price, line_amt) in enumerate(lines_data, start=1)
    ]
    session.add(doc)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "E-invoice violates uniqueness or receivables invoice already has a live GUI document"
        ) from exc

    xml_payload = build_f0401_xml(
        doc, seller_address=gw_config.seller_address, tax_rate=cfg.vat_rate
    )
    await _record_xml_transmission(
        session,
        company_id=company_id,
        actor_id=actor.user_id,
        gw_config=gw_config,
        cfg=cfg,
        message_type=EInvoiceXmlMessageType.F0401,
        xml_payload=xml_payload,
        document_id=doc.id,
    )

    await events.publish(
        session,
        TW_EINVOICE_ISSUED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": doc.id,
            "receivables_invoice_id": doc.receivables_invoice_id,
            "gui_number": doc.gui_number,
            "roc_year_month": doc.roc_year_month,
            "issued_date": doc.issued_date,
            "seller_tax_id": doc.seller_tax_id,
            "buyer_tax_id": doc.buyer_tax_id,
            "buyer_name": doc.buyer_name,
            "tax_type": doc.tax_type.value,
            "sales_amount": doc.sales_amount,
            "tax_amount": doc.tax_amount,
            "total_amount": doc.total_amount,
        },
    )

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("E-invoice commit conflicted with existing record") from exc
    return await load_document_unchecked(session, doc.id)


async def load_document_unchecked(
    session: AsyncSession, document_id: uuid.UUID
) -> TwEInvoiceDocument:
    stmt = (
        select(TwEInvoiceDocument)
        .where(TwEInvoiceDocument.id == document_id)
        .options(selectinload(TwEInvoiceDocument.lines))
    )
    doc = (await session.execute(stmt)).scalar_one_or_none()
    if doc is None:
        raise NotFoundError("TwEInvoiceDocument", document_id)
    return doc


async def get_document(session: AsyncSession, document_id: uuid.UUID) -> TwEInvoiceDocument:
    require_permission("tw_einvoice.document.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    return await load_document_unchecked(session, document_id)


async def list_documents(session: AsyncSession) -> Sequence[TwEInvoiceDocument]:
    require_permission("tw_einvoice.document.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    stmt = (
        select(TwEInvoiceDocument)
        .options(selectinload(TwEInvoiceDocument.lines))
        .order_by(TwEInvoiceDocument.issued_date.desc(), TwEInvoiceDocument.gui_number)
    )
    return (await session.execute(stmt)).scalars().all()


async def void_document(
    session: AsyncSession, document_id: uuid.UUID, *, reason: str
) -> TwEInvoiceDocument:
    require_permission("tw_einvoice.document.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)

    gw_config = (await session.execute(select(TwEInvoiceGatewayConfig))).scalar_one_or_none()
    if gw_config is None:
        raise DomainValidationError("Missing e-invoice gateway configuration")

    doc = (
        await session.execute(
            select(TwEInvoiceDocument)
            .where(TwEInvoiceDocument.id == document_id)
            .options(selectinload(TwEInvoiceDocument.lines))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if doc is None:
        raise NotFoundError("TwEInvoiceDocument", document_id)
    if doc.status == EInvoiceDocStatus.VOIDED:
        raise ConflictError(f"E-invoice {doc.gui_number} is already voided")

    live_allowance = (
        await session.execute(
            select(TwEInvoiceAllowance.id)
            .where(
                TwEInvoiceAllowance.document_id == doc.id,
                TwEInvoiceAllowance.status != EInvoiceAllowanceStatus.VOIDED,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if live_allowance is not None:
        raise ConflictError(
            f"Cannot void e-invoice {doc.gui_number} while active allowances exist; "
            "void the allowances first"
        )

    voided_now = datetime.now(timezone.utc)  # noqa: UP017
    void_tw_date = max(doc.issued_date, to_taiwan_datetime(voided_now).date())
    doc.status = EInvoiceDocStatus.VOIDED
    doc.void_reason = reason
    doc.voided_at = voided_now
    doc.updated_by = actor.user_id

    xml_payload = build_f0501_xml(doc)
    await _record_xml_transmission(
        session,
        company_id=company_id,
        actor_id=actor.user_id,
        gw_config=gw_config,
        cfg=cfg,
        message_type=EInvoiceXmlMessageType.F0501,
        xml_payload=xml_payload,
        document_id=doc.id,
    )

    await events.publish(
        session,
        TW_EINVOICE_VOIDED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": doc.id,
            "receivables_invoice_id": doc.receivables_invoice_id,
            "gui_number": doc.gui_number,
            "roc_year_month": doc.roc_year_month,
            "void_date": void_tw_date,
        },
    )

    await session.commit()
    return await load_document_unchecked(session, doc.id)


# ---------------------------------------------------------------------------
# Allowances (折讓單) & XML Export
# ---------------------------------------------------------------------------


async def _allocate_allowance_no(session: AsyncSession, company_id: uuid.UUID, roc_ym: str) -> str:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"{company_id}:tw_einvoice_alw:{roc_ym}"},
    )
    prefix = f"ALW-{roc_ym}-"
    max_no = (
        await session.execute(
            select(func.max(TwEInvoiceAllowance.allowance_no)).where(
                TwEInvoiceAllowance.allowance_no.like(f"{prefix}%")
            )
        )
    ).scalar_one()
    next_seq = int(str(max_no).rsplit("-", 1)[-1]) + 1 if max_no else 1
    return f"{prefix}{next_seq:06d}"


def _prepare_allowance_lines(
    *,
    company_id: uuid.UUID,
    doc: TwEInvoiceDocument,
    data: EInvoiceAllowanceCreate,
    vat_rate: Decimal,
) -> tuple[list[TwEInvoiceAllowanceLine], list[int], Decimal, Decimal]:
    line_models: list[TwEInvoiceAllowanceLine] = []
    orig_line_nos: list[int] = []
    alw_sales = _ZERO
    alw_tax = _ZERO
    for idx, ln in enumerate(data.lines, start=1):
        amt_int = round_twd_integer_money(ln.amount)
        if amt_int <= 0:
            raise DomainValidationError("Allowance line amount must round to at least 1 TWD")
        expected_tax = (
            compute_twd_vat_exclusive(amt_int, rate=vat_rate)
            if doc.tax_type == EInvoiceTaxType.TAXABLE
            else _ZERO
        )
        if ln.tax is None:
            ln_tax = expected_tax
        else:
            ln_tax = round_twd_integer_money(ln.tax)
            if doc.tax_type != EInvoiceTaxType.TAXABLE and ln_tax != _ZERO:
                raise DomainValidationError(
                    "Non-taxable e-invoice allowance cannot specify tax > 0"
                )
            if doc.tax_type == EInvoiceTaxType.TAXABLE and abs(ln_tax - expected_tax) > Decimal(
                "1"
            ):
                raise DomainValidationError(
                    f"Allowance line {idx} tax {ln_tax} deviates by > 1 TWD from expected VAT "
                    f"{expected_tax}"
                )
        alw_sales += amt_int
        alw_tax += ln_tax
        orig_line_nos.append(ln.original_line_no if ln.original_line_no is not None else idx)
        line_models.append(
            TwEInvoiceAllowanceLine(
                company_id=company_id,
                line_no=idx,
                description=ln.description,
                qty=ln.qty,
                unit_price=ln.unit_price,
                amount=amt_int,
                tax=ln_tax,
            )
        )
    return line_models, orig_line_nos, alw_sales, alw_tax


async def issue_allowance(
    session: AsyncSession, document_id: uuid.UUID, data: EInvoiceAllowanceCreate
) -> TwEInvoiceAllowance:
    require_permission("tw_einvoice.document.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)

    gw_config = (await session.execute(select(TwEInvoiceGatewayConfig))).scalar_one_or_none()
    if gw_config is None:
        raise DomainValidationError("Missing e-invoice gateway configuration")

    doc = (
        await session.execute(
            select(TwEInvoiceDocument)
            .where(TwEInvoiceDocument.id == document_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if doc is None:
        raise NotFoundError("TwEInvoiceDocument", document_id)
    if doc.status == EInvoiceDocStatus.VOIDED:
        raise ConflictError(f"Cannot issue allowance against voided e-invoice {doc.gui_number}")

    allowance_date = data.allowance_date or taiwan_today()
    if allowance_date < doc.issued_date:
        raise DomainValidationError(
            f"allowance_date {allowance_date} cannot precede e-invoice issued_date "
            f"{doc.issued_date}"
        )

    line_models, orig_line_nos, alw_sales, alw_tax = _prepare_allowance_lines(
        company_id=company_id, doc=doc, data=data, vat_rate=cfg.vat_rate
    )

    existing_totals = (
        await session.execute(
            select(
                func.coalesce(func.sum(TwEInvoiceAllowance.sales_amount), _ZERO),
                func.coalesce(func.sum(TwEInvoiceAllowance.tax_amount), _ZERO),
            ).where(
                TwEInvoiceAllowance.document_id == doc.id,
                TwEInvoiceAllowance.status != EInvoiceAllowanceStatus.VOIDED,
            )
        )
    ).one()
    used_sales, used_tax = existing_totals[0], existing_totals[1]
    if used_sales + alw_sales > doc.sales_amount or used_tax + alw_tax > doc.tax_amount:
        raise ConflictError(
            f"Allowance ({alw_sales} sales + {alw_tax} tax) exceeds remaining balance on "
            f"e-invoice {doc.gui_number}"
        )

    roc_ym = date_to_roc_bimonth(allowance_date)
    allowance_no = await _allocate_allowance_no(session, company_id, roc_ym)
    alw = TwEInvoiceAllowance(
        company_id=company_id,
        document_id=doc.id,
        allowance_no=allowance_no,
        allowance_date=allowance_date,
        roc_year_month=roc_ym,
        allowance_type=data.allowance_type,
        tax_type=doc.tax_type,
        sales_amount=alw_sales,
        tax_amount=alw_tax,
        total_amount=alw_sales + alw_tax,
        status=EInvoiceAllowanceStatus.ISSUED,
        reason=data.reason,
        created_by=actor.user_id,
        updated_by=actor.user_id,
    )
    alw.lines = line_models
    session.add(alw)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("Allowance number conflicted with an existing record") from exc

    xml_payload = build_g0401_xml(doc, alw, original_line_nos=orig_line_nos)
    await _record_xml_transmission(
        session,
        company_id=company_id,
        actor_id=actor.user_id,
        gw_config=gw_config,
        cfg=cfg,
        message_type=EInvoiceXmlMessageType.G0401,
        xml_payload=xml_payload,
        allowance_id=alw.id,
    )

    await events.publish(
        session,
        TW_EINVOICE_ALLOWANCE_ISSUED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": alw.id,
            "document_id": doc.id,
            "original_gui_number": doc.gui_number,
            "allowance_no": alw.allowance_no,
            "roc_year_month": alw.roc_year_month,
            "allowance_date": alw.allowance_date,
            "tax_type": alw.tax_type.value,
            "buyer_tax_id": doc.buyer_tax_id,
            "buyer_name": doc.buyer_name,
            "sales_amount": alw.sales_amount,
            "tax_amount": alw.tax_amount,
            "total_amount": alw.total_amount,
        },
    )

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("Allowance commit conflicted with an existing record") from exc
    return await load_allowance_unchecked(session, alw.id)


async def load_allowance_unchecked(
    session: AsyncSession, allowance_id: uuid.UUID
) -> TwEInvoiceAllowance:
    stmt = (
        select(TwEInvoiceAllowance)
        .where(TwEInvoiceAllowance.id == allowance_id)
        .options(selectinload(TwEInvoiceAllowance.lines))
    )
    alw = (await session.execute(stmt)).scalar_one_or_none()
    if alw is None:
        raise NotFoundError("TwEInvoiceAllowance", allowance_id)
    return alw


async def list_allowances(session: AsyncSession) -> Sequence[TwEInvoiceAllowance]:
    require_permission("tw_einvoice.document.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    stmt = (
        select(TwEInvoiceAllowance)
        .options(selectinload(TwEInvoiceAllowance.lines))
        .order_by(TwEInvoiceAllowance.allowance_date.desc(), TwEInvoiceAllowance.allowance_no)
    )
    return (await session.execute(stmt)).scalars().all()


async def void_allowance(
    session: AsyncSession, allowance_id: uuid.UUID, *, reason: str
) -> TwEInvoiceAllowance:
    require_permission("tw_einvoice.document.manage")
    company_id = require_current_company_id()
    actor = require_current_actor()
    cfg = await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)

    gw_config = (await session.execute(select(TwEInvoiceGatewayConfig))).scalar_one_or_none()
    if gw_config is None:
        raise DomainValidationError("Missing e-invoice gateway configuration")

    alw = (
        await session.execute(
            select(TwEInvoiceAllowance)
            .where(TwEInvoiceAllowance.id == allowance_id)
            .options(selectinload(TwEInvoiceAllowance.lines))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if alw is None:
        raise NotFoundError("TwEInvoiceAllowance", allowance_id)
    if alw.status == EInvoiceAllowanceStatus.VOIDED:
        raise ConflictError(f"Allowance {alw.allowance_no} is already voided")

    doc = await load_document_unchecked(session, alw.document_id)
    voided_now = datetime.now(timezone.utc)  # noqa: UP017
    void_tw_date = max(alw.allowance_date, to_taiwan_datetime(voided_now).date())
    alw.status = EInvoiceAllowanceStatus.VOIDED
    alw.void_reason = reason
    alw.voided_at = voided_now
    alw.updated_by = actor.user_id

    xml_payload = build_g0501_xml(doc, alw)
    await _record_xml_transmission(
        session,
        company_id=company_id,
        actor_id=actor.user_id,
        gw_config=gw_config,
        cfg=cfg,
        message_type=EInvoiceXmlMessageType.G0501,
        xml_payload=xml_payload,
        allowance_id=alw.id,
    )

    await events.publish(
        session,
        TW_EINVOICE_ALLOWANCE_VOIDED_EVENT_TYPE,
        {
            "company_id": company_id,
            "source_id": alw.id,
            "document_id": alw.document_id,
            "allowance_no": alw.allowance_no,
            "roc_year_month": alw.roc_year_month,
            "void_date": void_tw_date,
        },
    )

    await session.commit()
    return await load_allowance_unchecked(session, alw.id)


async def get_document_latest_xml(
    session: AsyncSession, document_id: uuid.UUID
) -> tuple[TwEInvoiceDocument, TwEInvoiceTransmission]:
    require_permission("tw_einvoice.document.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    doc = await load_document_unchecked(session, document_id)
    void_rank = case(
        (TwEInvoiceTransmission.message_type == EInvoiceXmlMessageType.F0501, 1),
        else_=0,
    )
    tx = (
        await session.execute(
            select(TwEInvoiceTransmission)
            .where(TwEInvoiceTransmission.document_id == doc.id)
            .order_by(void_rank.desc(), TwEInvoiceTransmission.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if tx is None:
        raise NotFoundError("TwEInvoiceTransmission", document_id)
    return doc, tx


async def list_document_transmissions(
    session: AsyncSession, document_id: uuid.UUID
) -> Sequence[TwEInvoiceTransmission]:
    require_permission("tw_einvoice.document.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    await load_document_unchecked(session, document_id)
    stmt = (
        select(TwEInvoiceTransmission)
        .where(TwEInvoiceTransmission.document_id == document_id)
        .order_by(TwEInvoiceTransmission.created_at.asc())
    )
    return (await session.execute(stmt)).scalars().all()


async def get_allowance_latest_xml(
    session: AsyncSession, allowance_id: uuid.UUID
) -> tuple[TwEInvoiceAllowance, TwEInvoiceTransmission]:
    require_permission("tw_einvoice.document.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    alw = await load_allowance_unchecked(session, allowance_id)
    void_rank = case(
        (TwEInvoiceTransmission.message_type == EInvoiceXmlMessageType.G0501, 1),
        else_=0,
    )
    tx = (
        await session.execute(
            select(TwEInvoiceTransmission)
            .where(TwEInvoiceTransmission.allowance_id == alw.id)
            .order_by(void_rank.desc(), TwEInvoiceTransmission.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if tx is None:
        raise NotFoundError("TwEInvoiceTransmission", allowance_id)
    return alw, tx


async def list_allowance_transmissions(
    session: AsyncSession, allowance_id: uuid.UUID
) -> Sequence[TwEInvoiceTransmission]:
    require_permission("tw_einvoice.document.read")
    require_current_company_id()
    await resolve_plugin_config_or_raise(session, PLUGIN_NAME, TwEInvoicePluginConfig)
    await load_allowance_unchecked(session, allowance_id)
    stmt = (
        select(TwEInvoiceTransmission)
        .where(TwEInvoiceTransmission.allowance_id == allowance_id)
        .order_by(TwEInvoiceTransmission.created_at.asc())
    )
    return (await session.execute(stmt)).scalars().all()


# ---------------------------------------------------------------------------
# Core Hook Subscriber: Block AR Invoice Void While Live E-Invoice Exists
# ---------------------------------------------------------------------------


async def validate_ar_invoice_void_hook(session: AsyncSession, context: HookContext) -> None:
    """Block `receivables.service.void_invoice` if an unvoided Taiwan GUI document is linked."""
    cfg = get_current_plugin_config(TwEInvoicePluginConfig)
    if not cfg.block_ar_void_when_gui_active or context.invoice_id is None:
        return
    live_doc = (
        await session.execute(
            select(TwEInvoiceDocument.gui_number).where(
                TwEInvoiceDocument.receivables_invoice_id == context.invoice_id,
                TwEInvoiceDocument.status != EInvoiceDocStatus.VOIDED,
            )
        )
    ).scalar_one_or_none()
    if live_doc is not None:
        raise ConflictError(
            f"Cannot void AR invoice {context.invoice_no or context.invoice_id}: "
            f"e-invoice {live_doc} is still active (void the e-invoice first)"
        )
    _ = roc_bimonth_date_range
