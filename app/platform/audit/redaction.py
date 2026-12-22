"""Deterministic normalization, Compare-Then-Redact secret masking, and SHA-256 hashing."""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime
from enum import Enum
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED_PLACEHOLDER = "[REDACTED]"
_MAX_NORMALIZE_DEPTH = 16
_ACRONYM_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_URL_PREFIXES = (
    "http://",
    "https://",
    "postgres://",
    "postgresql://",
    "redis://",
    "rediss://",
    "amqp://",
    "amqps://",
)

_SAFE_KEY_EXCEPTIONS = frozenset(
    {
        "secret_prefix",
        "previous_secret_expires_at",
        "has_api_secret",
    }
)
_SENSITIVE_TOKENS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "secrets",
        "token",
        "tokens",
        "apikey",
        "authorization",
        "credential",
        "credentials",
        "passphrase",
        "jwt",
        "bearer",
        "cookie",
        "cookies",
        "dsn",
        "encrypted",
        "pem",
        "pfx",
        "pkcs12",
    }
)
_SENSITIVE_KEY_SUFFIX_PREFIXES = frozenset(
    {
        "api",
        "private",
        "access",
        "signing",
        "encryption",
        "secret",
        "client",
        "auth",
        "fernet",
        "hmac",
        "master",
    }
)
_SENSITIVE_COMPOUND_PAIRS = frozenset(
    {
        ("database", "url"),
        ("connection", "string"),
        ("conn", "str"),
    }
)
_URL_QUERY_EXTRA_SENSITIVE = frozenset({"key", "sig", "signature", "auth"})


def is_sensitive_key(key: str) -> bool:
    """Return True if a field/JSON key may carry credentials, tokens, or secrets."""
    step1 = _ACRONYM_BOUNDARY_RE.sub(r"\1_\2", key)
    step2 = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", step1).strip().lower()
    canonical = _NON_ALNUM_RE.sub("_", step2).strip("_")
    if not canonical or canonical in _SAFE_KEY_EXCEPTIONS:
        return False
    parts = [part for part in canonical.split("_") if part]
    if any(part in _SENSITIVE_TOKENS for part in parts):
        return True
    for left, right in itertools.pairwise(parts):
        if right in {"key", "keys"} and left in _SENSITIVE_KEY_SUFFIX_PREFIXES:
            return True
        if (left, right) in _SENSITIVE_COMPOUND_PAIRS:
            return True
    return False


def _redact_url_secrets(text: str) -> str:
    """Redact credentials or sensitive query params embedded in URL-like strings."""
    lower = text.lower()
    if not lower.startswith(_URL_PREFIXES):
        return text
    if "?" not in text and "@" not in text:
        return text
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text

    changed = False
    netloc = parsed.netloc
    if parsed.password is not None:
        host_port = parsed.hostname or ""
        if ":" in host_port:
            host_port = f"[{host_port}]"
        if parsed.port is not None:
            host_port = f"{host_port}:{parsed.port}"
        userinfo = (
            f"{parsed.username}:{REDACTED_PLACEHOLDER}"
            if parsed.username is not None
            else REDACTED_PLACEHOLDER
        )
        netloc = f"{userinfo}@{host_port}"
        changed = True

    query = parsed.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        new_pairs: list[tuple[str, str]] = []
        for qk, qv in pairs:
            qk_norm = qk.strip().lower()
            if (is_sensitive_key(qk) or qk_norm in _URL_QUERY_EXTRA_SENSITIVE) and qv != "":
                new_pairs.append((qk, REDACTED_PLACEHOLDER))
                changed = True
            else:
                new_pairs.append((qk, qv))
        if changed:
            query = urlencode(new_pairs, doseq=True, safe="[]")

    if not changed:
        return text
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))


def _normalize_scalar(value: Any, *, depth: int = 0) -> Any:
    result: Any
    if isinstance(value, Enum):
        result = _normalize_json_value(value.value, depth=depth + 1)
    elif value is None or isinstance(value, bool | int):
        result = value
    elif isinstance(value, str):
        result = _redact_url_secrets(value)
    elif isinstance(value, datetime):
        dt = value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
        result = dt.isoformat(timespec="microseconds")
    elif isinstance(value, date):
        result = value.isoformat()
    elif isinstance(value, bytes | bytearray | memoryview):
        result = REDACTED_PLACEHOLDER
    else:
        result = _redact_url_secrets(str(value))
    return result


def _normalize_json_value(value: Any, *, depth: int = 0) -> Any:
    if depth >= _MAX_NORMALIZE_DEPTH:
        return REDACTED_PLACEHOLDER
    if isinstance(value, Mapping):
        return {
            str(k): (
                REDACTED_PLACEHOLDER
                if is_sensitive_key(str(k)) and v is not None
                else _normalize_json_value(v, depth=depth + 1)
            )
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_normalize_json_value(item, depth=depth + 1) for item in value]
    if isinstance(value, set | frozenset):
        normalized_items = [_normalize_json_value(item, depth=depth + 1) for item in value]
        return sorted(
            normalized_items,
            key=lambda item: json.dumps(
                item,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ),
        )
    return _normalize_scalar(value, depth=depth)


def redact_state(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize `state` to deterministic JSON-safe values while masking secrets."""
    if state is None:
        return None
    normalized = _normalize_json_value(state, depth=0)
    assert isinstance(normalized, dict)
    return normalized


def format_occurred_at(occurred_at: datetime) -> str:
    """Normalize `occurred_at` to canonical UTC microsecond ISO-8601 string."""
    dt = (
        occurred_at.astimezone(UTC)
        if occurred_at.tzinfo is not None
        else occurred_at.replace(tzinfo=UTC)
    )
    return dt.isoformat(timespec="microseconds")


def compute_audit_record_hash(
    *,
    log_id: uuid.UUID,
    company_id: uuid.UUID,
    occurred_at: datetime,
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
) -> str:
    """Compute canonical SHA-256 hex digest over all immutable fields of an `AuditLog` row."""
    canonical_payload = {
        "id": str(log_id),
        "company_id": str(company_id),
        "occurred_at": format_occurred_at(occurred_at),
        "actor_id": str(actor_id) if actor_id is not None else None,
        "actor_is_system": bool(actor_is_system),
        "session_id": str(session_id) if session_id is not None else None,
        "ip_address": ip_address,
        "user_agent": user_agent,
        "request_id": request_id,
        "source": source,
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "before_state": before_state,
        "after_state": after_state,
    }
    encoded = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
