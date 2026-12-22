"""Hybrid non-bypassable audit capture: ORM `before_flush` hook + explicit sink (ADR-020)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.audit import (
    AuditAction,
    AuditEventSpec,
    AuditSource,
    current_audit_request_metadata_or_none,
    is_orm_audit_suppressed,
    sanitize_metadata_text,
)
from app.core.authorization import current_actor_or_none
from app.core.tenancy import current_company_id_or_none, require_current_company_id
from app.platform.audit.models import AuditLog
from app.platform.audit.redaction import compute_audit_record_hash, redact_state

# Explicit total partition of all mapped `TenantScopedMixin` tables:
# verified by static completeness test in `tests/platform/test_audit_service.py`.
AUDITED_ORM_TABLES: dict[str, str] = {
    "accounting_periods": "accounting_period",
    "accounts": "account",
    "bom_lines": "bom_line",
    "boms": "bom",
    "company_plugins": "company_plugin",
    "cost_adjustments": "cost_adjustment",
    "cost_moves": "cost_move",
    "custom_field_definitions": "custom_field_definition",
    "customers": "customer",
    "entity_translations": "entity_translation",
    "fx_revaluation_lines": "fx_revaluation_line",
    "fx_revaluation_runs": "fx_revaluation_run",
    "integration_batch_jobs": "integration_batch_job",
    "invoices": "invoice",
    "journal_entries": "journal_entry",
    "journal_lines": "journal_line",
    "payment_allocations": "payment_allocation",
    "payments": "payment",
    "products": "product",
    "purchase_order_lines": "purchase_order_line",
    "purchase_orders": "purchase_order",
    "sales_order_lines": "sales_order_line",
    "sales_orders": "sales_order",
    "stock_moves": "stock_move",
    "suppliers": "supplier",
    "tw_einvoice_allowance_lines": "tw_einvoice_allowance_line",
    "tw_einvoice_allowances": "tw_einvoice_allowance",
    "tw_einvoice_documents": "tw_einvoice_document",
    "tw_einvoice_gateway_configs": "tw_einvoice_gateway_config",
    "tw_einvoice_lines": "tw_einvoice_line",
    "tw_einvoice_tracks": "tw_einvoice_track",
    "tw_report_account_mappings": "tw_report_account_mapping",
    "tw_tax_declarations": "tw_tax_declaration",
    "tw_tax_vouchers": "tw_tax_voucher",
    "vendor_bills": "vendor_bill",
    "vendor_payment_allocations": "vendor_payment_allocation",
    "vendor_payments": "vendor_payment",
    "webhook_endpoints": "webhook_endpoint",
    "work_order_lines": "work_order_line",
    "work_order_transactions": "work_order_transaction",
    "work_orders": "work_order",
    "workflow_approval_logs": "workflow_approval_log",
    "workflow_definitions": "workflow_definition",
    "workflow_instances": "workflow_instance",
    "workflow_steps": "workflow_step",
}

EXCLUDED_ORM_AUDIT_TABLES: frozenset[str] = frozenset(
    {
        "audit_logs",
        "payment_allocation_commands",
        "vendor_payment_allocation_commands",
        "tw_einvoice_transmissions",
    }
)

_NOISE_UPDATE_COLUMNS: frozenset[str] = frozenset({"updated_at", "updated_by"})
_SKIP_CREATE_DEFAULT_COLUMNS: frozenset[str] = frozenset({"id", "created_at", "updated_at"})
_LISTENER_INSTALLED = False


def _build_audit_row(
    *,
    company_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_is_system: bool,
    session_id: uuid.UUID | None,
    ip_address: str | None,
    user_agent: str | None,
    request_id: str | None,
    source: str,
    action: str,
    entity_type: str,
    entity_id: str,
    before_state: dict[str, Any] | None,
    after_state: dict[str, Any] | None,
) -> AuditLog:
    log_id = uuid.uuid4()
    occurred_at = datetime.now(UTC)
    redacted_before = redact_state(before_state)
    redacted_after = redact_state(after_state)
    norm_ip = sanitize_metadata_text(ip_address, 64)
    norm_ua = sanitize_metadata_text(user_agent, 512)
    norm_req = sanitize_metadata_text(request_id, 128)
    record_hash = compute_audit_record_hash(
        log_id=log_id,
        company_id=company_id,
        occurred_at=occurred_at,
        actor_id=actor_id,
        actor_is_system=actor_is_system,
        session_id=session_id,
        ip_address=norm_ip,
        user_agent=norm_ua,
        request_id=norm_req,
        source=source,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_state=redacted_before,
        after_state=redacted_after,
    )
    return AuditLog(
        id=log_id,
        company_id=company_id,
        occurred_at=occurred_at,
        actor_id=actor_id,
        actor_is_system=actor_is_system,
        session_id=session_id,
        ip_address=norm_ip,
        user_agent=norm_ua,
        request_id=norm_req,
        source=source,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_state=redacted_before,
        after_state=redacted_after,
        record_hash=record_hash,
    )


def _get_loaded_attr(obj: object, attr_name: str) -> Any:
    """Read an attribute without triggering synchronous lazy-loading in AsyncSession."""
    state = sa_inspect(obj)
    assert state is not None
    if attr_name in state.dict:
        return state.dict[attr_name]
    if state.identity is not None:
        for idx, pk_col in enumerate(state.mapper.primary_key):
            if pk_col.key == attr_name and idx < len(state.identity):
                return state.identity[idx]
    return None


def _extract_loaded_column_dict(obj: object) -> dict[str, Any]:
    state = sa_inspect(obj)
    assert state is not None
    payload: dict[str, Any] = {}
    for attr in state.mapper.column_attrs:
        key = attr.key
        if key in state.unloaded:
            continue
        payload[key] = state.dict.get(key)
    return payload


def _extract_create_column_dict(
    obj: object,
    inferred_fks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract CREATE snapshot including relationship-bound parent FKs and column defaults."""
    state = sa_inspect(obj)
    assert state is not None
    payload = _extract_loaded_column_dict(obj)

    # 1. Propagate parent FKs from loaded MANYTOONE relationships on the child itself.
    child_table = state.mapper.local_table
    for rel in state.mapper.relationships:
        if rel.uselist or rel.key not in state.dict:
            continue
        parent_obj = state.dict[rel.key]
        if parent_obj is None:
            continue
        for local_col, remote_col in rel.local_remote_pairs or ():
            if local_col.table == child_table and payload.get(local_col.key) is None:
                parent_val = _get_loaded_attr(parent_obj, remote_col.key)
                if parent_val is not None:
                    payload[local_col.key] = parent_val

    # 2. Apply any parent FKs inferred from parent ONETOMANY collections.
    if inferred_fks:
        for fk_col, fk_val in inferred_fks.items():
            if payload.get(fk_col) is None and fk_val is not None:
                payload[fk_col] = fk_val

    # 3. Fill deterministic Python column defaults for omitted attributes on INSERT.
    for attr in state.mapper.column_attrs:
        key = attr.key
        if key in payload or key in _SKIP_CREATE_DEFAULT_COLUMNS:
            continue
        col = attr.columns[0]
        col_default = col.default
        if col_default is None:
            continue
        if col_default.is_scalar:
            payload[key] = col_default.arg
        elif col_default.is_callable and callable(col_default.arg):
            try:
                candidate = col_default.arg(None)
            except (TypeError, AttributeError):
                continue
            if isinstance(candidate, dict | list):
                payload[key] = candidate

    return payload


