"""Unit tests for the audit Core Port (ADR-020 / Phase 5A)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import (
    AuditAction,
    AuditEventSpec,
    AuditRequestMetadata,
    AuditSource,
    audit_request_context,
    current_audit_request_metadata_or_none,
    get_audit_sink,
    is_orm_audit_suppressed,
    record_audit_event,
    reset_audit_request_metadata,
    sanitize_metadata_text,
    set_audit_request_metadata,
    set_audit_sink,
    suppress_orm_audit,
)


@pytest.fixture(autouse=True)
def _restore_audit_sink() -> Iterator[None]:
    original = get_audit_sink()
    set_audit_sink(None)
    yield
    set_audit_sink(original)


def test_metadata_sanitization_and_context_manager() -> None:
    assert sanitize_metadata_text("  203.0.113.1\r\n  ", 64) == "203.0.113.1"
    assert sanitize_metadata_text("  \x00\n  ", 64) is None
    assert sanitize_metadata_text("abcdef", 4) == "abcd"

    assert current_audit_request_metadata_or_none() is None
    sid = uuid.uuid4()
    meta = AuditRequestMetadata(
        session_id=sid,
        ip_address="198.51.100.7\n",
        user_agent="pytest-ua\x00/1.0",
        request_id="req-123\r",
    )
    with audit_request_context(meta) as active:
        assert active.session_id == sid
        assert active.ip_address == "198.51.100.7"
        assert active.user_agent == "pytest-ua/1.0"
        assert active.request_id == "req-123"
        assert current_audit_request_metadata_or_none() == active

        tok = set_audit_request_metadata(AuditRequestMetadata(ip_address="192.0.2.5"))
        try:
            nested = current_audit_request_metadata_or_none()
            assert nested is not None
            assert nested.ip_address == "192.0.2.5"
        finally:
            reset_audit_request_metadata(tok)

        assert current_audit_request_metadata_or_none() == active
    assert current_audit_request_metadata_or_none() is None


def test_suppress_orm_audit_context_manager() -> None:
    assert is_orm_audit_suppressed() is False
    with suppress_orm_audit():
        assert is_orm_audit_suppressed() is True
    assert is_orm_audit_suppressed() is False


@pytest.mark.asyncio
async def test_record_audit_event_noop_and_delegation() -> None:
    mock_session = AsyncMock(spec=AsyncSession)
    spec = AuditEventSpec(
        entity_type="product",
        entity_id=str(uuid.uuid4()),
        action=AuditAction.UPDATE,
        source=AuditSource.SERVICE,
        before_state={"standard_cost": "10.000000"},
        after_state={"standard_cost": "12.000000"},
    )

    # Safe no-op when no sink registered
    assert get_audit_sink() is None
    await record_audit_event(mock_session, spec)

    # Delegates to registered sink
    sink = AsyncMock()
    set_audit_sink(sink)
    assert get_audit_sink() is sink
    await record_audit_event(mock_session, spec)
    sink.assert_awaited_once_with(mock_session, spec)
