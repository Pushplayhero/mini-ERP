"""Read-only query, export, and SHA-256 verification service for `platform.audit` (ADR-020)."""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, desc, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import require_permission
from app.core.exceptions import DomainValidationError, NotFoundError
from app.core.tenancy import require_current_company_id
from app.platform.audit.models import AuditLog
from app.platform.audit.redaction import compute_audit_record_hash, format_occurred_at
from app.platform.audit.schemas import (
    AuditIntegrityReport,
    AuditLogListResponse,
    AuditLogRead,
)

DEFAULT_AUDIT_EXPORT_MAX_ROWS = 10_000
MAX_AUDIT_LIST_OFFSET = 1_000_000
_STRICT_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$", re.ASCII)
_DANGEROUS_UNQUOTED_PREFIXES = ("=", "+", "-", "@", "|", ";")
_CONTROL_OR_BREAK_CHARS = ("\t", "\r", "\n", "\v", "\f", "\x85", "\u2028", "\u2029")

_CSV_FIELDNAMES: tuple[str, ...] = (
    "id",
    "company_id",
    "occurred_at",
    "actor_id",
    "actor_is_system",
    "session_id",
    "ip_address",
    "user_agent",
    "request_id",
    "source",
    "action",
    "entity_type",
    "entity_id",
    "before_state",
    "after_state",
    "record_hash",
    "hash_verified",
)


def _is_ignorable_edge_char(ch: str) -> bool:
    return ch.isspace() or unicodedata.category(ch) in {"Cf", "Cc", "Zs", "Zl", "Zp"}


def _strip_edge_ignorables(text: str, *, include_quotes: bool = False) -> str:
    start = 0
    end = len(text)
    while start < end and (
        _is_ignorable_edge_char(text[start]) or (include_quotes and text[start] in ('"', "'"))
    ):
        start += 1
    while end > start and _is_ignorable_edge_char(text[end - 1]):
        end -= 1
    return text[start:end]


