# ADR-019: Phase 4 Taiwan Localization (`tw.einvoice` / `tw.tax` / `tw.reports`)

**Status:** Accepted
**Date:** 2026-11-25
**Deciders:** Project Scope Owner
**Phase / Milestone:** Phase 4 Taiwan Localization

---

## Context

With Phase 1 Core Kernel, Phase 2 Platform Governance (`ADR-009`–`ADR-013`), Phase 3 Commercial Suites (`ADR-014`–`ADR-017`), and Pre-Phase 4 Staging Hardening (`ADR-018`) complete, Taiwanese SME self-hosted deployments require statutory Taiwan localization for electronic invoicing (財政部電子發票 MIG 4.0), Value-Added Tax (加值型及非加值型營業稅法 / 401 申報書與 81-byte 媒體檔), and local statutory financial reporting (EAS / T-IFRS 資產負債表、綜合損益表、總分類帳) without polluting the currency- and jurisdiction-agnostic core tables (`invoices`, `vendor_bills`, `journal_lines`).

---

## Decisions

### Decision 1 — Zero-Intrusion Plugin Boundary & HTTP Route Gating (`app/core/plugin_routing.py`)
- **Pure Plugin Architecture**: All Taiwan-specific tables, DTOs, services, and REST endpoints reside exclusively inside `app/plugins/tw_common`, `app/plugins/tw_einvoice`, `app/plugins/tw_tax`, and `app/plugins/tw_reports`, declared as built-in `PluginManifest` modules (`default_enabled=False`) so non-Taiwan or existing tenants experience zero behavior changes unless explicitly enabled per tenant in `company_plugins`.
- **Per-Tenant Plugin HTTP Gate**: Extends `PluginManifest` with declarative `permissions` and `routers`. `PluginHttpGate` + `RequirePluginEnabled(plugin_name)` Dependency verify at HTTP request entry that the tenant enabled the plugin (`403 PluginDisabledError` otherwise) and bind `plugin_config_context`. Startup `_validate_plugin_routers` fails closed on duplicate routers, colliding `(method, path)` pairs, missing `RequirePluginEnabled`, or invalid route markers.
- **Public Service Ports**: Exposes lightweight read/lock snapshots in `masterdata` (`get_company_snapshot_unchecked`, `get_customer_snapshot_unchecked`, `get_supplier_snapshot_unchecked`, `list_account_snapshots_unchecked`, `resolve_account_id_by_code_unchecked`), `receivables` (`get_invoice_for_localization_unchecked`, `RECEIVABLES_INVOICE_VALIDATE_VOID` hook), `payables` (`get_vendor_bill_for_localization_unchecked`), and `ledger` (`get_journal_entry_id_by_source_unchecked`, `get_account_balances_in_range_unchecked`, `list_general_ledger_lines_unchecked`), keeping all `14/14` `import-linter` contracts unbroken.

### Decision 2 — `tw_common`: Taiwan Validators, Tax Rounding & Formula Safety
- Implements dual **2023+ MOF `mod 5`** + legacy **`mod 10`** (including 7th-digit `= '7'` dual sum) BAN (統一編號) verification, 9-digit Tax Registration No (稅籍編號), GUI track/number (`[A-Z]{2}\d{8}`), Mobile Barcode (`/[\dA-Z+\-.]{7}`), CDC Barcode (`[A-Z]{2}\d{14}`), Love Code (`\d{3,7}`), and ROC bi-monthly period helpers (`YYY02/04/06/08/10/12`).
- Monetary VAT splits (`split_twd_vat_inclusive`, `compute_twd_vat_exclusive`) use `Decimal` `ROUND_HALF_UP` to whole integer TWD while storing in `NUMERIC(20, 6)` so `sales_amount + tax_amount == total_amount` holds identically.

### Decision 3 — `tw_einvoice`: Gapless GUI Tracks, B2B/B2C Carriers, Void Hooks, MIG 4.0 & Encrypted Gateways
- **Database Schema (`0020`)**: Adds 7 forced-RLS single-tenant tables (`tw_einvoice_gateway_configs`, `tw_einvoice_tracks`, `tw_einvoice_documents`, `tw_einvoice_lines`, `tw_einvoice_allowances`, `tw_einvoice_allowance_lines`, `tw_einvoice_transmissions`) and 5 permissions (`tw_einvoice.config.manage`, `tw_einvoice.track.{read,manage}`, `tw_einvoice.document.{read,manage}`).
- **Encrypted Gateway Credentials**: `tw_einvoice_gateway_configs.encrypted_api_secret` (`TEXT`) encrypts API secrets via `app.core.crypto.encrypt_secret` (`enc:v1:` `MultiFernet` per ADR-018), supports key rotation (`POST /gateway-config/rotate-secret`), validates `api_endpoint` against SSRF/credential injection, and never echoes plaintext in `GatewayConfigRead`.
- **Concurrency & Compliance**: Track number assignment locks the active `tw_einvoice_tracks` row with `SELECT ... FOR UPDATE`, enforcing chronological issue dates (`issued_date >= track.last_issued_date`) across split ranges and multi-track fallbacks, B2B vs B2C carrier/print rules (`print_mark IN ('Y','N')`, love codes forbidden with buyer BAN, B2C `F0401` `TaxAmount=0`), and partial unique index `uq_tw_einvoice_docs_ar_invoice_live` (at most one active e-invoice per AR invoice).
- **Hooks, Allowances & Gateways**: Subscribes `receivables.invoice.validate_void` (executed prior to workflow consumption) to block AR void while an active e-invoice exists (`409 ConflictError`). Generates deterministic XSD-compliant MIG 4.0 XML (`F0401`, `F0501`, `G0401`, `G0501`) in Taiwan Standard Time (`UTC+8`) delivered via `TURNKEY_OUTBOX` or HMAC-SHA256 `MOCK_VAC`, and emits `tw_einvoice.{invoice_issued,invoice_voided,allowance_issued,allowance_voided}` domain events.

