# ADR-022: Phase 5C — Internationalization (`app.core.i18n` & `platform.i18n`)

**Status:** Accepted
**Date:** 2026-12-22
**Deciders:** Project Scope Owner
**Phase / Milestone:** Phase 5C — Bilingual Message Catalog & Multi-Language Master Data

---

## Context

`open-erp-master-plan.md` §2.7 requires bilingual (`en` / `zh-TW`) support across error messages, field labels, and master-data display names without breaking the existing English-first API contract or introducing cross-module coupling.

---

## Decisions

### Decision 1 — Zero-Dependency Core Port (`app.core.i18n`) & 7th Platform Module (`app.platform.i18n`)
- `app/core/i18n_catalog.py` stores the built-in `en` / `zh-TW` message catalog with unit-tested 100% key parity across locales.
- `app/core/i18n.py` provides BCP-47 normalization, bounded RFC 9110 `Accept-Language` `q`-value negotiation, `ContextVar` locale/raw-names bindings, safe template formatting (`translate`), and resolver ports (`EntityTranslationResolver`, `GlobalTranslationResolver`).
- `app/platform/i18n/` follows the established platform module pattern (`ADR-009`–`ADR-013`, `ADR-020`), governed by the **16th** `import-linter` contract (`platform.i18n may depend on core and masterdata only`) and added to all sibling forbidden lists and `no bare imports`.

### Decision 2 — Dedicated Translation Tables with Forced RLS & Audit
- `entity_translations`: tenant-scoped (`TenantScopedMixin` + `TimestampAuditMixin`), forced PostgreSQL RLS (`57 -> 58` tables), audited by `platform.audit` (`44 -> 45` tables), CHECK-constrained to valid `(entity_type, field_name, locale)` pairs (`customer`/`supplier`/`product`/`account` `name`, `custom_field_definition` `label`, `bom` `notes`).
- Writes acquire the tenant company lock (`masterdata.service.lock_company_unchecked`) and verify every `(entity_type, entity_id)` belongs to the active `company_id` (404 otherwise), preventing cross-tenant probing and orphan rows.
- `global_translations`: shared reference table for `uom.name` and `currency.name`; public HTTP read, CLI-only write (`app/cli/manage_i18n.py`, `platform.i18n.global_manage`).

### Decision 3 — Locale Precedence & Backward-Compatible Error Envelopes
- Precedence: `?lang=` > `Accept-Language` > `users.preferred_locale` > `companies.default_locale` > `MINI_ERP_DEFAULT_LOCALE` (`en`).
- All HTTP responses include `Content-Language` and preserve `Vary: Accept-Language`.
- Exception handlers emit `{"detail": "...", "error_code": "..."}` while preserving default English `detail` text when `en` is active.
- `PATCH /auth/me/locale` lets authenticated users persist/clear `preferred_locale` and records `AUTH_UPDATE_LOCALE` in `audit_logs`.

### Decision 4 — Transparent Read Localization Without ORM Mutation
- Read endpoints across `masterdata`, `customfields`, `mrp` BOMs, and `tw_reports` batch-fetch translations in a single indexed query and apply overrides solely to Pydantic DTO copies (`model_copy(update=...)`), never mutating attached ORM instances.
- Callers may pass `X-Raw-Names: true` to bypass display-name translation for administrative editing.
- `tw_reports` localizes account names, carries `locale` on report DTOs, and switches CSV headers dynamically between `zh-TW` and `en` using `report.currency_code`.

---

## Consequences & Deployment Checklist
- Alembic revision `0023_platform_i18n` (`b7c8d9e0f1a2`):
  - Adds `companies.default_locale` (`DEFAULT 'en'`) and `users.preferred_locale` (`NULL`).
  - Creates forced-RLS `entity_translations` (`57 -> 58` RLS tables, `44 -> 45` audited ORM tables) and `global_translations`.
  - Seeds `platform.i18n.read`, `platform.i18n.manage`, and `platform.i18n.global_manage` (`104 -> 107` total permissions, granted to `admin`).
- Adds 7 REST endpoints (`169 -> 176` application `APIRoute`s = `7 Public / 5 Authenticated / 164 RequiresPermission`): 6 under `/api/v1/i18n/*` + `PATCH /auth/me/locale`.
- `BatchEntityType.ENTITY_TRANSLATION` expands batch export support (`17 -> 18` entities).
- `import-linter` contracts expand `15 -> 16` kept.
