# ADR-020: `platform.audit` — Immutable Audit Trail Engine

**Status:** Accepted
**Date:** 2026-12-02
**Deciders:** Project Scope Owner
**Phase / Milestone:** Phase 5A — Enterprise Audit Foundation

---

## Context

`docs/open-erp-master-plan.md` §2.8 mandates a full, tamper-evident audit trail (`who`, `when`, `before`, `after`) across key ERP tables beyond `TimestampAuditMixin` (`created_at`, `updated_at`, `created_by`, `updated_by`) and domain events (`outbox`). While Phases 1–4 implemented append-only accounting (`journal_entries`), transactional outbox publishing (`ADR-004`/`ADR-013`), and multi-layer PostgreSQL Row-Level Security (`ADR-018`/`ADR-019`), mutations across master data, workflows, plugins, custom fields, commercial documents, and session lifecycle lacked a unified, non-bypassable, redacted audit log with tenant-scoped query/export APIs and cryptographic integrity verification.

---

## Decisions

### Decision 1 — Modular-Monolith Core Port (`app/core/audit.py`) & 15th Import Contract
- **Dependency Inversion**: Business modules (`app.modules.*`), sibling platform slices (`permissions`, `plugins`, `customfields`, `workflow`, `integration`), and plugins (`app.plugins.*`) never import `app.platform.audit`. They depend solely on `app.core.audit` (`AuditRequestMetadata`, `AuditSource`, `AuditAction`, `AuditEventSpec`, `record_audit_event`).
- **Composition Root Wiring**: `app/main.py` installs the ORM flush listener (`install_orm_audit_listener()`), registers the explicit audit sink (`set_audit_sink(...)`), registers the batch export provider (`BatchEntityType.AUDIT_LOG`), and mounts `/api/v1/audit` routers.
- **Boundary Enforcement**: `pyproject.toml` adds a 15th `import-linter` contract (`platform.audit may depend on core and masterdata only`), forbids sibling platform packages from importing `app.platform.audit`, and protects bare `app.platform.audit` imports.

### Decision 2 — Hybrid Non-Bypassable Capture (ORM `before_flush` + Explicit Core Port Events)
- **Automatic ORM Interception (`Session.before_flush`)**:
  - Covers all **42** audited `TenantScopedMixin` tables across `masterdata`, `ledger`, `sales`, `purchase`, `inventory`, `costing`, `mrp`, `receivables`, `payables`, `platform.{plugins,customfields,workflow,integration}`, and `tw_{einvoice,tax,reports}` (`AUDITED_ORM_TABLES`).
  - Explicitly excludes only `audit_logs` itself, append-only replay command deduplication tables (`payment_allocation_commands`, `vendor_payment_allocation_commands`), and raw XML transmission retry logs (`tw_einvoice_transmissions`) (`EXCLUDED_ORM_AUDIT_TABLES`). Static completeness tests enforce that every mapped `TenantScopedMixin` table belongs to exactly one of these two disjoint sets.
  - Pre-assigns `obj.id = uuid.uuid4()` on new entities during `before_flush` so `CREATE` entries always record the exact primary key before DB insert.
  - Filters out no-op updates touching only `updated_at`/`updated_by`, and emits `AuditLog` entries inside the **exact same database transaction and `SAVEPOINT`** (so rolled-back transactions and `dry_run` imports leave zero orphan audit rows).
- **Explicit Core Port Capture (`record_audit_event`)**:
  - **`costing.sync_standard_cost`**: The single business mutation executed via SQL Core `update(_PRODUCTS)` emits an explicit `product` `UPDATE` audit record (`before_state` / `after_state` `standard_cost`).
  - **Authentication & Session Lifecycle (`platform.permissions`)**: Successful `login` (`AUTH_LOGIN`), `switch_company` (`AUTH_SWITCH_COMPANY`), `rotate_session` (`AUTH_ROTATE_SESSION`), `logout` (`AUTH_LOGOUT`), and `logout_all` (`AUTH_LOGOUT_ALL`) emit explicit tenant-scoped audit records. Unauthenticated `401` login failures are deliberately excluded from `audit_logs` writes to prevent unauthenticated write-amplification DoS (`AB-006`).
  - **Batch Data Export (`platform.integration`)**: Every `export_batch_data` execution emits a `BATCH_EXPORT` audit event capturing `entity_type`, `format`, and `row_count`.

