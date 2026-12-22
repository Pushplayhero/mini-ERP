"""Core exception hierarchy.

Kept in `app.core` (not per-module) so both the kernel and business modules can
raise/catch a shared vocabulary, and so `app.main` can register a single set of
FastAPI exception handlers.
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base class for all application-raised errors."""

    default_error_code: str = "error.common.domain_validation"

    def __init__(
        self,
        message: str = "",
        *,
        error_code: str | None = None,
        error_params: dict[str, Any] | None = None,
    ) -> None:
        self.error_code = error_code or self.default_error_code
        self.error_params = dict(error_params) if error_params is not None else None
        super().__init__(message)


class TenancyContextError(AppError):
    """Raised when a query touches tenant-scoped data without a company context.

    This is the fail-closed guard required by master-plan §10.2: an unset
    company context must never silently return an unfiltered (or empty)
    result set — it must raise.
    """

    default_error_code = "error.common.tenancy_context_required"


class ActionDeniedError(AppError):
    """Raised by `app.core.authorization.require_permission()` (ADR-009).

    Fail-closed for two distinct reasons, both raising this same exception:
    no `ActorContext` is bound at all (unauthenticated, in the HTTP path
    this is a 401 — but that mapping happens in `AuthenticationMiddleware`,
    not here, since a CLI/non-HTTP caller sees this exception directly with
    no HTTP status to map to), or a bound actor's `permission_codes` does
    not include the requested action (authenticated but unauthorized, 403).
    """

    default_error_code = "error.common.action_denied"


class NotFoundError(AppError):
    """Requested entity does not exist (or is not visible in the current tenant)."""

    default_error_code = "error.common.not_found"

    def __init__(self, entity: str, entity_id: object) -> None:
        self.entity = entity
        self.entity_id = entity_id
        super().__init__(
            f"{entity} {entity_id!r} not found",
            error_code="error.common.not_found",
            error_params={"entity": entity, "entity_id": entity_id},
        )


class ConflictError(AppError):
    """A uniqueness/state constraint was violated (maps to HTTP 409)."""

    default_error_code = "error.common.conflict"


class DomainValidationError(AppError):
    """Input passed schema validation but violates a domain invariant (maps to HTTP 422).

    Used by `ledger` (ADR-005) for checks that are cheap to do before ever
    touching the database — e.g. an entry whose lines do not balance, or a
    line quoted in an unsupported currency — so the caller gets a precise
    422 instead of waiting for the DB constraint trigger (R1/Decision 2) to
    reject an unbalanced entry at commit time. The DB trigger remains the
    defense-in-depth backstop for any writer that bypasses this service.
    """

    default_error_code = "error.common.domain_validation"


class PeriodNotOpenError(ConflictError):
    """Posting targets an accounting period that is closed or does not exist (HTTP 409).

    ADR-005 R4: `entry_date` must resolve to an `accounting_periods` row with
    `status = 'open'`. Subclasses `ConflictError` so it is handled by the
    same 409 handler without extra registration in `app.main`.
    """

    default_error_code = "error.ledger.period_not_open"

    def __init__(self, year: int, month: int, *, reason: str) -> None:
        self.year = year
        self.month = month
        self.reason = reason
        super().__init__(
            f"No open accounting period for {year:04d}-{month:02d} ({reason})",
            error_code="error.ledger.period_not_open",
            error_params={"year": year, "month": month, "reason": reason},
        )


class ReversalNotAllowedError(ConflictError):
    """A reversal was requested that ADR-005 R3 explicitly forbids (HTTP 409).

    Either the target entry has already been reversed once (`reversal_of_id`
    is `UNIQUE`), or the target entry is itself a reversal entry.
    """

    default_error_code = "error.ledger.reversal_not_allowed"


class CreditLimitExceededError(ConflictError):
    """A sales order confirm was vetoed by the credit-limit plugin (HTTP 409).

    Lives here rather than in `app.plugins.credit_limit` itself, following
    this file's established convention of housing shared-but-specific
    business errors centrally (`PeriodNotOpenError`/`ReversalNotAllowedError`
    are ledger-specific yet live here too) so `app.main` keeps registering
    exactly one set of exception handlers regardless of which layer
    (kernel, module, or — new this week — plugin) raised the error. Plugins
    are free to define exceptions in their own files instead (ADR-006
    Decision 2 places no restriction either way); this one is central
    because a 409 raised from inside a hook handler needs to be
    indistinguishable, to `app.main`'s handlers, from any other
    `ConflictError` a module might raise.
    """

    default_error_code = "error.sales.credit_limit_exceeded"


class SecretEncryptionConfigError(AppError, RuntimeError):
    """Raised when application secret encryption keys are missing or invalid."""


class SecretDecryptionError(AppError):
    """Raised when an encrypted secret fails decryption or integrity validation."""
