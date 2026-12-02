"""platform.audit read-only FastAPI routes (ADR-020 / Phase 5A).

Endpoints mounted under `/api/v1/audit`:
- `GET /api/v1/audit/logs`: Filterable, paginated query of tenant audit records.
- `GET /api/v1/audit/logs/export`: Bounded CSV or JSON audit export.
- `GET /api/v1/audit/logs/{log_id}`: Single audit record retrieval (404 cross-tenant).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import RequiresPermission
from app.core.db import get_db_session
from app.platform.audit import service
from app.platform.audit.schemas import AuditLogListResponse, AuditLogRead

router = APIRouter(prefix="/audit", tags=["audit"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.get(
    "/logs",
    response_model=AuditLogListResponse,
    dependencies=[Depends(RequiresPermission("platform.audit.read"))],
)
async def list_audit_logs_endpoint(
    session: DbSession,
    entity_type: Annotated[str | None, Query(max_length=128)] = None,
    entity_id: Annotated[str | None, Query(max_length=128)] = None,
    actor_id: Annotated[uuid.UUID | None, Query()] = None,
    action: Annotated[str | None, Query(max_length=128)] = None,
    source: Annotated[str | None, Query(max_length=64)] = None,
    request_id: Annotated[str | None, Query(max_length=128)] = None,
    occurred_from: Annotated[datetime | None, Query()] = None,
    occurred_to: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=service.MAX_AUDIT_LIST_OFFSET)] = 0,
) -> AuditLogListResponse:
    """List immutable audit trail records for the active tenant."""
    return await service.list_audit_logs(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        action=action,
        source=source,
        request_id=request_id,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/logs/export",
    dependencies=[Depends(RequiresPermission("platform.audit.read"))],
)
async def export_audit_logs_endpoint(
    session: DbSession,
    entity_type: Annotated[str | None, Query(max_length=128)] = None,
    entity_id: Annotated[str | None, Query(max_length=128)] = None,
    actor_id: Annotated[uuid.UUID | None, Query()] = None,
    action: Annotated[str | None, Query(max_length=128)] = None,
    source: Annotated[str | None, Query(max_length=64)] = None,
    request_id: Annotated[str | None, Query(max_length=128)] = None,
    occurred_from: Annotated[datetime | None, Query()] = None,
    occurred_to: Annotated[datetime | None, Query()] = None,
    format: Annotated[str, Query(pattern="^(csv|json)$")] = "csv",
    include_bom: Annotated[bool, Query()] = False,
) -> Response:
    """Export filtered tenant audit logs as OWASP-sanitized CSV or structured JSON."""
    payload = await service.export_audit_logs(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        action=action,
        source=source,
        request_id=request_id,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        fmt=format,
        include_bom=include_bom,
    )
    media_type = "text/csv; charset=utf-8" if format == "csv" else "application/json; charset=utf-8"
    filename = "audit_logs.csv" if format == "csv" else "audit_logs.json"
    return Response(
        content=payload,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/logs/{log_id}",
    response_model=AuditLogRead,
    dependencies=[Depends(RequiresPermission("platform.audit.read"))],
)
async def get_audit_log_endpoint(
    log_id: uuid.UUID,
    session: DbSession,
) -> AuditLogRead:
    """Retrieve a single audit log entry by ID."""
    return await service.get_audit_log(session, log_id)