def _extract_dirty_diff(obj: object) -> tuple[dict[str, Any], dict[str, Any]] | None:
    state = sa_inspect(obj)
    assert state is not None
    before_raw: dict[str, Any] = {}
    after_raw: dict[str, Any] = {}
    substantive_keys: list[str] = []

    for attr in state.mapper.column_attrs:
        key = attr.key
        if key in state.unloaded:
            continue
        hist = state.attrs[key].history
        if not hist.has_changes():
            continue
        col = attr.columns[0]
        new_val = hist.added[0] if hist.added else state.dict.get(key)
        if hist.deleted:
            old_val = hist.deleted[0]
            if old_val == new_val:
                continue
            before_raw[key] = old_val
        elif col.nullable and col.server_default is None:
            if new_val is None:
                continue
            before_raw[key] = None
        after_raw[key] = new_val
        if key not in _NOISE_UPDATE_COLUMNS:
            substantive_keys.append(key)

    if not substantive_keys:
        return None
    before_raw.pop("updated_at", None)
    after_raw.pop("updated_at", None)
    return before_raw, after_raw


def _resolve_context_attribution(
    *,
    explicit_company_id: uuid.UUID | None = None,
    explicit_actor_id: uuid.UUID | None = None,
    explicit_actor_is_system: bool | None = None,
    explicit_session_id: uuid.UUID | None = None,
    explicit_ip_address: str | None = None,
    explicit_user_agent: str | None = None,
) -> tuple[
    uuid.UUID | None,
    uuid.UUID | None,
    bool,
    uuid.UUID | None,
    str | None,
    str | None,
    str | None,
]:
    actor = current_actor_or_none()
    meta = current_audit_request_metadata_or_none()

    company_id = explicit_company_id or current_company_id_or_none()
    actor_id = (
        explicit_actor_id
        if explicit_actor_id is not None
        else (actor.user_id if actor is not None else None)
    )
    actor_is_system = (
        explicit_actor_is_system
        if explicit_actor_is_system is not None
        else (actor.is_system_actor if actor is not None else False)
    )
    session_id = (
        explicit_session_id
        if explicit_session_id is not None
        else (meta.session_id if meta is not None else None)
    )
    ip_address = (
        explicit_ip_address
        if explicit_ip_address is not None
        else (meta.ip_address if meta is not None else None)
    )
    user_agent = (
        explicit_user_agent
        if explicit_user_agent is not None
        else (meta.user_agent if meta is not None else None)
    )
    request_id = meta.request_id if meta is not None else None
    return (
        company_id,
        actor_id,
        actor_is_system,
        session_id,
        ip_address,
        user_agent,
        request_id,
    )


