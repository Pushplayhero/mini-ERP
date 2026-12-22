"""Audit trail core port — ADR-020 / Phase 5A.

Defines zero-dependency audit primitives shared across core, business modules,
platform modules, and plugins without importing `app.platform.audit`:
- `AuditSource` / `AuditAction` enums
- `AuditRequestMetadata` + `ContextVar` helpers bound by HTTP middleware
- `AuditEventSpec` dataclass for explicit audit events
- `AuditSink` protocol, registration hook, and `record_audit_event()`
- `suppress_orm_audit()` narrow escape hatch for explicit/maintenance flows
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession


class AuditSource(StrEnum):
    """Origin channel that emitted an audit log entry."""

    ORM = "orm"
    SERVICE = "service"
    AUTH = "auth"
    CLI = "cli"


class AuditAction(StrEnum):
    """Canonical audit action categories."""

    CREATE = "CREATE"
    UPDATE = "UPDATE"
    DELETE = "DELETE"
    AUTH_LOGIN = "AUTH_LOGIN"
    AUTH_SWITCH_COMPANY = "AUTH_SWITCH_COMPANY"
    AUTH_ROTATE_SESSION = "AUTH_ROTATE_SESSION"
    AUTH_LOGOUT = "AUTH_LOGOUT"
    AUTH_LOGOUT_ALL = "AUTH_LOGOUT_ALL"
    AUTH_UPDATE_LOCALE = "AUTH_UPDATE_LOCALE"
    BATCH_EXPORT = "BATCH_EXPORT"


def sanitize_metadata_text(value: str | None, max_length: int) -> str | None:
    """Strip CR/LF/NUL control chars and bound metadata string length."""
    if value is None:
        return None
    cleaned = value.replace("\x00", "").replace("\r", " ").replace("\n", " ").strip()
    if not cleaned:
        return None
    return cleaned[:max_length]


@dataclass(frozen=True, slots=True)
class AuditRequestMetadata:
    """Ambient HTTP request/session metadata captured for audit log attribution."""

    session_id: uuid.UUID | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    request_id: str | None = None

    def normalized(self) -> AuditRequestMetadata:
        return AuditRequestMetadata(
            session_id=self.session_id,
            ip_address=sanitize_metadata_text(self.ip_address, 64),
            user_agent=sanitize_metadata_text(self.user_agent, 512),
            request_id=sanitize_metadata_text(self.request_id, 128),
        )


_current_audit_metadata: ContextVar[AuditRequestMetadata | None] = ContextVar(
    "current_audit_metadata", default=None
)
_orm_audit_suppressed: ContextVar[bool] = ContextVar("orm_audit_suppressed", default=False)


def set_audit_request_metadata(
    meta: AuditRequestMetadata,
) -> Token[AuditRequestMetadata | None]:
    """Bind normalized HTTP/CLI request metadata to the current async context."""
    return _current_audit_metadata.set(meta.normalized())


def reset_audit_request_metadata(token: Token[AuditRequestMetadata | None]) -> None:
    """Restore previous `AuditRequestMetadata` binding from `set_audit_request_metadata`."""
    _current_audit_metadata.reset(token)


def current_audit_request_metadata_or_none() -> AuditRequestMetadata | None:
    """Return the active normalized `AuditRequestMetadata`, or `None` if unbound."""
    return _current_audit_metadata.get()


@contextmanager
def audit_request_context(meta: AuditRequestMetadata) -> Iterator[AuditRequestMetadata]:
    """Context manager for binding `AuditRequestMetadata` cleanly across sync/async scopes."""
    normalized = meta.normalized()
    token = _current_audit_metadata.set(normalized)
    try:
        yield normalized
    finally:
        _current_audit_metadata.reset(token)


def is_orm_audit_suppressed() -> bool:
    """Return True when automatic ORM `before_flush` capture is temporarily suppressed."""
    return _orm_audit_suppressed.get()


@contextmanager
def suppress_orm_audit() -> Iterator[None]:
    """Temporarily disable automatic ORM `before_flush` capture within the active context."""
    token = _orm_audit_suppressed.set(True)
    try:
        yield
    finally:
        _orm_audit_suppressed.reset(token)


@dataclass(frozen=True, slots=True)
class AuditEventSpec:
    """Explicit audit event payload passed to `record_audit_event`."""

    entity_type: str
    entity_id: str
    action: str
    source: AuditSource = AuditSource.SERVICE
    before_state: dict[str, Any] | None = None
    after_state: dict[str, Any] | None = None
    company_id: uuid.UUID | None = None
    actor_id: uuid.UUID | None = None
    actor_is_system: bool | None = None
    session_id: uuid.UUID | None = None
    ip_address: str | None = None
    user_agent: str | None = None


class AuditSink(Protocol):
    """Runtime sink protocol implemented by `app.platform.audit` and wired in `app.main`."""

    async def __call__(self, session: AsyncSession, spec: AuditEventSpec) -> None:
        """Persist an explicit audit event inside the caller's `session` transaction."""
        ...


_audit_sink: AuditSink | None = None


def set_audit_sink(sink: AuditSink | None) -> None:
    """Register (or clear) the composition-root `AuditSink`."""
    global _audit_sink
    _audit_sink = sink


def get_audit_sink() -> AuditSink | None:
    """Return the currently registered `AuditSink`, if any."""
    return _audit_sink


async def record_audit_event(session: AsyncSession, spec: AuditEventSpec) -> None:
    """Emit an explicit audit event via the registered `AuditSink` (no-op if unregistered)."""
    if _audit_sink is None:
        return
    await _audit_sink(session, spec)