### Decision 3 — Compare-Then-Redact Secret Protection
- Sensitive fields (`encrypted_api_secret`, `signing_secret`, `previous_signing_secret`, `password_hash`, `token_hash`, or keys matching secret/token/password patterns inside nested JSONB) are **compared in raw form first** to detect whether an actual change occurred, and then replaced with `"[REDACTED]"` before persistence or hashing. Key rotations therefore leave verifiable audit evidence without exposing plaintext or ciphertext secrets.

### Decision 4 — Lock-Free Per-Row SHA-256 Integrity + Dual DB Immutability + Forced RLS
- **Why Per-Row `record_hash` Instead of Sequential `prev_hash` Chaining**: Locking a per-tenant sequence row to chain `prev_hash` would serialize unrelated concurrent business transactions (e.g., concurrent sales orders and e-invoice track allocations) and introduce `AB-BA` deadlock risk.
- **Defense-in-Depth Tamper Resistance**:
  1. `mini_erp_app` runtime role receives **`GRANT SELECT, INSERT ON TABLE audit_logs`** only (no `UPDATE` or `DELETE` privileges).
  2. PostgreSQL trigger `trg_audit_logs_immutable` (`BEFORE UPDATE OR DELETE ON audit_logs`) rejects row mutations even from table-owner connections (while remaining compatible with `TRUNCATE` test isolation).
  3. Deterministic Canonical JSON SHA-256 `record_hash` verified on API reads (`hash_verified`) and batch CLI scans (`app/cli/manage_audit.py verify-integrity`).
  4. Forced PostgreSQL Row-Level Security (`tenant_isolation_policy` under `mini_erp_app`) isolates `audit_logs` per `company_id` (`54 -> 55` forced-RLS tables).

### Decision 5 — Read-Only Query/Export API & Operator CLI
- **REST Surface (`/api/v1/audit/*`)**: Exposes strictly `GET` routes guarded by `RequiresPermission("platform.audit.read")`:
  - `GET /api/v1/audit/logs` (filtered by `entity_type`, `entity_id`, `actor_id`, `action`, `source`, `request_id`, `occurred_from`, `occurred_to`, `limit`, `offset`)
  - `GET /api/v1/audit/logs/export` (`format=csv|json`, optional UTF-8 BOM, OWASP formula neutralization, bounded `max_rows` guard)
  - `GET /api/v1/audit/logs/{log_id}` (404 cross-tenant)
- **Batch Integration (`BatchEntityType.AUDIT_LOG`)**: Registered as export-only (`EXPORT_SUPPORTED_ENTITIES` 17th entity); batch import of `audit_log` fails closed with `422`.
- **Operator CLI (`app/cli/manage_audit.py`)**: Binds least-privilege `AUDIT_CLI_ACTOR` (`platform.audit.read` only) for `verify-integrity` (`--company-code` | `--company-id` | `--all-companies`) and `export-archive` (`jsonl` / `csv` with SHA-256 digest summary).

---

## Consequences & Deployment Checklist
- Alembic revision `0021_platform_audit` (`f5a6b7c8d9e0`) adds `audit_logs` (`54 -> 55` forced-RLS tables), triggers `audit_block_mutation()`, and permission `platform.audit.read` (`101 -> 102` total permissions).
- Application `APIRoute` count expands `161 -> 164` (`4 Public / 4 Authenticated / 156 RequiresPermission / 0 invalid`).
- `import-linter` expands from `14` to **`15`** contracts kept.