def neutralize_csv_cell(value: Any) -> str:
    """Apply OWASP CSV formula injection defense while keeping signed decimals intact."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    if (
        text[0] in ("|", ";")
        or unicodedata.category(text[0]) in {"Cf", "Cc"}
        or any(ch in text for ch in _CONTROL_OR_BREAK_CHARS)
    ):
        return f"'{text}"

    stripped = _strip_edge_ignorables(text)
    if not stripped or (text == stripped and _STRICT_NUMERIC_RE.fullmatch(stripped)):
        return text

    unquoted = _strip_edge_ignorables(stripped, include_quotes=True)
    if stripped.startswith(_DANGEROUS_UNQUOTED_PREFIXES) or unquoted.startswith(
        _DANGEROUS_UNQUOTED_PREFIXES
    ):
        return f"'{text}"
    return text


def verify_row_hash(row: AuditLog) -> bool:
    """Recompute canonical SHA-256 digest and compare against stored `record_hash`."""
    expected = compute_audit_record_hash(
        log_id=row.id,
        company_id=row.company_id,
        occurred_at=row.occurred_at,
        actor_id=row.actor_id,
        actor_is_system=row.actor_is_system,
        session_id=row.session_id,
        ip_address=row.ip_address,
        user_agent=row.user_agent,
        request_id=row.request_id,
        source=row.source,
        action=row.action,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        before_state=row.before_state,
        after_state=row.after_state,
    )
    return expected == row.record_hash


def _to_read_dto(row: AuditLog) -> AuditLogRead:
    return AuditLogRead(
        id=row.id,
        company_id=row.company_id,
        occurred_at=row.occurred_at,
        actor_id=row.actor_id,
        actor_is_system=row.actor_is_system,
        session_id=row.session_id,
        ip_address=row.ip_address,
        user_agent=row.user_agent,
        request_id=row.request_id,
        source=row.source,
        action=row.action,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        before_state=row.before_state,
        after_state=row.after_state,
        record_hash=row.record_hash,
        hash_verified=verify_row_hash(row),
    )


def _normalize_utc_filter(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _apply_filters(
    stmt: Select[Any],
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor_id: uuid.UUID | None = None,
    action: str | None = None,
    source: str | None = None,
    request_id: str | None = None,
    occurred_from: datetime | None = None,
    occurred_to: datetime | None = None,
) -> Select[Any]:
    norm_from = _normalize_utc_filter(occurred_from)
    norm_to = _normalize_utc_filter(occurred_to)
    if norm_from is not None and norm_to is not None and norm_from > norm_to:
        raise DomainValidationError("occurred_from must be <= occurred_to.")

    if entity_type is not None:
        cleaned = entity_type.strip()
        if cleaned:
            stmt = stmt.where(AuditLog.entity_type == cleaned)
    if entity_id is not None:
        cleaned = entity_id.strip()
        if cleaned:
            stmt = stmt.where(AuditLog.entity_id == cleaned)
    if actor_id is not None:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    if action is not None:
        cleaned = action.strip()
        if cleaned:
            stmt = stmt.where(AuditLog.action == cleaned)
    if source is not None:
        cleaned = source.strip()
        if cleaned:
            stmt = stmt.where(AuditLog.source == cleaned)
    if request_id is not None:
        cleaned = request_id.strip()
        if cleaned:
            stmt = stmt.where(AuditLog.request_id == cleaned)
    if norm_from is not None:
        stmt = stmt.where(AuditLog.occurred_at >= norm_from)
    if norm_to is not None:
        stmt = stmt.where(AuditLog.occurred_at <= norm_to)
    return stmt


async def list_audit_logs(
    session: AsyncSession,
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor_id: uuid.UUID | None = None,
    action: str | None = None,
    source: str | None = None,
    request_id: str | None = None,
    occurred_from: datetime | None = None,
    occurred_to: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> AuditLogListResponse:
    """List tenant-scoped audit trail entries ordered newest-first."""
    require_permission("platform.audit.read")
    require_current_company_id()

    if limit < 1 or limit > 200:
        raise DomainValidationError("limit must be between 1 and 200.")
    if offset < 0 or offset > MAX_AUDIT_LIST_OFFSET:
        raise DomainValidationError(f"offset must be between 0 and {MAX_AUDIT_LIST_OFFSET}.")

    base_stmt = _apply_filters(
        select(AuditLog),
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        action=action,
        source=source,
        request_id=request_id,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
    count_stmt = select(func.count()).select_from(base_stmt.subquery())
    total = int((await session.execute(count_stmt)).scalar_one())

    rows_stmt = (
        base_stmt.order_by(desc(AuditLog.occurred_at), desc(AuditLog.id))
        .limit(limit)
        .offset(offset)
    )
    rows: Sequence[AuditLog] = (await session.scalars(rows_stmt)).all()
    return AuditLogListResponse(
        items=[_to_read_dto(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_audit_log(session: AsyncSession, log_id: uuid.UUID) -> AuditLogRead:
    """Retrieve a single tenant-scoped audit entry by ID (404 if missing or foreign tenant)."""
    require_permission("platform.audit.read")
    require_current_company_id()

    row = (await session.scalars(select(AuditLog).where(AuditLog.id == log_id))).first()
    if row is None:
        raise NotFoundError("AuditLog", log_id)
    return _to_read_dto(row)


def _format_audit_row_for_dict(dto: AuditLogRead) -> dict[str, Any]:
    return {
        "id": str(dto.id),
        "company_id": str(dto.company_id),
        "occurred_at": format_occurred_at(dto.occurred_at),
        "actor_id": str(dto.actor_id) if dto.actor_id is not None else None,
        "actor_is_system": dto.actor_is_system,
        "session_id": str(dto.session_id) if dto.session_id is not None else None,
        "ip_address": dto.ip_address,
        "user_agent": dto.user_agent,
        "request_id": dto.request_id,
        "source": dto.source,
        "action": dto.action,
        "entity_type": dto.entity_type,
        "entity_id": dto.entity_id,
        "before_state": dto.before_state,
        "after_state": dto.after_state,
        "record_hash": dto.record_hash,
        "hash_verified": dto.hash_verified,
    }


def _render_audit_csv(rows: Sequence[AuditLogRead], *, include_bom: bool) -> str:
    buf = io.StringIO()
    if include_bom:
        buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=_CSV_FIELDNAMES, lineterminator="\n")
    writer.writeheader()
    for dto in rows:
        raw = _format_audit_row_for_dict(dto)
        csv_row: dict[str, str] = {}
        for field in _CSV_FIELDNAMES:
            val = raw[field]
            if isinstance(val, dict):
                encoded = json.dumps(val, sort_keys=True, ensure_ascii=False)
                csv_row[field] = neutralize_csv_cell(encoded)
            elif val is None:
                csv_row[field] = ""
            else:
                csv_row[field] = neutralize_csv_cell(val)
        writer.writerow(csv_row)
    return buf.getvalue()


def _encode_jsonl_line(record: dict[str, Any]) -> str:
    encoded = json.dumps(record, sort_keys=True, ensure_ascii=False)
    return encoded.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029") + "\n"


async def export_audit_logs_with_count(
    session: AsyncSession,
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor_id: uuid.UUID | None = None,
    action: str | None = None,
    source: str | None = None,
    request_id: str | None = None,
    occurred_from: datetime | None = None,
    occurred_to: datetime | None = None,
    fmt: str = "csv",
    include_bom: bool = False,
    max_rows: int = DEFAULT_AUDIT_EXPORT_MAX_ROWS,
) -> tuple[str, int]:
    """Export filtered audit logs and return `(payload, exact_row_count)`."""
    require_permission("platform.audit.read")
    require_current_company_id()

    if max_rows < 1:
        raise DomainValidationError("max_rows must be >= 1.")
    norm_fmt = fmt.strip().lower()
    if norm_fmt not in {"csv", "json", "jsonl"}:
        raise DomainValidationError("format must be one of 'csv', 'json', or 'jsonl'.")

    base_stmt = _apply_filters(
        select(AuditLog),
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        action=action,
        source=source,
        request_id=request_id,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
    rows = list(
        (
            await session.scalars(
                base_stmt.order_by(desc(AuditLog.occurred_at), desc(AuditLog.id)).limit(
                    max_rows + 1
                )
            )
        ).all()
    )
    if len(rows) > max_rows:
        raise DomainValidationError(
            f"Audit export exceeds safety bound of {max_rows} rows; "
            "narrow your date or entity filters."
        )

    dtos = [_to_read_dto(r) for r in rows]
    row_count = len(dtos)
    if norm_fmt == "csv":
        return _render_audit_csv(dtos, include_bom=include_bom), row_count
    if norm_fmt == "jsonl":
        return (
            "".join(_encode_jsonl_line(_format_audit_row_for_dict(dto)) for dto in dtos),
            row_count,
        )
    return (
        json.dumps(
            [_format_audit_row_for_dict(dto) for dto in dtos],
            indent=2,
            ensure_ascii=False,
        ),
        row_count,
    )


async def export_audit_logs(
    session: AsyncSession,
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor_id: uuid.UUID | None = None,
    action: str | None = None,
    source: str | None = None,
    request_id: str | None = None,
    occurred_from: datetime | None = None,
    occurred_to: datetime | None = None,
    fmt: str = "csv",
    include_bom: bool = False,
    max_rows: int = DEFAULT_AUDIT_EXPORT_MAX_ROWS,
) -> str:
    """Export filtered audit logs as bounded CSV or JSON (fails closed over `max_rows`)."""
    payload, _ = await export_audit_logs_with_count(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        action=action,
        source=source,
        request_id=request_id,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        fmt=fmt,
        include_bom=include_bom,
        max_rows=max_rows,
    )
    return payload


async def export_audit_logs_for_batch(
    session: AsyncSession,
    company_id: uuid.UUID,
    *,
    max_rows: int = DEFAULT_AUDIT_EXPORT_MAX_ROWS,
) -> list[dict[str, Any]]:
    """Batch export provider registered at composition root for `BatchEntityType.AUDIT_LOG`."""
    require_permission("platform.audit.read")
    active_company_id = require_current_company_id()
    if active_company_id != company_id:
        raise DomainValidationError("Batch export company_id must match active company context.")
    if max_rows < 1:
        raise DomainValidationError("max_rows must be >= 1.")

    stmt = (
        select(AuditLog)
        .where(AuditLog.company_id == company_id)
        .order_by(AuditLog.occurred_at.asc(), AuditLog.id.asc())
        .limit(max_rows + 1)
    )
    rows = list((await session.scalars(stmt)).all())
    if len(rows) > max_rows:
        raise DomainValidationError(
            f"Audit batch export exceeds safety bound of {max_rows} rows; "
            "use /api/v1/audit/logs/export with filters or manage_audit export-archive."
        )

    out: list[dict[str, Any]] = []
    for r in rows:
        dto = _to_read_dto(r)
        raw = _format_audit_row_for_dict(dto)
        raw["before_state"] = (
            json.dumps(dto.before_state, sort_keys=True, ensure_ascii=False)
            if dto.before_state is not None
            else ""
        )
        raw["after_state"] = (
            json.dumps(dto.after_state, sort_keys=True, ensure_ascii=False)
            if dto.after_state is not None
            else ""
        )
        out.append(raw)
    return out


async def verify_company_audit_integrity(
    session: AsyncSession,
    *,
    batch_size: int = 500,
) -> AuditIntegrityReport:
    """Verify SHA-256 `record_hash` across every audit log row for the active tenant."""
    require_permission("platform.audit.read")
    company_id = require_current_company_id()
    if batch_size < 1:
        raise DomainValidationError("batch_size must be >= 1.")

    total_checked = 0
    valid_count = 0
    corrupted_ids: list[uuid.UUID] = []

    last_cursor: tuple[datetime, uuid.UUID] | None = None
    while True:
        stmt = (
            select(AuditLog)
            .where(AuditLog.company_id == company_id)
            .order_by(AuditLog.occurred_at.asc(), AuditLog.id.asc())
            .limit(batch_size)
        )
        if last_cursor is not None:
            stmt = stmt.where(tuple_(AuditLog.occurred_at, AuditLog.id) > last_cursor)
        chunk = list((await session.scalars(stmt)).all())
        if not chunk:
            break
        for row in chunk:
            total_checked += 1
            if verify_row_hash(row):
                valid_count += 1
            else:
                corrupted_ids.append(row.id)
        last_cursor = (chunk[-1].occurred_at, chunk[-1].id)
        for row in chunk:
            session.expunge(row)
        if len(chunk) < batch_size:
            break

    return AuditIntegrityReport(
        company_id=company_id,
        total_checked=total_checked,
        valid_count=valid_count,
        corrupted_ids=corrupted_ids,
    )
