"""ledger FastAPI routes — thin, same convention as masterdata.router.

No UPDATE/DELETE endpoints for journal entries or lines exist, and none ever
will (ADR-005 Decision 3: immutability is policy at this layer, physics at
the DB layer via triggers — see the migration). Corrections go through
`POST /journal-entries/{id}/reverse` (ADR-005 R3).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import RequiresPermission
from app.core.db import get_db_session
from app.modules.ledger import revaluation, service
from app.modules.ledger.schemas import (
    AccountingPeriodCreate,
    AccountingPeriodRead,
    FxRevaluationPreviewRead,
    FxRevaluationPreviewRequest,
    FxRevaluationRunCreate,
    FxRevaluationRunRead,
    JournalEntryCreate,
    JournalEntryCreateRequest,
    JournalEntryRead,
    TrialBalanceLine,
)

router = APIRouter(tags=["ledger"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]

# ---------------------------------------------------------------------------
# Accounting periods
# ---------------------------------------------------------------------------


@router.post(
    "/periods",
    response_model=AccountingPeriodRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("ledger.period.create"))],
)
async def create_period(
    payload: AccountingPeriodCreate, session: DbSession
) -> AccountingPeriodRead:
    period = await service.create_period(session, payload)
    return AccountingPeriodRead.model_validate(period)


@router.get(
    "/periods",
    response_model=list[AccountingPeriodRead],
    dependencies=[Depends(RequiresPermission("ledger.period.read"))],
)
async def list_periods(session: DbSession) -> list[AccountingPeriodRead]:
    periods = await service.list_periods(session)
    return [AccountingPeriodRead.model_validate(p) for p in periods]


@router.post(
    "/periods/{period_id}/close",
    response_model=AccountingPeriodRead,
    dependencies=[Depends(RequiresPermission("ledger.period.close"))],
)
async def close_period(period_id: uuid.UUID, session: DbSession) -> AccountingPeriodRead:
    period = await service.close_period(session, period_id)
    return AccountingPeriodRead.model_validate(period)


# ---------------------------------------------------------------------------
# Journal entries
# ---------------------------------------------------------------------------


@router.post(
    "/journal-entries",
    response_model=JournalEntryRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("ledger.journal_entry.create"))],
)
async def create_journal_entry(
    payload: JournalEntryCreateRequest, session: DbSession
) -> JournalEntryRead:
    """Accepts the public (no source fields) request DTO (ADR-008 R11) and

    builds the internal `JournalEntryCreate` with `source_type=None,
    source_id=None` before calling the service — a client can never set
    either via this endpoint.
    """
    data = JournalEntryCreate(
        entry_date=payload.entry_date,
        source_type=None,
        source_id=None,
        lines=payload.lines,
        custom_data=payload.custom_data,
    )
    entry = await service.create_journal_entry(session, data)
    return JournalEntryRead.model_validate(entry)


@router.get(
    "/journal-entries",
    response_model=list[JournalEntryRead],
    dependencies=[Depends(RequiresPermission("ledger.journal_entry.read"))],
)
async def list_journal_entries(session: DbSession) -> list[JournalEntryRead]:
    entries = await service.list_journal_entries(session)
    return [JournalEntryRead.model_validate(e) for e in entries]


@router.get(
    "/journal-entries/{entry_id}",
    response_model=JournalEntryRead,
    dependencies=[Depends(RequiresPermission("ledger.journal_entry.read"))],
)
async def get_journal_entry(entry_id: uuid.UUID, session: DbSession) -> JournalEntryRead:
    entry = await service.get_journal_entry(session, entry_id)
    return JournalEntryRead.model_validate(entry)


@router.post(
    "/journal-entries/{entry_id}/reverse",
    response_model=JournalEntryRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("ledger.journal_entry.reverse"))],
)
async def reverse_journal_entry(entry_id: uuid.UUID, session: DbSession) -> JournalEntryRead:
    reversal = await service.reverse_journal_entry(session, entry_id)
    return JournalEntryRead.model_validate(reversal)


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@router.get(
    "/reports/trial-balance",
    response_model=list[TrialBalanceLine],
    dependencies=[Depends(RequiresPermission("ledger.report.read"))],
)
async def get_trial_balance(
    session: DbSession, period_id: uuid.UUID | None = None
) -> list[TrialBalanceLine]:
    return await service.get_trial_balance(session, period_id=period_id)


# ---------------------------------------------------------------------------
# Period-end FX Revaluation (ADR-021 / Phase 5B)
# ---------------------------------------------------------------------------


@router.post(
    "/fx-revaluations/preview",
    response_model=FxRevaluationPreviewRead,
    dependencies=[Depends(RequiresPermission("ledger.fx_revaluation.read"))],
)
async def preview_fx_revaluation(
    payload: FxRevaluationPreviewRequest, session: DbSession
) -> FxRevaluationPreviewRead:
    return await revaluation.preview_fx_revaluation(
        session,
        period_id=payload.period_id,
        as_of_date=payload.as_of_date,
    )


@router.post(
    "/fx-revaluations",
    response_model=FxRevaluationRunRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequiresPermission("ledger.fx_revaluation.run"))],
)
async def run_fx_revaluation(
    payload: FxRevaluationRunCreate, session: DbSession
) -> FxRevaluationRunRead:
    run = await revaluation.run_fx_revaluation(session, payload)
    return FxRevaluationRunRead.model_validate(run)


@router.get(
    "/fx-revaluations",
    response_model=list[FxRevaluationRunRead],
    dependencies=[Depends(RequiresPermission("ledger.fx_revaluation.read"))],
)
async def list_fx_revaluations(session: DbSession) -> list[FxRevaluationRunRead]:
    runs = await revaluation.list_fx_revaluations(session)
    return [FxRevaluationRunRead.model_validate(r) for r in runs]


@router.get(
    "/fx-revaluations/{run_id}",
    response_model=FxRevaluationRunRead,
    dependencies=[Depends(RequiresPermission("ledger.fx_revaluation.read"))],
)
async def get_fx_revaluation(run_id: uuid.UUID, session: DbSession) -> FxRevaluationRunRead:
    run = await revaluation.get_fx_revaluation(session, run_id)
    return FxRevaluationRunRead.model_validate(run)
