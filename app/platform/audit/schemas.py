"""Pydantic read/query/integrity schemas for `platform.audit` (ADR-020)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AuditLogRead(BaseModel):
    """Single immutable audit trail record returned by query APIs."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    occurred_at: datetime
    actor_id: uuid.UUID | None
    actor_is_system: bool
    session_id: uuid.UUID | None
    ip_address: str | None
    user_agent: str | None
    request_id: str | None
    source: str
    action: str
    entity_type: str
    entity_id: str
    before_state: dict[str, Any] | None
    after_state: dict[str, Any] | None
    record_hash: str
    hash_verified: bool


class AuditLogListResponse(BaseModel):
    """Paginated list of audit trail records."""

    items: list[AuditLogRead]
    total: int
    limit: int
    offset: int


class AuditIntegrityReport(BaseModel):
    """Result of full-table SHA-256 `record_hash` verification for a tenant."""

    company_id: uuid.UUID
    total_checked: int = Field(ge=0)
    valid_count: int = Field(ge=0)
    corrupted_ids: list[uuid.UUID] = Field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not self.corrupted_ids
