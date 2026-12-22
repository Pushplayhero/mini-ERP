# ADR-021: Phase 5B — Multi-Currency Realized Settlement & Period-End FX Revaluation

**Status:** Accepted
**Date:** 2026-12-22
**Deciders:** Project Scope Owner
**Phase / Milestone:** Phase 5B — Enterprise Multi-Currency Accounting

---

## Context

Earlier phases (ADR-005 R1, ADR-008 R12, ADR-014, ADR-015) prepared dual-currency columns (`currency_code`, `txn_debit`/`txn_credit`, `debit`/`credit`, `exchange_rate NUMERIC(20, 10)`, `rate_date`) and the global `exchange_rates` table, while enforcing a temporary TWD-only guard across `masterdata`, `ledger`, `receivables`, and `payables`. Real-world Taiwanese SME exporters and importers require invoicing/purchasing in foreign currencies (e.g., USD, JPY, EUR), settling invoices against bank receipts/payments at settlement rates, clearing GR/IR accruals across FX movements, and running period-end IAS 21 / EAS 22 monetary-item revaluations without breaking double-entry invariants or subledger-to-GL tie-out.

---

## Decisions

### Decision 1 — Core FX Port (`app/core/fx.py`) & Direct-Rate Fail-Closed Policy
- Provides zero business-module-import helpers (`get_company_functional_currency`, `ensure_active_currency`, `resolve_exchange_rate`, `convert_to_functional`, `allocate_functional_amount`).
- All amounts remain `NUMERIC(20, 6)` and rates `NUMERIC(20, 10)` quantized with Banker's Rounding (`ROUND_HALF_EVEN`).
- **Direct-Rate Lookup Only**: Resolves the latest `exchange_rates` row matching exact direction `(from_currency -> to_currency)` with `rate_date <= as_of_date`. Missing rates fail closed with HTTP `422` (no silent `1 / inverse_rate` calculation).
- Optional explicit `exchange_rate` / `rate_date` overrides are accepted on PO receipt, AR invoice/payment, AP bill/payment, and manual journal lines, and persisted as immutable transaction snapshots.

### Decision 2 — Dynamic Functional Currency & Partner Currency Locking
- Removes Phase 1 TWD-only restrictions from `CompanyCreate`, `CustomerCreate`/`Update`, `SupplierCreate`/`Update`, `ledger.service`, `receivables.service`, and `payables.service`.
- Enforces active-currency checks (`currencies.is_active = True`) on company, partner, exchange-rate, and journal-line writes (including batch CSV/JSON import).
- Locks `Customer`/`Supplier` rows `FOR UPDATE` and rejects `currency_code` mutation (`409 ConflictError`) once any order, invoice/bill, or payment exists for that partner, preventing mixed-currency subledger exposure.
- Taiwan statutory plugins (`tw_einvoice`, `tw_tax`) remain fail-closed to `TWD` so foreign-currency export invoices cannot corrupt MOF MIG 4.0 XML or 401 tax filings.

### Decision 3 — Dual-Currency Posting, Realized FX & GR/IR Clearing
Standard non-operating FX GL codes (resolved lazily on non-zero amounts so pure functional-currency tenants do not need them seeded):
- `7130` Realized FX Gain (`revenue`, non-operating)
- `7530` Realized FX Loss (`expense`, non-operating)
- `7135` Unrealized FX Gain (`revenue`, non-operating)
- `7535` Unrealized FX Loss (`expense`, non-operating)

Accounting entries:
1. **PO Goods Receipt (`purchase.goods_received`)**: Converts PO lines to functional currency with final-line residual convergence (`line_cost`). Posts `Dr 1300 Inventory` (functional) / `Cr 2110 GR/IR` (PO txn currency & functional snapshot). `costing` MWA consumes functional `line_cost` so `costing == 1300 == 2110`.
2. **Vendor Bill Issue (`payables.bill_issued`)**: Clears `2110 GR/IR` at receipt functional total, books `2000 AP` at bill-date FX rate, and posts any difference atomically to `7530` (loss) or `7130` (gain). `payables.bill_voided` posts the exact mirror.
3. **AR Allocation (`receivables.fx_realized_posted`)**: Uses `allocate_functional_amount()` (exact exhaustion residual on final settlement) and computes `realized_fx = payment_functional_amount - invoice_functional_amount`. Non-zero net command FX posts `Dr 1100 / Cr 7130` (gain) or `Dr 7530 / Cr 1100` (loss).
4. **AP Allocation (`payables.fx_realized_posted`)**: Computes `realized_fx = bill_functional_amount - payment_functional_amount`. Non-zero net command FX posts `Dr 2000 / Cr 7130` (gain) or `Dr 7530 / Cr 2000` (loss).
5. **AR/AP Aging Reports**: All aging buckets and `net_total` remain functional currency so `SUM(net_total)` ties out exactly to GL `1100`/`2000`; adds `functional_currency_code`, `txn_currency_code`, and `txn_net_total`.

### Decision 4 — Period-End Revaluation & Next-Period Auto-Reversal (`app/modules/ledger/revaluation.py`)
- Reconstructs open foreign-currency monetary balances *as of* `as_of_date` across `invoices`, `payments`, `vendor_bills`, and `vendor_payments` (deducting allocations with `allocation_date <= as_of_date`).
- Enforces `pg_advisory_xact_lock`, period `FOR SHARE` locking, one run per `(company_id, period_id)` (`409`), and immutable append-only `fx_revaluation_runs` / `fx_revaluation_lines` (forced RLS + `SELECT, INSERT` runtime grants + `platform.audit` tracking).
- Default `auto_reverse=True` posts the exact mirror reversal journal entry on day 1 of the next open accounting period inside the same transaction, eliminating double-counting of unrealized and realized FX across periods.

---

## Consequences & Deployment Checklist
- Alembic revision `0022_multicurrency_fx` (`a6b7c8d9e0f1`):
  - Backfills FX snapshot columns on `purchase_orders`, `invoices`, `payments`, `payment_allocations`, `vendor_bills`, `vendor_payments`, `vendor_payment_allocations`.
  - Adds `exchange_rates` CHECK constraints (`rate > 0`, distinct currencies) and composite index `ix_exchange_rates_pair_date`.
  - Adds forced-RLS tables `fx_revaluation_runs` and `fx_revaluation_lines` (`55 -> 57` forced-RLS tables, `42 -> 44` audited ORM tables).
  - Seeds `ledger.fx_revaluation.read` and `ledger.fx_revaluation.run` (`102 -> 104` total permissions).
- REST surface adds 5 endpoints (`GET /api/v1/exchange-rates/resolve`, `POST /api/v1/fx-revaluations/preview`, `POST /api/v1/fx-revaluations`, `GET /api/v1/fx-revaluations`, `GET /api/v1/fx-revaluations/{run_id}`).
- `import-linter` contracts remain `15/15` kept.