def _collect_inferred_child_fks(
    session: Session, new_set: set[object]
) -> dict[int, dict[str, Any]]:
    inferred_child_fks: dict[int, dict[str, Any]] = {}
    for parent_obj in list(session.new) + list(session.dirty):
        parent_state = sa_inspect(parent_obj)
        assert parent_state is not None
        parent_table = parent_state.mapper.local_table
        for rel in parent_state.mapper.relationships:
            if not rel.uselist or rel.key not in parent_state.dict:
                continue
            children = parent_state.dict[rel.key]
            if not children:
                continue
            for child_obj in children:
                if child_obj not in new_set:
                    continue
                for local_col, remote_col in rel.local_remote_pairs or ():
                    if local_col.table == parent_table:
                        parent_val = _get_loaded_attr(parent_obj, local_col.key)
                        if parent_val is not None:
                            inferred_child_fks.setdefault(id(child_obj), {})[remote_col.key] = (
                                parent_val
                            )
    return inferred_child_fks


def _capture_orm_before_flush(
    session: Session,
    _flush_context: Any,
    _instances: Any,
) -> None:
    if is_orm_audit_suppressed():
        return

    (
        ctx_company_id,
        actor_id,
        actor_is_system,
        session_id,
        ip_address,
        user_agent,
        request_id,
    ) = _resolve_context_attribution()

    pending_audit_rows: list[AuditLog] = []

    # Assign missing UUID PKs first so CREATE snapshots always record canonical entity_id
    # and child line rows can resolve parent FKs prior to UOW synchronization.
    new_set = set(session.new)
    new_audited: list[tuple[object, str]] = []
    for obj in list(session.new):
        state = sa_inspect(obj)
        assert state is not None
        entity_type = AUDITED_ORM_TABLES.get(state.mapper.local_table.name)
        if entity_type is None:
            continue
        if "id" in state.mapper.column_attrs and _get_loaded_attr(obj, "id") is None:
            obj.id = uuid.uuid4()
        new_audited.append((obj, entity_type))

    inferred_child_fks = _collect_inferred_child_fks(session, new_set)

    for obj, entity_type in new_audited:
        company_id = _get_loaded_attr(obj, "company_id") or ctx_company_id
        if company_id is None:
            continue
        entity_id = _get_loaded_attr(obj, "id")
        if entity_id is None:
            continue
        pending_audit_rows.append(
            _build_audit_row(
                company_id=company_id,
                actor_id=actor_id,
                actor_is_system=actor_is_system,
                session_id=session_id,
                ip_address=ip_address,
                user_agent=user_agent,
                request_id=request_id,
                source=AuditSource.ORM.value,
                action=AuditAction.CREATE.value,
                entity_type=entity_type,
                entity_id=str(entity_id),
                before_state=None,
                after_state=_extract_create_column_dict(obj, inferred_child_fks.get(id(obj))),
            )
        )

    for obj in list(session.dirty):
        if obj in session.deleted:
            continue
        if not session.is_modified(obj, include_collections=False):
            continue
        table_name = sa_inspect(obj).mapper.local_table.name
        entity_type = AUDITED_ORM_TABLES.get(table_name)
        if entity_type is None:
            continue
        diff = _extract_dirty_diff(obj)
        if diff is None:
            continue
        company_id = _get_loaded_attr(obj, "company_id") or ctx_company_id
        entity_id = _get_loaded_attr(obj, "id")
        if company_id is None or entity_id is None:
            continue
        before_raw, after_raw = diff
        pending_audit_rows.append(
            _build_audit_row(
                company_id=company_id,
                actor_id=actor_id,
                actor_is_system=actor_is_system,
                session_id=session_id,
                ip_address=ip_address,
                user_agent=user_agent,
                request_id=request_id,
                source=AuditSource.ORM.value,
                action=AuditAction.UPDATE.value,
                entity_type=entity_type,
                entity_id=str(entity_id),
                before_state=before_raw,
                after_state=after_raw,
            )
        )

    for obj in list(session.deleted):
        table_name = sa_inspect(obj).mapper.local_table.name
        entity_type = AUDITED_ORM_TABLES.get(table_name)
        if entity_type is None:
            continue
        company_id = _get_loaded_attr(obj, "company_id") or ctx_company_id
        entity_id = _get_loaded_attr(obj, "id")
        if company_id is None or entity_id is None:
            continue
        pending_audit_rows.append(
            _build_audit_row(
                company_id=company_id,
                actor_id=actor_id,
                actor_is_system=actor_is_system,
                session_id=session_id,
                ip_address=ip_address,
                user_agent=user_agent,
                request_id=request_id,
                source=AuditSource.ORM.value,
                action=AuditAction.DELETE.value,
                entity_type=entity_type,
                entity_id=str(entity_id),
                before_state=_extract_loaded_column_dict(obj),
                after_state=None,
            )
        )

    for audit_row in pending_audit_rows:
        session.add(audit_row)


