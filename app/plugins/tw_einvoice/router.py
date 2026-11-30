"""FastAPI routes for `tw_einvoice` plugin mounted under `/api/v1/tw/einvoice` (ADR-019)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import RequiresPermission
from app.core.db import get_db_session
from app.core.plugin_routing import RequirePluginEnabled
from app.plugins.tw_einvoice import service
from app.plugins.tw_einvoice.schemas import (
    EInvoiceAllowanceCreate,
    EInvoiceAllowanceRead,
    EInvoiceDocumentRead,
    EInvoiceIssueRequest,
    EInvoiceTrackCreate,
    EInvoiceTrackRead,
    EInvoiceTransmissionRead,
    EInvoiceVoidRequest,
    GatewayConfigRead,
    GatewayConfigUpsert,
)

router = APIRouter(
    prefix="/tw/einvoice",
    tags=["tw.einvoice"],
    dependencies=[Depends(RequirePluginEnabled("tw_einvoice"))],
)

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.put(
    "/gateway-config",
    response_model=GatewayConfigRead,
    dependencies=[Depends(RequiresPermission("tw_einvoice.config.manage"))],
)
async def upsert_gateway_config(
    payload: GatewayConfigUpsert, session: DbSession
) -> GatewayConfigRead:
    return await service.upsert_gateway_config(session, payload)


@router.get(
    "/gateway-config",
    response_model=GatewayConfigRead,
    dependencies=[Depends(RequiresPermission("tw_einvoice.config.manage"))],
)
async def get_gateway_config(session: DbSession) -> GatewayConfigRead:
    return await service.get_gateway_config(session)


@router.post(
    "/gateway-config/rotate-secret",
    response_model=GatewayConfigRead,
    dependencies=[Depends(RequiresPermission("tw_einvoice.config.manage"))],
)
async def rotate_gateway_secret(session: DbSession) -> GatewayConfigRead:
    return await service.rotate_gateway_secret(session)


@router.post(
    "/tracks",
    response_model=EInvoiceTrackRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("tw_einvoice.track.manage"))],
)
async def create_track(payload: EInvoiceTrackCreate, session: DbSession) -> EInvoiceTrackRead:
    return await service.create_track(session, payload)


@router.get(
    "/tracks",
    response_model=list[EInvoiceTrackRead],
    dependencies=[Depends(RequiresPermission("tw_einvoice.track.read"))],
)
async def list_tracks(
    session: DbSession,
    roc_year_month: Annotated[str | None, Query()] = None,
) -> list[EInvoiceTrackRead]:
    return await service.list_tracks(session, roc_year_month=roc_year_month)


@router.post(
    "/documents",
    response_model=EInvoiceDocumentRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.manage"))],
)
async def issue_document(payload: EInvoiceIssueRequest, session: DbSession) -> EInvoiceDocumentRead:
    doc = await service.issue_document(session, payload)
    return EInvoiceDocumentRead.model_validate(doc)


@router.get(
    "/documents",
    response_model=list[EInvoiceDocumentRead],
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.read"))],
)
async def list_documents(session: DbSession) -> list[EInvoiceDocumentRead]:
    docs = await service.list_documents(session)
    return [EInvoiceDocumentRead.model_validate(d) for d in docs]


@router.get(
    "/documents/{document_id}",
    response_model=EInvoiceDocumentRead,
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.read"))],
)
async def get_document(document_id: uuid.UUID, session: DbSession) -> EInvoiceDocumentRead:
    doc = await service.get_document(session, document_id)
    return EInvoiceDocumentRead.model_validate(doc)


@router.post(
    "/documents/{document_id}/void",
    response_model=EInvoiceDocumentRead,
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.manage"))],
)
async def void_document(
    document_id: uuid.UUID, payload: EInvoiceVoidRequest, session: DbSession
) -> EInvoiceDocumentRead:
    doc = await service.void_document(session, document_id, reason=payload.reason)
    return EInvoiceDocumentRead.model_validate(doc)


@router.get(
    "/documents/{document_id}/xml",
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.read"))],
)
async def download_document_xml(
    document_id: uuid.UUID,
    session: DbSession,
    download: Annotated[bool, Query()] = False,
) -> Response:
    doc, tx = await service.get_document_latest_xml(session, document_id)
    headers: dict[str, str] = {}
    if download:
        filename = f"{tx.message_type.value}-{doc.gui_number}.xml"
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return Response(content=tx.xml_payload, media_type="application/xml", headers=headers)


@router.get(
    "/documents/{document_id}/transmissions",
    response_model=list[EInvoiceTransmissionRead],
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.read"))],
)
async def list_document_transmissions(
    document_id: uuid.UUID, session: DbSession
) -> list[EInvoiceTransmissionRead]:
    rows = await service.list_document_transmissions(session, document_id)
    return [EInvoiceTransmissionRead.model_validate(r) for r in rows]


@router.post(
    "/documents/{document_id}/allowances",
    response_model=EInvoiceAllowanceRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.manage"))],
)
async def issue_allowance(
    document_id: uuid.UUID, payload: EInvoiceAllowanceCreate, session: DbSession
) -> EInvoiceAllowanceRead:
    alw = await service.issue_allowance(session, document_id, payload)
    return EInvoiceAllowanceRead.model_validate(alw)


@router.get(
    "/allowances",
    response_model=list[EInvoiceAllowanceRead],
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.read"))],
)
async def list_allowances(session: DbSession) -> list[EInvoiceAllowanceRead]:
    rows = await service.list_allowances(session)
    return [EInvoiceAllowanceRead.model_validate(r) for r in rows]


@router.post(
    "/allowances/{allowance_id}/void",
    response_model=EInvoiceAllowanceRead,
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.manage"))],
)
async def void_allowance(
    allowance_id: uuid.UUID, payload: EInvoiceVoidRequest, session: DbSession
) -> EInvoiceAllowanceRead:
    alw = await service.void_allowance(session, allowance_id, reason=payload.reason)
    return EInvoiceAllowanceRead.model_validate(alw)


@router.get(
    "/allowances/{allowance_id}/xml",
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.read"))],
)
async def download_allowance_xml(
    allowance_id: uuid.UUID,
    session: DbSession,
    download: Annotated[bool, Query()] = False,
) -> Response:
    alw, tx = await service.get_allowance_latest_xml(session, allowance_id)
    headers: dict[str, str] = {}
    if download:
        filename = f"{tx.message_type.value}-{alw.allowance_no}.xml"
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return Response(content=tx.xml_payload, media_type="application/xml", headers=headers)


@router.get(
    "/allowances/{allowance_id}/transmissions",
    response_model=list[EInvoiceTransmissionRead],
    dependencies=[Depends(RequiresPermission("tw_einvoice.document.read"))],
)
async def list_allowance_transmissions(
    allowance_id: uuid.UUID, session: DbSession
) -> list[EInvoiceTransmissionRead]:
    rows = await service.list_allowance_transmissions(session, allowance_id)
    return [EInvoiceTransmissionRead.model_validate(r) for r in rows]
