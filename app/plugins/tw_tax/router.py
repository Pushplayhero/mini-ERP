"""FastAPI routes for `tw_tax` mounted under `/api/v1/tw/tax` (ADR-019)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import RequiresPermission
from app.core.db import get_db_session
from app.core.plugin_routing import RequirePluginEnabled
from app.plugins.tw_tax import service
from app.plugins.tw_tax.models import TaxDirection
from app.plugins.tw_tax.schemas import (
    Declaration401Summary,
    DeclarationFinalizeRequest,
    DeclarationRead,
    TaxVoucherCreate,
    TaxVoucherRead,
    TaxVoucherUpdate,
    TaxVoucherVoidRequest,
)

router = APIRouter(
    prefix="/tw/tax",
    tags=["tw.tax"],
    dependencies=[Depends(RequirePluginEnabled("tw_tax"))],
)

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.post(
    "/vouchers",
    response_model=TaxVoucherRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("tw_tax.voucher.manage"))],
)
async def create_voucher(payload: TaxVoucherCreate, session: DbSession) -> TaxVoucherRead:
    voucher = await service.create_manual_voucher(session, payload)
    return TaxVoucherRead.model_validate(voucher)


@router.get(
    "/vouchers",
    response_model=list[TaxVoucherRead],
    dependencies=[Depends(RequiresPermission("tw_tax.voucher.read"))],
)
async def list_vouchers(
    session: DbSession,
    roc_year_month: Annotated[str | None, Query()] = None,
    direction: Annotated[TaxDirection | None, Query()] = None,
) -> list[TaxVoucherRead]:
    rows = await service.list_vouchers(session, roc_year_month=roc_year_month, direction=direction)
    return [TaxVoucherRead.model_validate(r) for r in rows]


@router.patch(
    "/vouchers/{voucher_id}",
    response_model=TaxVoucherRead,
    dependencies=[Depends(RequiresPermission("tw_tax.voucher.manage"))],
)
async def update_voucher(
    voucher_id: uuid.UUID, payload: TaxVoucherUpdate, session: DbSession
) -> TaxVoucherRead:
    voucher = await service.update_voucher(session, voucher_id, payload)
    return TaxVoucherRead.model_validate(voucher)


@router.post(
    "/vouchers/{voucher_id}/void",
    response_model=TaxVoucherRead,
    dependencies=[Depends(RequiresPermission("tw_tax.voucher.manage"))],
)
async def void_voucher(
    voucher_id: uuid.UUID,
    session: DbSession,
    payload: Annotated[TaxVoucherVoidRequest | None, Body()] = None,
) -> TaxVoucherRead:
    voucher = await service.void_manual_voucher(session, voucher_id, payload)
    return TaxVoucherRead.model_validate(voucher)


@router.get(
    "/declarations/{roc_year_month}",
    response_model=Declaration401Summary,
    dependencies=[Depends(RequiresPermission("tw_tax.declaration.read"))],
)
async def preview_declaration_401(
    roc_year_month: str,
    session: DbSession,
    previous_offset_tax: Annotated[str | None, Query()] = None,
) -> Declaration401Summary:
    summary, _ = await service.preview_declaration_401(
        session, roc_year_month, previous_offset_tax=previous_offset_tax
    )
    return summary


@router.post(
    "/declarations/{roc_year_month}/finalize",
    response_model=DeclarationRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("tw_tax.declaration.manage"))],
)
async def finalize_declaration_401(
    roc_year_month: str,
    payload: DeclarationFinalizeRequest,
    session: DbSession,
) -> DeclarationRead:
    decl = await service.finalize_declaration_401(session, roc_year_month, payload)
    return DeclarationRead.model_validate(decl)


@router.get(
    "/declarations/{roc_year_month}/media-txt",
    dependencies=[Depends(RequiresPermission("tw_tax.declaration.read"))],
)
async def export_declaration_media_txt(
    roc_year_month: str,
    session: DbSession,
    previous_offset_tax: Annotated[str | None, Query()] = None,
) -> Response:
    summary, media_txt = await service.preview_declaration_401(
        session, roc_year_month, previous_offset_tax=previous_offset_tax
    )
    filename = f"{summary.seller_tax_id}.{summary.roc_year_month}.txt"
    return Response(
        content=media_txt,
        media_type="text/plain; charset=ascii",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
