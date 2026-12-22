# mini-erp

English | [繁體中文](README.zh-TW.md)

![coverage](https://raw.githubusercontent.com/Pushplayhero/mini-ERP/badges/coverage.svg)

> Not a Digiwin with more features — the Digiwin Taiwanese SMEs can
> self-host, extend by writing a plugin instead of buying consultant
> hours, and actually trust with their data. Open-source, API-first,
> plugin-extensible ERP kernel.

**This repository state = Phase 1 ("Kernel") + Phase 2 Platform + Phase 3 Suites + Pre-Phase 4 Staging Hardening (`ADR-018`) + Phase 4 Taiwan Localization (`ADR-019`) + Phase 5A Immutable Audit Trail (`ADR-020`) + Phase 5B Multi-Currency FX Settlement & Revaluation (`ADR-021`) + Phase 5C Internationalization (`ADR-022`).** Nine business
modules — masterdata (incl. customers & suppliers), ledger, sales, purchase,
inventory + shipping/receiving, costing (MWA valuation / landed cost / PPV / revaluation),
mrp (multi-level BOM / work orders / `1310` WIP / topological MRP), receivables, and payables —
implement the full order-to-cash (O2C), procure-to-pay (P2P: PO → GR/IR receipt → vendor bill →
payment/allocation/aging), and manufacturing (BOM → WO issue/return/receipt → `1310` WIP → MWA
finished-goods capitalization) loops on top of a real double-entry posting engine,
each backed by an [architecture decision record](docs/adr/README.md); ADR-003 through ADR-008 each passed a real
`codex` CLI consensus review before implementation, and ADR-001/ADR-002
document decisions already made and shipped in Weeks 1-2 (see "Design
Decisions" below for the distinction). See `docs/open-erp-master-plan.md`
for the longer-term plan (Platform → Suites → Taiwan localization) and
`docs/mini-erp-architecture.md` for the original kernel blueprint this
phase implements.

## Non-Goals

Out of scope for the kernel: untrusted plugin sandboxing (plugins are trusted in-process code, master-plan §10.3 / ADR-010), arbitrary BPMN workflow scripting or visual workflow engines (platform.workflow provides deterministic, tenant-scoped amount-threshold approval gates with strict Separation of Duties for critical business transitions per ADR-012, not arbitrary BPMN script orchestration or external human-task forms), custom fields on line/fact-level tables (`platform.customfields` governs the `custom_data JSONB` column on the 15 primary tenant-scoped business entities — customers, suppliers, products, accounts, sales orders, purchase orders, invoices, payments, vendor bills, vendor payments, cost adjustments, BOMs, work orders, journal entries, and accounting periods — via `custom_field_definitions`, `/api/v1/custom-fields`, and `app/cli/manage_custom_fields.py` per ADR-011, but not on order lines, journal lines, or stock moves, and there is no admin frontend UI), and any frontend
(this is an API-only kernel — `/docs` is the interactive client for now).
Taiwan localization (`tw_einvoice`, `tw_tax`, `tw_reports`) ships as opt-in built-in plugins (`default_enabled=False`) under `app/plugins/`.

## Tech stack

Python 3.12 · FastAPI · SQLAlchemy 2.0 (async, asyncpg) · Pydantic v2 ·
PostgreSQL 16 (strict types, DB-level constraints) · Alembic · pytest +
pytest-asyncio + testcontainers-postgres. Tested on Linux and Windows.

## Why this exists

A lot of ERP tutorials demonstrate "how to insert into a `sales_orders`
table" and stop. Real ERP kernels are interesting because of the
invariants they must maintain *across* tables:

- **Immutability of posted financial state:** Once an accounting period
  closes or a journal entry posts, it is NEVER mutated or deleted.
  Corrections are posted as explicit reversals (ADR-005).
- **The O2C invariants hold under concurrency:** Two users trying to
  fulfill the last unit of stock or exceed a credit limit simultaneously
  cannot both succeed; one commits, one gets a structured `409 Conflict`
  (ADR-006, ADR-007).
- **Every financial movement is backed by balanced double-entry
  bookkeeping:** A shipment posts COGS + Inventory; an invoice posts AR +
  Revenue; a payment posts Cash + AR. No money moves without two balanced
  sides.
- **Fail-closed multi-tenancy (ORM + PostgreSQL RLS):** Queries without an active company context RAISE at the ORM layer and see/mutate zero rows under forced PostgreSQL Row-Level Security (`mini_erp_app` `NOBYPASSRLS` across all **58** single-tenant tables, `ADR-018`–`ADR-022`); nothing returns all rows or silently falls back.

This codebase is a clean, minimal reference implementation of those
rules. It is structured to be read top-to-bottom, with ADRs documenting
every non-obvious decision.

## Development

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-extras
cp .env.example .env

export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "Bootstrap admin password: " BOOTSTRAP_ADMIN_PASSWORD && echo
export BOOTSTRAP_ADMIN_PASSWORD
export BOOTSTRAP_COMPANY_CODE=MAIN
export BOOTSTRAP_COMPANY_NAME='Main Company'

make up
make bootstrap
make seed
make demo
make demo-platform
make demo-suites
make demo-taiwan
make check
```

`make bootstrap` is the first-install command that creates the initial
administrator user and company. `make seed` populates the demo dataset
(and is safe to rerun idempotently). `make demo` executes the live O2C walkthrough,
`make demo-platform` demonstrates Phase 2 governance (`credit_limit` plugin
switching, custom field validation & Banker's Rounding, and multi-level SoD
approval workflows), `make demo-suites` walks the closed-loop Phase 3
Business Suites flow (`purchase` -> `payables` -> `costing` MWA/Landed Cost ->
multi-level `mrp` -> `sales` & Trial Balance), and `make demo-taiwan` walks
the Phase 4 Taiwan localization plugins (per-tenant gating, `MOCK_VAC` encrypted
gateway, MIG 4.0 `F0401`/`G0401` e-invoicing, `1260`/`2204` auto VAT reclassification,
401 carry-forward + 81-byte BLTXT export, and EAS/T-IFRS BOM CSV reporting). See also [CHANGELOG.md](CHANGELOG.md),
the [`v0.2.0-platform` release notes](docs/releases/v0.2.0-platform.md),
the [`v0.3.0-suites` release notes](docs/releases/v0.3.0-suites.md), and
the [`v0.4.0-taiwan` release notes](docs/releases/v0.4.0-taiwan.md).

`make test` runs the full test suite against an ephemeral PostgreSQL
container (via `testcontainers-postgres` when Docker is running, with
automatic fallback to embedded `pgserver` for sandboxed/no-daemon
environments). The Docker-compose path (`make up` + `make bootstrap` + `make seed` + `make demo`)
is the reference workflow for end-to-end testing.

## Quick start

### Docker Compose

```bash
cp .env.example .env

export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "Bootstrap admin password: " BOOTSTRAP_ADMIN_PASSWORD && echo
export BOOTSTRAP_ADMIN_PASSWORD
export BOOTSTRAP_COMPANY_CODE=MAIN
export BOOTSTRAP_COMPANY_NAME='Main Company'

make up
make bootstrap
make seed
make demo
```

`make bootstrap` creates the initial administrator user and tenant company
(first-install only). `make seed` populates the demo dataset idempotently.

`make demo`'s output looks like this (see "Try it" below for the same
flow as raw `curl`):

```
Order SO-2026-000001: shipped, total 300.000000
Invoice INV-2026-000001: open, total 300.000000
Payment received and fully allocated.

Trial balance:
  code   account                             debit           credit
  1000   Cash                           300.000000         0.000000
  1100   Accounts Receivable            300.000000       300.000000
  1300   Inventory                        0.000000        90.000000
  4000   Revenue                          0.000000       300.000000
  5000   COGS                            90.000000         0.000000
         TOTAL                          690.000000       690.000000
```

Other Makefile targets: `make down` (stop), `make clean` (stop + drop the
volume), `make test` (`pytest` inside your own environment), `make secret-scan`
(`scripts/secret_scan.py --git-history`), `make check`
(the exact `ruff check` → `ruff format --check` → `mypy` → `lint-imports`
→ `secret-scan` → `pytest` sequence CI runs).

### Running on your host (no Docker)

Start a PostgreSQL instance, then configure the application explicitly:

```bash
uv sync --group dev
cp .env.example .env

export DATABASE_URL='postgresql+asyncpg://mini_erp:mini_erp@localhost:5432/mini_erp'
export APP_ENVIRONMENT=development
export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "Bootstrap admin password: " BOOTSTRAP_ADMIN_PASSWORD && echo
export BOOTSTRAP_ADMIN_PASSWORD
export BOOTSTRAP_COMPANY_CODE=MAIN
export BOOTSTRAP_COMPANY_NAME='Main Company'

uv run alembic upgrade head
```

In terminal 1, start the API:

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In terminal 2, run the direct CLI commands:

```bash
uv run python -m app.cli.bootstrap_admin
uv run python -m app.cli.seed_demo
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_o2c
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_platform
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_suites
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_taiwan
```

`seed_demo` talks directly to PostgreSQL. `demo_o2c`, `demo_platform`, `demo_suites`,
and `demo_taiwan` are HTTP clients and therefore require the running uvicorn process.

## Architecture

```mermaid
graph TB
    Client["curl / API client"]

    subgraph App["mini-erp — one FastAPI process (modular monolith, ADR-001)"]
        MW["AuthenticationMiddleware<br/>verifies Bearer token & binds Session Context"]

        subgraph Modules["business modules — independent, no cross-module imports (CI-enforced)"]
            MD["masterdata<br/>companies · customers · suppliers · products · UoM · accounts"]
            SA["sales<br/>orders: draft → confirmed → shipped"]
            PU["purchase<br/>orders: draft → confirmed → received"]
            IN["inventory<br/>append-only stock_moves + stock_summary"]
            CO["costing<br/>MWA cost subledger · landed cost · PPV · revaluation"]
            MR["mrp<br/>BOMs · work orders · 1310 WIP · net requirements"]
            RE["receivables<br/>invoices · payments · AR aging"]
            AP["payables<br/>vendor bills · payments · AP aging"]
        end

        PL["plugins<br/>credit_limit & custom hooks (ADR-006, ADR-010)"]
        EB["event bus<br/>app/core/events.py (ADR-004)"]
        LE["ledger<br/>posting engine + trial balance (ADR-003, ADR-005)"]
    end

    PG[("PostgreSQL 16<br/>append-only fact tables, ADR-002")]

    Client -->|"HTTP + Authorization: Bearer <token>"| MW
    MW --> MD & SA & PU & IN & CO & MR & RE & AP
    SA -->|"sales.order.validate_confirm hook"| PL
    PU -->|"purchase.order.validate_confirm hook"| PL
    MR -->|"mrp.work_order.validate_confirm hook"| PL
    SA -->|"publish: order_confirmed, goods_shipped"| EB
    PU -->|"publish: order_confirmed, goods_received"| EB
    CO -->|"publish: landed_cost / ppv / revaluation"| EB
    MR -->|"publish: wo_confirmed, material_*, production_received"| EB
    RE -->|"publish: invoice_issued/voided, payment_received/voided"| EB
    AP -->|"publish: bill_issued/voided, payment_issued/voided"| EB
    EB -->|"goods_shipped / goods_received / mrp.* FIRST: stock move"| IN
    EB -->|"goods_shipped / goods_received / mrp.* SECOND: MWA cost move"| CO
    EB -->|"LAST + costing/receivables/payables: balanced JEs"| LE
    MD & SA & PU & IN & CO & MR & RE & AP & LE --> PG
```

Every arrow into a *tenant-scoped* operation crosses the
active Session Context tenancy filter (see "Multi-tenancy" below) before
any query runs — currency/UoM reference data is the one exception
(global, not company-owned; see the `curl` walkthrough below). `sales`
publishes `order_confirmed` too, but it currently has no subscriber at
all (ADR-006 Decision 4) — registered so `publish()`/replay still
validate its schema and it still gets an outbox row, but nothing reacts
to "confirmed" on its own; the ledger/inventory reaction happens
downstream, at `ship`. `goods_shipped` is the interesting one: the event
bus dispatches it to **three** subscribers in the SAME transaction, and
**their order is normative, not incidental** (ADR-007 Decision 1, ADR-016 Decision 1) —
`inventory` (deducts stock) runs first, `costing` (updates MWA valuation) runs second,
and `ledger.posting` (posts Dr COGS / Cr Inventory) runs last,
"move the goods, update valuation, then account for them"; any order
would still commit or roll back atomically together, but the ordering
determines which handler's exception is attributed as the failure
reason on a bad `ship`. Full O2C flow: order confirm → ship (posts
COGS/Inventory, deducts stock) → `receivables` invoice (posts
AR/Revenue) → payment (posts Cash/AR) → allocation (subledger-only,
posts nothing) — proved end to end by
`tests/e2e/test_o2c_end_to_end.py` and, for Hypothesis-generated (bounded,
not literally unbounded) legal operation sequences,
`tests/e2e/test_property_o2c_balances.py`.

## Try it: the O2C flow as `curl`

First, ensure the app is up and bootstrapped:

```bash
make up

export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "Bootstrap admin password: " BOOTSTRAP_ADMIN_PASSWORD && echo
export BOOTSTRAP_ADMIN_PASSWORD
export BOOTSTRAP_COMPANY_CODE=MAIN
export BOOTSTRAP_COMPANY_NAME='Main Company'

make bootstrap
```

Then run the full O2C flow using bearer session authentication (redact/replace
the UUIDs with whatever your own run produces):

```bash
BASE=http://localhost:8000
API=$BASE/api/v1

# 1. Login to obtain a bearer session token (ADR-009 Authentication).
# Pipe credentials from environment variables via stdin so secrets never appear
# in shell history or curl process arguments.
TOKEN=$(python3 -c 'import json, os; print(json.dumps({"email": os.environ["BOOTSTRAP_ADMIN_EMAIL"], "password": os.environ["BOOTSTRAP_ADMIN_PASSWORD"]}))' \
  | curl -s -X POST "$BASE/auth/login" -H 'Content-Type: application/json' --data-binary @- \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# Every authenticated request uses Authorization: Bearer <token> (tenancy is
# resolved ambiently from the active session).
H=(-H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json")

# Reference data (currencies, UoM) and the initial company are seeded at bootstrap.
# Discover the seeded UoM:
UOM_ID=$(curl -s $API/uom "${H[@]}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')

curl -s -X POST $API/periods "${H[@]}" \
  -d "$(python3 -c 'from datetime import datetime, timezone; d = datetime.now(timezone.utc).date(); print(f"{{\"year\":{d.year},\"month\":{d.month}}}")')" > /dev/null
for row in 1000:Cash:asset 1100:"Accounts Receivable":asset 1300:Inventory:asset \
           4000:Revenue:revenue 5000:COGS:expense; do
  IFS=: read -r code name type <<< "$row"
  curl -s -X POST $API/accounts "${H[@]}" -d "{\"code\":\"$code\",\"name\":\"$name\",\"type\":\"$type\"}" > /dev/null
done

CUSTOMER_ID=$(curl -s -X POST $API/customers "${H[@]}" \
  -d '{"code":"CUST-001","name":"Test Customer","currency_code":"TWD","credit_limit":"50000"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

PRODUCT_ID=$(curl -s -X POST $API/products "${H[@]}" \
  -d "{\"sku\":\"WIDGET-1\",\"name\":\"Widget\",\"uom_id\":\"$UOM_ID\",\"list_price\":\"100\",\"standard_cost\":\"30\"}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X POST $API/inventory/adjustments "${H[@]}" \
  -d "{\"product_id\":\"$PRODUCT_ID\",\"qty_delta\":\"10\",\"reason\":\"initial stock\"}" > /dev/null

# --- the actual O2C line ---

ORDER_ID=$(curl -s -X POST $API/sales-orders "${H[@]}" \
  -d "{\"customer_id\":\"$CUSTOMER_ID\",\"lines\":[{\"product_id\":\"$PRODUCT_ID\",\"qty\":\"2\",\"unit_price\":\"100\"}]}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X POST $API/sales-orders/$ORDER_ID/confirm "${H[@]}" > /dev/null
curl -s -X POST $API/sales-orders/$ORDER_ID/ship "${H[@]}"
# {"...","status":"shipped","total":"200.000000",...}  — posts Dr 5000 COGS 60 / Cr 1300 Inventory 60

INVOICE_ID=$(curl -s -X POST $API/receivables/invoices "${H[@]}" -d "{\"order_id\":\"$ORDER_ID\"}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
# posts Dr 1100 AR 200 / Cr 4000 Revenue 200

PAYMENT_ID=$(curl -s -X POST $API/receivables/payments "${H[@]}" \
  -d '{"customer_id":"'"$CUSTOMER_ID"'","external_ref":"PAY-001","amount":"200"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
# posts Dr 1000 Cash 200 / Cr 1100 AR 200

curl -s -X POST $API/receivables/payments/$PAYMENT_ID/allocations "${H[@]}" \
  -d "{\"request_ref\":\"ALLOC-001\",\"allocations\":[{\"invoice_id\":\"$INVOICE_ID\",\"amount\":\"200\"}]}" \
  > /dev/null
# subledger-only bookkeeping (ADR-008 Decision 2) — posts nothing

curl -s $API/reports/trial-balance "${H[@]}"
```

```json
[
  {"account_id":"90a4baa0-...","account_code":"1000","account_name":"Cash","account_type":"ASSET","total_debit":"200.000000","total_credit":"0.000000"},
  {"account_id":"c5cf3413-...","account_code":"1100","account_name":"Accounts Receivable","account_type":"ASSET","total_debit":"200.000000","total_credit":"200.000000"},
  {"account_id":"cee6f514-...","account_code":"1300","account_name":"Inventory","account_type":"ASSET","total_debit":"0.000000","total_credit":"60.000000"},
  {"account_id":"27ae2975-...","account_code":"4000","account_name":"Revenue","account_type":"REVENUE","total_debit":"0.000000","total_credit":"200.000000"},
  {"account_id":"41e3480d-...","account_code":"5000","account_name":"COGS","account_type":"EXPENSE","total_debit":"60.000000","total_credit":"0.000000"}
]
```

Σdebit = Σcredit = 460 — the double-entry invariant every posting in this
project holds, proved for many Hypothesis-generated legal O2C sequences
(not just this one) by `tests/e2e/test_property_o2c_balances.py`.

## Testing

```bash
uv sync --group dev
uv run pytest -v
```

Tests run against **real PostgreSQL, never SQLite/mocks**. `tests/conftest.py`
picks the backend automatically: `testcontainers.postgres.PostgresContainer`
(a throwaway `postgres:16-alpine` container) if Docker is reachable —
this is what CI and most contributor machines use — otherwise an
embedded [`pgserver`](https://pypi.org/project/pgserver/) binary, still
real Postgres, just without a container runtime. Either path runs
`alembic upgrade head` against the ephemeral database first
(`tests/test_migrations.py` also asserts the resulting schema
explicitly), then truncates tenant-scoped tables between tests while
keeping seeded reference data (currencies/UoM) for the whole session.

Beyond ordinary CRUD/integration tests per module:

- **Cross-company isolation** (`tests/*/test_cross_company_isolation.py`):
  for every tenant-scoped endpoint, company A creates a resource and
  company B is proven unable to read/update/delete it (404) or see it in
  a list, plus a DB-layer test that the ORM filter itself fail-closes
  (raises) when no company context is bound.
- **Full O2C & P2P end-to-end** (`tests/e2e/test_o2c_end_to_end.py`, `tests/e2e/test_p2p_end_to_end.py`):
  confirm → ship/receive → invoice/bill → pay → allocate against a real Postgres, with
  the exact ledger delta asserted at every single step (not just a final
  "it balances" check — a step posting the right amount to the wrong
  account, or vice versa, fails loudly).
- **Property-based invariants**
  (`tests/ledger/test_property_trial_balance.py`,
  `tests/e2e/test_property_o2c_balances.py`,
  `tests/e2e/test_property_p2p_balances.py`): Hypothesis-generated random
  (but always-legal, bounded-length) operation sequences, asserting the
  trial balance balances, the AR ↔ ledger `1100`, AP ↔ ledger `2000`,
  and unbilled GR/IR ↔ ledger `2110` control-account tie-outs hold, and
  `on_hand` matches exact stock movements across arbitrary operation interleavings.
- **Idempotent CLIs** (`tests/e2e/test_seed_idempotent.py`): `seed_demo`
  run twice against a real DB produces unchanged row counts, stock, and
  balances.

## Design Decisions

Every non-trivial decision below is written up as a full ADR under
[`docs/adr/`](docs/adr/README.md); ADR-003 through ADR-008 each passed a
real `codex` CLI architecture-consensus review *before* implementation
(not a self-review — see each ADR's "Consensus Revisions" section for
the finding-by-finding record). This section is a map, not a
substitute — follow the links for the actual reasoning.

| Topic | ADR |
|---|---|
| Modular monolith, not microservices | [ADR-001](docs/adr/ADR-001-modular-monolith.md) |
| Append-only fact tables + rebuildable summaries | [ADR-002](docs/adr/ADR-002-append-only-ledgers.md) |
| Posting engine (events → balanced journal entries) | [ADR-003](docs/adr/ADR-003-posting-engine.md) |
| Event bus | [ADR-004](docs/adr/ADR-004-event-bus.md) |
| Ledger/journal design | [ADR-005](docs/adr/ADR-005-ledger-journal-design.md) |
| Sales module, hook registry | [ADR-006](docs/adr/ADR-006-sales-and-hook-registry.md) |
| Inventory, shipping | [ADR-007](docs/adr/ADR-007-inventory-and-shipping.md) |
| Receivables — invoicing, payments, AR aging | [ADR-008](docs/adr/ADR-008-receivables.md) |
| `platform.permissions` — identity, RBAC, and the authorization port | [ADR-009](docs/adr/ADR-009-platform-permissions.md) |
| `platform.plugins` — plugin loader, tenant enablement governance, and public-surface isolation | [ADR-010](docs/adr/ADR-010-platform-plugins.md) |
| `platform.customfields` — tenant-governed custom field engine, strong type normalization, and public port isolation | [ADR-011](docs/adr/ADR-011-platform-customfields.md) |
| `platform.workflow` — state machines, multi-step approvals, SoD, and transition gating | [ADR-012](docs/adr/ADR-012-platform-workflow.md) |
| `platform.integration` — webhooks, outbox worker, batch import/export, and SSRF defense | [ADR-013](docs/adr/ADR-013-platform-integration.md) |
| Phase 3 Suites blueprint (P2P / GR/IR / Costing / MRP roadmap) | [Phase 3 Overview](docs/adr/PHASE3-suites-architecture-overview.md) |
| Purchase & Supplier Masterdata (POs, receiving, GR/IR accrual) | [ADR-014](docs/adr/ADR-014-purchase-and-supplier-masterdata.md) |
| Payables — vendor bills, GR/IR clearing, outgoing payments, AP aging | [ADR-015](docs/adr/ADR-015-payables.md) |
| Costing — moving weighted average subledger, landed cost, PPV & revaluation | [ADR-016](docs/adr/ADR-016-costing.md) |
| MRP — multi-level BOM, work orders, `1310` WIP subledger & net requirements | [ADR-017](docs/adr/ADR-017-mrp.md) |
| Pre-Phase 4 Staging Security Hardening (VULN-06 encryption, PostgreSQL RLS, sessions, CORS/secret scan) | [ADR-018](docs/adr/ADR-018-staging-security-hardening.md) |
| Phase 4 Taiwan Localization (`tw_einvoice` MIG 4.0, `tw_tax` 401/81B/`1260`–`2204`, `tw_reports` EAS/T-IFRS) | [ADR-019](docs/adr/ADR-019-phase4-taiwan-localization.md) |
| Phase 5A Immutable Audit Trail (`platform.audit`, hybrid ORM/Core capture, Compare-Then-Redact, SHA-256 `record_hash`) | [ADR-020](docs/adr/ADR-020-platform-audit.md) |
| Phase 5B Multi-Currency FX Settlement & Revaluation (`app.core.fx`, dual-currency ledger, GR/IR & AR/AP realized FX `7130`/`7530`, auto-reversing revaluation `7135`/`7535`) | [ADR-021](docs/adr/ADR-021-multicurrency-fx-settlement-and-revaluation.md) |
| Phase 5C Internationalization (`app.core.i18n`, `platform.i18n`, `en`/`zh-TW` catalog, transparent read localization, `58` RLS tables & `176` routes) | [ADR-022](docs/adr/ADR-022-platform-i18n.md) |

A few cross-cutting decisions that don't have their own numbered ADR but
matter to anyone reading the code:

**Multi-tenancy.** `app/core/tenancy.py` holds the active company id in a
`contextvars.ContextVar`, bound per-request by `AuthenticationMiddleware`
(`app/main.py`) from the authenticated bearer session (ADR-009). `app/core/db.py`
registers a SQLAlchemy `do_orm_execute` hook that injects
`with_loader_criteria` filtering to the active company for every ORM
**`SELECT`** touching a tenant-scoped table (it returns immediately for
any non-`SELECT` statement — writes are a separate mechanism, below), and
**raises if no context is bound** rather than silently returning zero or
all rows — fail-closed, not fail-open. This is why cross-company
`GET`/`PATCH`/`DELETE` by id resolve to `404`: every service function
that mutates a row by id fetches it first via exactly this
hook-filtered `SELECT` (e.g. `receivables.service.get_invoice`), so the
row is invisible before any write is even attempted — "belongs to
another company" and "doesn't exist" are indistinguishable by design.
Writes themselves are protected at both the application and database layers:
every `INSERT` stamps `company_id` from `require_current_company_id()`, never
from client input (`*Create` schemas have no `company_id` field at all), AND
PostgreSQL forced Row-Level Security (`tenant_isolation_policy` under `mini_erp_app`,
`NOBYPASSRLS`) enforces `company_id = current_setting('app.current_company_id')`
on all **58** single-tenant tables (`ADR-018`–`ADR-022`). Access is guarded by
`platform.permissions` bearer sessions and granular permission enforcement.

**Money & Multi-Currency FX (`ADR-021`).** Every monetary column is `NUMERIC(20, 6)`; `exchange_rates.rate` is `NUMERIC(20, 10)` with a `rate_date` (direct-pair fail-closed lookup in `app/core/fx.py` — no automatic `1 / rate` inversion). As of Phase 5B (`ADR-021`), `companies.functional_currency_code` and partner/transaction currencies are unlocked for any active currency in `currencies` (default `TWD`), locking partner `currency_code` (`409`) once transactions exist; Taiwan statutory plugins (`tw_einvoice`, `tw_tax`) remain fail-closed to `TWD`. Realized FX on GR/IR clearing and AR/AP allocations posts to `7130`/`7530` with final-tranche exact exhaustion (`allocate_functional_amount()`), while `app/modules/ledger/revaluation.py` runs period-end monetary-item revaluation (`7135`/`7535`, `fx_revaluation_runs` / `fx_revaluation_lines`) with default `auto_reverse=True` on day 1 of the next open period. Every money field across every module is round-half-even at the Pydantic schema layer, not left to implicit DB coercion: journal line amounts (`ledger.schemas`), receivables/payables payment/allocation amounts, `Customer.credit_limit`, `Product.list_price`/`standard_cost`, and `SalesOrderLineCreate.unit_price`. Zero is always a legal value for `credit_limit`/price/cost fields, unlike payment/allocation amounts where zero is rejected (`_round_and_reject_zero`).

**Ledger.** Double-entry, dual-currency lines, a `DEFERRED CONSTRAINT
TRIGGER` that rejects an unbalanced entry at commit, immutability via
`BEFORE UPDATE OR DELETE` triggers (corrections are reversal-only), and
gapless entry numbering under row-level locking. The trial balance is
always computed on the fly from `journal_lines` — there is no
maintained balance column on `accounts` (see ADR-002 for why that's a
deliberate per-domain choice, not an inconsistency with
`stock_summary`/`invoices.settled_amount`, which *are* maintained).

**Event bus.** `app/core/events.py` is synchronous and in-process:
`publish()` validates the payload against a registered schema, writes one
row to `outbox` in the caller's own transaction, then calls every
subscribed handler inline — a handler exception aborts the whole
transaction. Not every registered event has a subscriber:
`sales.order_confirmed`, `purchase.order_confirmed`, and `mrp.work_order_confirmed` are registered (so `publish()`/replay still
validate their schemas and write an outbox row) without side-effecting subscribers
(ADR-006 Decision 4, ADR-014 Decision 4, ADR-017 Decision 2) — nothing reacts to "confirmed" on its own.
`app/modules/ledger/posting.py` subscribes to `sales.goods_shipped`, `purchase.goods_received`,
all four `receivables.*` events plus `receivables.fx_realized_posted`, all four `payables.*` events plus `payables.fx_realized_posted`, `costing.*` adjustment events, and `mrp.{material_issued,material_returned,production_received}` events, turning each into a balanced journal
entry via a declarative rules table. Control accounts (`1100` AR, `1310` Work in Process, `2000` AP, `2110` Accrued Purchases)
reject manual entries and manual reversals so subledger tie-outs hold by construction.
`app/modules/inventory/service.py` and `app/modules/costing/service.py` ALSO
subscribe to `sales.goods_shipped`, `purchase.goods_received`, and `mrp.*` events to move stock and track MWA valuation — for physical-goods and shop-floor events,
**subscription order is normative, not incidental** (ADR-007 Decision 1, ADR-014 Decision 4, ADR-016 Decision 1, ADR-017 Decision 2):
inventory's movement handler runs FIRST, costing's MWA subledger handler runs SECOND, and ledger's posting handler runs LAST (`Dr 5000 COGS / Cr 1300 Inventory`
on ship; `Dr 1300 Inventory / Cr 2110 Accrued Purchases` on receive; `1300 Inventory` <-> `1310 Work in Process` on MRP issue/return/receipt),
"move the goods, update valuation, then account for them". All three still run inside the same
transaction as
the publish, so any order commits or rolls back atomically together;
the ordering only affects which handler's exception is attributed as the
failure reason on a bad `ship` or `receive`. `app.cli.replay_outbox` re-dispatches any
`outbox` row still `dispatched_at IS NULL` directly to its handler(s).

**Plugins.** In-process, no sandbox — same trust model as Odoo (see
`SECURITY.md`): a plugin is code an administrator chose to install, not
untrusted third-party input. Plugins declare a `PluginManifest` (`app/core/plugins.py`,
including declarative `permissions` and HTTP `routers` per `ADR-019`)
and are dynamically sorted and bootstrapped via a deterministic Kahn topological
loader (`app/platform/plugins/loader.py`). Tenant enablement and JSONB configuration
(e.g., `credit_limit.grace_amount`, `tw_tax`, `tw_einvoice`, `tw_reports`) are governed per-company in `company_plugins`
via `/api/v1/plugins` (and `app/cli/manage_plugins.py`), enforced during business
transactions by `PluginRuntimeGate` and on plugin HTTP routes by `RequirePluginEnabled`
(`app/core/plugin_routing.py`). Import-linter strictly isolates plugins to public
module `service` and `schemas` layers, forbidding direct imports of internal ORM models
or routers (ADR-010).

**Custom fields.** All 15 primary tenant-scoped transactional entities (`Customer`, `Supplier`,
`Product`, `Account`, `AccountingPeriod`, `JournalEntry`, `SalesOrder`, `PurchaseOrder`, `Invoice`,
`Payment`, `VendorBill`, `VendorPayment`, `CostAdjustment`, `Bom`, `WorkOrder`) carry a `custom_data JSONB` column governed per-company in
`custom_field_definitions` via `/api/v1/custom-fields` and
`app/cli/manage_custom_fields.py` (ADR-011). Field definition mutations serialize
via `lock_company_unchecked` (`SELECT ... FOR UPDATE`). Business modules validate and
normalize `custom_data` on create and update through the lightweight core port
(`app/core/customfields.py`) without importing `app.platform.customfields`:
unknown keys fail closed (`422`), `DECIMAL` fields are Banker's Rounded
(`ROUND_HALF_EVEN`) to `NUMERIC(20, 6)`, and automated rule-driven journal
postings bypass manual-entry custom-field requirements.

**Workflows and approvals.** Critical business transitions (12 transitions across 9 entity types: `sales_order.confirm`,
`sales_order.cancel`, `purchase_order.confirm`, `purchase_order.cancel`, `work_order.confirm`, `work_order.cancel`,
`invoice.void`, `payment.void`, `vendor_bill.void`, `vendor_payment.void`, `cost_adjustment.void`, and `journal_entry.reverse`)
are guarded by tenant-scoped workflow definitions (`app/platform/workflow/`) via
the lightweight core port (`app/core/workflow.py`, ADR-012). Approval definitions
configure sequential steps with minimum amount thresholds (`min_amount`),
specific required permissions, and strict Separation of Duties (`allow_self_approval=False`
by default — requesters cannot approve their own requests). A server-side authoritative
target resolver calculates exact financial impact using SQLAlchemy Core queries scoped
strictly to `company_id`, rejecting client-supplied spoofed amounts. Business
transitions execute the approval check inside the caller's active database
transaction (`verify_workflow_approval`), locking the approved instance
(`SELECT ... FOR UPDATE`), asserting matched target and threshold state, and marking
it `consumed` atomically to prevent double-spending or replay attacks. Admin operations
are exposed via `/api/v1/workflows` and `app/cli/manage_workflows.py`.

**External integrations & batch exchange.** Outbound webhook subscriptions (`app/platform/integration/`) deliver committed `outbox` events through a standalone PostgreSQL `SKIP LOCKED` outbox worker (`app/cli/run_outbox_worker.py`), protected by scheme/port allowlists, IP-pinned TCP connections against DNS rebinding (`_PinnedIPNetworkBackend`), bounded raw response streams, `asyncio.timeout` guards, and HMAC-SHA256 `X-Webhook-Signature: t=...,v1=...` signatures with dual-secret rotation overlap (`ADR-013`). Synchronous CSV/JSON master-data imports and business-entity exports execute through the Core integration port (`app/core/integration.py`) with custom-field validation, literal text preservation, and hardened export CSV formula-injection neutralization, managed via `/api/v1/integrations` and `app/cli/manage_integrations.py`.

**Immutable audit trail.** The 6th platform module (`app/platform/audit/`, `ADR-020`) pairs automatic SQLAlchemy `Session.before_flush` capture across all **45** audited `TenantScopedMixin` tables with explicit Core Port (`app/core/audit.py`) events for `costing.sync_standard_cost`, authentication lifecycle (`AUTH_{LOGIN,SWITCH_COMPANY,ROTATE_SESSION,LOGOUT,LOGOUT_ALL,UPDATE_LOCALE}`), and `BATCH_EXPORT`. All writes run atomically inside the caller's transaction, Compare-Then-Redact secrets (`"[REDACTED]"`), compute lock-free canonical SHA-256 `record_hash` digests, and write to `audit_logs` protected by PostgreSQL forced RLS (**58** tables total), `SELECT`/`INSERT`-only `mini_erp_app` privileges, and `BEFORE UPDATE OR DELETE` trigger `trg_audit_logs_immutable`. Read-only query/export APIs (`/api/v1/audit/logs*`, `platform.audit.read`), `BatchEntityType.AUDIT_LOG` export support, and `app/cli/manage_audit.py` (`verify-integrity`, `export-archive`) complete enterprise auditability.

**Internationalization (`platform.i18n`, `ADR-022`).** The 7th platform module (`app/platform/i18n/`) builds on the zero-dependency `app/core/i18n.py` and `app/core/i18n_catalog.py` (`en` / `zh-TW` with 100% key parity). Requests negotiate locale via `?lang=` > `Accept-Language` (bounded RFC 9110 `q`-value parser) > `users.preferred_locale` (`PATCH /auth/me/locale`) > `companies.default_locale` > `MINI_ERP_DEFAULT_LOCALE` (`en`), emit `Content-Language` and `Vary: Accept-Language, X-Raw-Names` (with CORS `expose_headers=["Content-Language"]`), and return backward-compatible `{"detail", "error_code"}` error envelopes. Tenant-scoped display translations live in forced-RLS, audited `entity_translations` (`customer`/`supplier`/`product`/`account` `name`, `custom_field_definition` `label`, `bom` `notes`), verified against active-company ownership (`404`), control-character sanitized (`422`), and purged transactionally on masterdata hard deletes; shared `uom`/`currency` names live in `global_translations` (public read, CLI-only write via `app/cli/manage_i18n.py`). GET endpoints across `masterdata`, `customfields`, `mrp` BOMs, and `tw_reports` apply batched translations to Pydantic DTO copies only (never mutating ORM instances), with `X-Raw-Names: true` bypass. System totals at `ADR-022`: **58** forced-RLS tables, **45** audited ORM tables, **107** permissions, **16/16** `import-linter` contracts, **18** batch export entities, and **176** `APIRoute`s (`7 Public / 5 Authenticated / 164 RequiresPermission`).

## Project layout

```
app/
├── core/            # settings, crypto (VULN-06 MultiFernet), fx (ADR-021), i18n/i18n_catalog (ADR-022),
│                     # async DB session + RLS hooks, tenancy context/filter, event bus, hook registry, platform ports, exceptions
├── modules/
│   ├── masterdata/   # companies, customers, suppliers, products, UoM, accounts, currencies, FX resolve
│   ├── ledger/       # journal entries, accounting periods, trial balance, posting engine, FX revaluation (ADR-021)
│   ├── sales/        # orders: draft → confirmed → shipped, hook registry consumer
│   ├── purchase/     # ADR-014 purchase orders: draft → confirmed → received, GR/IR event publisher
│   ├── inventory/    # stock_moves (append-only) + stock_summary, goods_shipped/received & mrp.* subscribers
│   ├── costing/      # ADR-016 MWA cost subledger, landed cost, PPV & revaluation adjustments
│   ├── mrp/          # ADR-017 multi-level BOM, work orders, 1310 WIP subledger & MRP net requirements
│   ├── receivables/  # invoices, payments, allocations, realized FX, AR aging
│   └── payables/     # ADR-015 vendor bills, outgoing payments, allocations, realized FX, AP aging
├── platform/
│   ├── permissions/  # ADR-009 RBAC models, auth/session/locale service, /auth router
│   ├── plugins/      # ADR-010 topological loader, company_plugins service, /api/v1/plugins router
│   ├── customfields/ # ADR-011 custom_field_definitions service, runtime validator, /api/v1/custom-fields router
│   ├── workflow/     # ADR-012 workflow definitions/instances service, runtime approval gate, /api/v1/workflows router
│   ├── integration/  # ADR-013 webhooks, outbox worker, batch engine, /api/v1/integrations router
│   ├── audit/        # ADR-020 immutable audit_logs, ORM/Core capture, Compare-Then-Redact, /api/v1/audit router
│   └── i18n/         # ADR-022 entity/global translations, catalog API, /api/v1/i18n router
├── plugins/          # credit_limit.py + Phase 4 Taiwan localization (tw_common, tw_einvoice, tw_tax, tw_reports)
├── cli/              # bootstrap_admin, manage_companies, manage_reference_data, manage_i18n, manage_plugins, manage_custom_fields, manage_workflows, manage_integrations, manage_audit, manage_sessions, run_outbox_worker, seed_demo, demo_o2c, demo_platform, demo_suites, demo_taiwan, replay_outbox, rebuild_ar_balances, rebuild_ap_balances, rebuild_stock_summary, rebuild_cost_summaries, rebuild_mrp_balances
└── main.py           # FastAPI app, outermost CORS + AuthenticationMiddleware, runtime security checks, route classification, exception handlers, router mounting
alembic/               # async migrations; single source of truth is app.core.settings
scripts/               # secret_scan.py (ADR-018), d5_security_gate.py
docs/
├── adr/               # architecture decision records, incl. WEEK7-phase1-hardening-brief.md
│                       # (see the Design Decisions table above)
├── open-erp-master-plan.md
└── mini-erp-architecture.md
tests/
├── conftest.py        # real-Postgres fixtures (testcontainers, or pgserver fallback)
├── e2e/                # full O2C flow, property-based invariants, idempotent-seed tests
└── <module>/           # CRUD + cross-company isolation integration tests, one dir per module
```

## Engineering quality gates (CI)

`ruff check` (lint) → `ruff format --check` → `mypy` → `import-linter`
(16/16 module independence & platform boundary contracts — business modules may not import each
other's `models`/`service`, core may not import business modules or
plugins) → `secret-scan` (`scripts/secret_scan.py --git-history` in CI / `make secret-scan`; working-tree `scripts/secret_scan.py` in `make check`) → `pytest`
against a real Postgres service container. See
`.github/workflows/ci.yml`.

## License

Apache-2.0 (see `LICENSE`) — chosen for enterprise adoption friendliness.