### Decision 4 — `tw_tax`: Zero-Intrusion VAT Ledger, Auto `1260`/`2204` Reclassification & 81-Byte 401 Media Export
- **Schema (`0020`)**: Adds 2 forced-RLS single-tenant tables (`tw_tax_vouchers`, `tw_tax_declarations`) and 4 permissions (`tw_tax.{voucher,declaration}.{read,manage}`).
- **Event-Driven VAT Split & GL Reclassification**: Subscribes in-transaction (compatible with `replay_outbox` without `ActorContext`) to `receivables.invoice_{issued,voided}`, `payables.bill_{issued,voided}`, and `tw_einvoice.{invoice,allowance}_{issued,voided}`:
  - AR invoices create output tax vouchers (`5%` split) and reclassify `Dr 4000 Revenue / Cr 2204 Output VAT`; subsequent AR-linked e-invoice issuance enriches the existing voucher's `gui_number` without double-counting VAT, adjusts `2204` on zero-rated overrides, reverses `2204` immediately on GUI void, and posts replacement `2204` on GUI reissue.
  - AP bills create input tax vouchers (`deduction_code` default `'1'` deductible -> `Dr 1260 Input VAT / Cr 5110 PPV/Offset`, or `'3'`/`'4'` non-deductible skipping `1260`); repeated `deduction_code` reclassifications use deterministic `reclass_seq` source keys (`uuid5`) to atomically post reversal/claim journal entries.
- **401 Declaration & 81-Byte MOF TXT**: Previews/finalizes bi-monthly 401 totals with strict adjacent-period `prev_roc_bimonth` `carry_forward_offset_tax` chaining, coordinates period finalization via PostgreSQL transaction advisory locks (`409 ConflictError` on retroactive or out-of-order mutations), and renders strictly **81-byte CRLF ASCII** MOF media filing TXT (`BLTXT`, emitting `'F'` with blanked buyer BAN exclusively for voided output GUI invoices).

### Decision 5 — `tw_reports`: Dual EAS / T-IFRS Financial Statements & Audit CSV Exports
- **Schema (`0020`)**: Adds forced-RLS table `tw_report_account_mappings` and 2 permissions (`tw_reports.report.read`, `tw_reports.mapping.manage`).
- **Dual Taxonomy & Invariants**: Ships statutory default mappings for both `EAS` (企業會計準則) and `T_IFRS` (金管會認可 IFRS) alongside tenant-verified, domain-checked custom overrides (`account_id` ownership and natural statement-section compatibility validated against active company). Balance Sheet rolls net accumulated profit (`Revenue - Expense`) into Equity (`EAS-BS-3353` / `TIFRS-BS-3350`), enforcing `is_balanced = (total_assets == total_liabilities + total_equity)`. Income Statement isolates activity in `[start_date, end_date]` (`Operating Revenue -> Gross Profit -> Operating Income -> Pre-Tax -> Net Income`), and General Ledger computes chronological running balances from prior opening balances.
- **CSV Safety**: All three `?format=csv` exports emit UTF-8 BOM (`\ufeff`) for Taiwan Excel compatibility and sanitize cells via hardened `sanitize_csv_cell` (preserving clean signed decimals like `-1800.000000` while neutralizing leading Unicode whitespace/`Cf`/`Cc`, quote wrappers, and `=`, `+`, `-`, `@`, `|`, `;` formula payloads).

---

## Consequences & Deployment Checklist
- Alembic revision `0020` (`e4f5a6b7c8d9`) adds **10** single-tenant tables (`44 -> 54` forced-RLS tables under `mini_erp_app`), **12** PostgreSQL native enums, and **11** permissions (`90 -> 101`).
- Application `APIRoute` count expands `133 -> 161` (`4 Public / 4 Authenticated / 153 RequiresPermission / 0 invalid`) across **28** `/api/v1/tw/{einvoice,tax,reports}/*` routes.
- `app/cli/seed_demo.py` seeds `1260 Input VAT` and `2204 Output VAT` into the standard Chart of Accounts for immediate Taiwan localization evaluation.
- Existing tests and non-Taiwan tenants are unaffected (`default_enabled=False` on all three plugins).
