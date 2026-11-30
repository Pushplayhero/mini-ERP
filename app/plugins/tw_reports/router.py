"""FastAPI routes for `tw_reports` mounted under `/api/v1/tw/reports` (ADR-019)."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import RequiresPermission
from app.core.db import get_db_session
from app.core.plugin_routing import RequirePluginEnabled
from app.core.plugins import get_current_plugin_config
from app.plugins.tw_reports import service
from app.plugins.tw_reports.models import TaiwanReportStandard
from app.plugins.tw_reports.schemas import (
    BalanceSheetReport,
    GeneralLedgerReport,
    IncomeStatementReport,
    ReportMappingBulkUpsert,
    ReportMappingRead,
    TwReportsPluginConfig,
)
from app.plugins.tw_reports.taxonomy import (
    build_balance_sheet_csv,
    build_general_ledger_csv,
    build_income_statement_csv,
)

router = APIRouter(
    prefix="/tw/reports",
    tags=["tw.reports"],
    dependencies=[Depends(RequirePluginEnabled("tw_reports"))],
)

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.get(
    "/mappings",
    response_model=list[ReportMappingRead],
    dependencies=[Depends(RequiresPermission("tw_reports.report.read"))],
)
async def list_mappings(
    session: DbSession,
    standard: Annotated[TaiwanReportStandard | None, Query()] = None,
) -> list[ReportMappingRead]:
    rows = await service.list_mappings(session, standard=standard)
    return [ReportMappingRead.model_validate(r) for r in rows]


@router.put(
    "/mappings",
    response_model=list[ReportMappingRead],
    dependencies=[Depends(RequiresPermission("tw_reports.mapping.manage"))],
)
async def upsert_mappings(
    payload: ReportMappingBulkUpsert,
    session: DbSession,
) -> list[ReportMappingRead]:
    rows = await service.upsert_mappings(session, payload)
    return [ReportMappingRead.model_validate(r) for r in rows]


@router.get(
    "/balance-sheet",
    response_model=None,
    dependencies=[Depends(RequiresPermission("tw_reports.report.read"))],
)
async def get_balance_sheet(
    session: DbSession,
    as_of_date: Annotated[date, Query()],
    standard: Annotated[TaiwanReportStandard | None, Query()] = None,
    output_format: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
) -> BalanceSheetReport | Response:
    report = await service.get_balance_sheet(session, as_of_date=as_of_date, standard=standard)
    if output_format == "csv":
        filename = f"balance_sheet_{report.standard.value.lower()}_{as_of_date.isoformat()}.csv"
        return Response(
            content=build_balance_sheet_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    return report


@router.get(
    "/income-statement",
    response_model=None,
    dependencies=[Depends(RequiresPermission("tw_reports.report.read"))],
)
async def get_income_statement(
    session: DbSession,
    start_date: Annotated[date, Query()],
    end_date: Annotated[date, Query()],
    standard: Annotated[TaiwanReportStandard | None, Query()] = None,
    output_format: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
) -> IncomeStatementReport | Response:
    report = await service.get_income_statement(
        session, start_date=start_date, end_date=end_date, standard=standard
    )
    if output_format == "csv":
        filename = (
            f"income_statement_{report.standard.value.lower()}_"
            f"{start_date.isoformat()}_{end_date.isoformat()}.csv"
        )
        return Response(
            content=build_income_statement_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    return report


@router.get(
    "/general-ledger",
    response_model=None,
    dependencies=[Depends(RequiresPermission("tw_reports.report.read"))],
)
async def get_general_ledger(
    session: DbSession,
    start_date: Annotated[date, Query()],
    end_date: Annotated[date, Query()],
    account_code: Annotated[str | None, Query()] = None,
    output_format: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
) -> GeneralLedgerReport | Response:
    report = await service.get_general_ledger(
        session, start_date=start_date, end_date=end_date, account_code=account_code
    )
    if output_format == "csv":
        cfg = get_current_plugin_config(TwReportsPluginConfig)
        filename = f"general_ledger_{start_date.isoformat()}_{end_date.isoformat()}.csv"
        return Response(
            content=build_general_ledger_csv(report, roc_format=cfg.roc_year_format),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    return report