def install_orm_audit_listener() -> None:
    """Idempotently attach the `Session.before_flush` ORM audit capture listener."""
    global _LISTENER_INSTALLED
    if _LISTENER_INSTALLED:
        return
    event.listen(Session, "before_flush", _capture_orm_before_flush)
    _LISTENER_INSTALLED = True


async def record_explicit_audit_event(session: AsyncSession, spec: AuditEventSpec) -> None:
    """Persist an explicit `AuditEventSpec` inside the active session transaction."""
    (
        resolved_company_id,
        actor_id,
        actor_is_system,
        session_id,
        ip_address,
        user_agent,
        request_id,
    ) = _resolve_context_attribution(
        explicit_company_id=spec.company_id,
        explicit_actor_id=spec.actor_id,
        explicit_actor_is_system=spec.actor_is_system,
        explicit_session_id=spec.session_id,
        explicit_ip_address=spec.ip_address,
        explicit_user_agent=spec.user_agent,
    )
    company_id = resolved_company_id or require_current_company_id()
    row = _build_audit_row(
        company_id=company_id,
        actor_id=actor_id,
        actor_is_system=actor_is_system,
        session_id=session_id,
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        source=spec.source.value,
        action=spec.action,
        entity_type=spec.entity_type,
        entity_id=spec.entity_id,
        before_state=spec.before_state,
        after_state=spec.after_state,
    )
    session.add(row)
