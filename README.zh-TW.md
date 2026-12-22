# mini-erp

[English](README.md) | 繁體中文

![coverage](https://raw.githubusercontent.com/Pushplayhero/mini-ERP/badges/coverage.svg)

> 不是「功能更多的鼎新」——而是讓台灣中小企業能夠自架、能用寫 plugin
> 取代購買顧問工時來客製、而且真正能信任自己資料的鼎新。開源、
> API-first、可用 plugin 擴充的 ERP 核心。

**目前這個 repo 的狀態 = Phase 1（「Kernel」）+ Phase 2 Platform + Phase 3 Suites + Pre-Phase 4 安全加固（`ADR-018`）+ Phase 4 台灣本地化（`ADR-019`）+ Phase 5A 不可變稽核軌跡（`ADR-020`）+ Phase 5B 多幣別實質結算與期末匯兌重估（`ADR-021`）+ Phase 5C 國際化與多語系平台（`ADR-022`）。** 九個業務模組
——masterdata（含客戶與供應商）、ledger、sales、purchase、inventory + 出貨/收貨、costing（MWA 移動加權平均成本／附帶成本／PPV／重估）、mrp（多階 BOM／工單／`1310` 在製品／拓撲淨需求）、receivables、payables——
在一個真正的複式簿記過帳引擎（posting engine）之上，實作了完整的
order-to-cash（O2C）、procure-to-pay（P2P，採購單 → GR/IR 驗收 → 應付帳單 → 付款／沖款／帳齡）與製造（BOM → 工單領料／退料／完工入庫 → `1310` WIP → MWA 成品成本資本化）全線流程；每一個模組都有對應的
[架構決策紀錄（ADR）](docs/adr/README.md)——ADR-003 到 ADR-008 在實作
之前都經過真正的 `codex` CLI 共識審查（consensus review），ADR-001/
ADR-002 記錄的則是 Week 1-2 就已經拍板並上線的決策（兩者的差別見下方
「設計決策」段落）。更長期的規劃（Platform → Suites →
台灣本地化）見 `docs/open-erp-master-plan.md`，這個 Phase 所實作的原始
kernel 藍圖見 `docs/mini-erp-architecture.md`。

## Non-Goals（刻意不做的事）

目前核心的範疇外：不受信任插件沙箱化（plugin 為管理者安裝的受信任 in-process 程式碼，master-plan §10.3 / ADR-010）、任意 BPMN 流程圖腳本或外部表單引擎（`platform.workflow` 依據 ADR-012 提供確定性、租戶隔離、基於金額門檻與嚴格職能分工 SoD 的關鍵業務交易審批閘門，而非任意 BPMN 流程腳本或視覺化表單設計器）、明細/事實表層級的自訂欄位
（`platform.customfields` 已透過中央欄位定義表 `custom_field_definitions`、`/api/v1/custom-fields` 與 `app/cli/manage_custom_fields.py` 治理 15 大主要租戶業務實體——客戶、供應商、商品、科目、銷售訂單、採購單、應收發票、應收付款、應付帳單、應付付款、成本調整單、BOM、工單、傳票、會計期間——的 `custom_data JSONB` 欄位，見 ADR-011；但訂單明細、傳票明細、庫存異動等明細表尚未開放，也沒有前端管理 UI）、以及任何前端（這是一個純 API 的 kernel
——現階段 `/docs` 就是互動式的 client）。台灣本地化（電子發票 `tw_einvoice`、營業稅 `tw_tax`、法定報表 `tw_reports`）以可選用內建外掛（預設關閉 `default_enabled=False`）方式實作於 `app/plugins/`。

## 技術棧

Python 3.12 · FastAPI · SQLAlchemy 2.0（async, asyncpg）· Pydantic v2 ·
PostgreSQL 16（嚴格型別、DB 層約束）· Alembic · pytest + pytest-asyncio +
testcontainers-postgres。在 Linux 與 Windows 上均經過測試。

## 開發

需要 Python 3.12 與 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync --all-extras
cp .env.example .env

export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "請輸入初始管理員密碼: " BOOTSTRAP_ADMIN_PASSWORD && echo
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

`make bootstrap` 是首次安裝時用來建立初始管理員帳號與租戶公司的指令。
`make seed` 灌入展示資料集（支援冪等重複執行）。`make demo` 透過 live REST API 執行完整的 O2C 訂單生命週期走訪，`make demo-platform` 展示 Phase 2 平台治理功能（外掛動態切換、自訂欄位動態驗證與多級 SoD 審批工作流），`make demo-suites` 則走訪 Phase 3 完整商業套件閉環（採購與應付沖銷 -> Landed Cost 與 MWA 成本結算 -> 多階 BOM 環路防護／MRP 淨需求／工單 `1310` WIP 結轉 -> 銷售出貨與試算表平衡），`make demo-taiwan` 則走訪 Phase 4 台灣本地化（外掛租戶隔離閘道、`MOCK_VAC` 加密閘道、MIG 4.0 `F0401`/`G0401` 電子發票、`1260`/`2204` 稅額自動重分類、401 留抵結轉與 81-byte BLTXT 匯出、以及 EAS/T-IFRS BOM CSV 報表）。另可參閱 [CHANGELOG.md](CHANGELOG.md)、[`v0.2.0-platform` 發布說明](docs/releases/v0.2.0-platform.md)、[`v0.3.0-suites` 發布說明](docs/releases/v0.3.0-suites.md) 與 [`v0.4.0-taiwan` 發布說明](docs/releases/v0.4.0-taiwan.md)。

`make test` 會針對短暫的 PostgreSQL 容器執行完整的測試套件。
Docker-compose 流程（`make up` + `make bootstrap` + `make seed` + `make demo`）是端到端測試的參考工作流程。

## 快速開始

### Docker Compose

```bash
cp .env.example .env

export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "請輸入初始管理員密碼: " BOOTSTRAP_ADMIN_PASSWORD && echo
export BOOTSTRAP_ADMIN_PASSWORD
export BOOTSTRAP_COMPANY_CODE=MAIN
export BOOTSTRAP_COMPANY_NAME='Main Company'

make up
make bootstrap
make seed
make demo
```

`make bootstrap` 會建立初始管理員帳號與公司（僅限首次安裝）。`make seed` 則支援冪等灌入展示資料。

`make demo` 的輸出長這樣（下方「實際試試看」有同一條流程改用原生
`curl` 跑的版本）：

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

其他 Makefile 指令：`make down`（停止）、`make clean`（停止並清掉
volume）、`make test`（在你自己的環境裡跑 `pytest`）、`make secret-scan`
（`scripts/secret_scan.py --git-history`）、`make check`
（跟 CI 跑的完全一樣的 `ruff check` → `ruff format --check` → `mypy`
→ `lint-imports` → `secret-scan` → `pytest` 那串流程）。

### 直接在本機跑（不用 Docker）

先準備一個 PostgreSQL，並明確設定應用程式環境：

```bash
uv sync --group dev
cp .env.example .env

export DATABASE_URL='postgresql+asyncpg://mini_erp:mini_erp@localhost:5432/mini_erp'
export APP_ENVIRONMENT=development
export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "請輸入初始管理員密碼: " BOOTSTRAP_ADMIN_PASSWORD && echo
export BOOTSTRAP_ADMIN_PASSWORD
export BOOTSTRAP_COMPANY_CODE=MAIN
export BOOTSTRAP_COMPANY_NAME='Main Company'

uv run alembic upgrade head
```

在終端機 1 啟動 API：

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

在終端機 2 執行 CLI：

```bash
uv run python -m app.cli.bootstrap_admin
uv run python -m app.cli.seed_demo
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_o2c
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_platform
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_suites
DEMO_BASE_URL=http://127.0.0.1:8000 uv run python -m app.cli.demo_taiwan
```

`seed_demo` 直接連接 PostgreSQL；`demo_o2c`、`demo_platform`、`demo_suites` 與 `demo_taiwan` 皆是 HTTP client，
因此必須先有正在執行的 uvicorn server。

## 架構

```mermaid
graph TB
    Client["curl / API client"]

    subgraph App["mini-erp — 單一 FastAPI process（modular monolith, ADR-001）"]
        MW["AuthenticationMiddleware<br/>驗證 Bearer Token & 綁定 Session Context"]

        subgraph Modules["業務模組 — 互相獨立，不跨模組 import（CI 強制檢查）"]
            MD["masterdata<br/>公司 · 客戶 · 供應商 · 商品 · UoM · 科目"]
            SA["sales<br/>訂單：draft → confirmed → shipped"]
            PU["purchase<br/>採購單：draft → confirmed → received"]
            IN["inventory<br/>append-only stock_moves + stock_summary"]
            CO["costing<br/>MWA 成本子帳 · 附帶成本 · PPV · 重估"]
            MR["mrp<br/>多階 BOM · 工單 · 1310 WIP · 淨需求規劃"]
            RE["receivables<br/>應收發票 · 收款 · AR 帳齡"]
            AP["payables<br/>應付帳單 · 付款 · AP 帳齡"]
        end

        PL["plugins<br/>credit_limit 與業務驗證 hook（ADR-006, ADR-010）"]
        EB["event bus<br/>app/core/events.py（ADR-004）"]
        LE["ledger<br/>過帳引擎 + 試算表（ADR-003, ADR-005）"]
    end

    PG[("PostgreSQL 16<br/>append-only 事實表，ADR-002")]

    Client -->|"HTTP + Authorization: Bearer <token>"| MW
    MW --> MD & SA & PU & IN & CO & MR & RE & AP
    SA -->|"sales.order.validate_confirm hook"| PL
    PU -->|"purchase.order.validate_confirm hook"| PL
    MR -->|"mrp.work_order.validate_confirm hook"| PL
    SA -->|"發布事件：order_confirmed、goods_shipped"| EB
    PU -->|"發布事件：order_confirmed、goods_received"| EB
    CO -->|"發布事件：landed_cost / ppv / revaluation"| EB
    MR -->|"發布事件：wo_confirmed、material_*、production_received"| EB
    RE -->|"發布事件：invoice_issued/voided、payment_received/voided"| EB
    AP -->|"發布事件：bill_issued/voided、payment_issued/voided"| EB
    EB -->|"goods_shipped / goods_received / mrp.*（第一個執行）：異動庫存"| IN
    EB -->|"goods_shipped / goods_received / mrp.*（第二個執行）：更新 MWA 成本子帳"| CO
    EB -->|"最終執行 + costing / receivables / payables 事件：過平衡傳票"| LE
    MD & SA & PU & IN & CO & MR & RE & AP & LE --> PG
```

每一個進入*租戶範圍（tenant-scoped）*操作的箭頭，在任何查詢真正執行
之前都會先經過當前 Session Context 的租戶與權限過濾（見下方「多租戶」）——
唯一的例外是幣別/UoM 這類參考資料（全域共用、不屬於任何一家公司；見
下方的 `curl` 實作流程）。`sales` 也會發布 `order_confirmed`，但目前
完全沒有訂閱者（ADR-006 Decision 4）——之所以還是要註冊，是為了讓
`publish()`/replay 依然能驗證它的 schema、依然會產生一筆 outbox
紀錄，但「confirmed」這件事本身目前不會觸發任何反應；真正的
ledger/inventory 反應發生在下游的 `ship` 動作。`goods_shipped`
比較特別：event bus 會在**同一個交易**內把它分派給**三個**訂閱者，而且
**訂閱順序是規範性的、不是隨意的**（ADR-007 Decision 1、ADR-016 Decision 1）——
`inventory`（扣庫存）先行、`costing`（更新 MWA 成本子帳）居次、`ledger.posting`
（過 Dr COGS / Cr Inventory）最後，「先搬貨、再計價、最後記帳」；不管順序為何，三者都還是會一起
commit 或一起 rollback，但順序決定了 `ship` 失敗時，是哪個 handler
的例外被歸咎為失敗原因。完整的 O2C 流程：訂單確認 → 出貨（過
COGS/Inventory、扣庫存）→ `receivables` 開發票（過 AR/Revenue）→
收款（過 Cash/AR）→ 沖款（只動明細帳，不過帳）——完整流程由
`tests/e2e/test_o2c_end_to_end.py` 端到端證實，而在 Hypothesis 產生的
（有邊界、非真正無限）合法操作序列上，則由
`tests/e2e/test_property_o2c_balances.py` 證實。

## 實際試跑：以 `curl` 走完 O2C 流程

首先啟動服務並完成初始管理員帳號與公司建立（Bootstrap）：

```bash
make up

export BOOTSTRAP_ADMIN_EMAIL=admin@example.com
read -rsp "請輸入初始管理員密碼: " BOOTSTRAP_ADMIN_PASSWORD && echo
export BOOTSTRAP_ADMIN_PASSWORD
export BOOTSTRAP_COMPANY_CODE=MAIN
export BOOTSTRAP_COMPANY_NAME='Main Company'

make bootstrap
```

接著使用 Bearer Session 認證走完完整的 O2C 流程（將 UUID 替換為實際執行產生的數值）：

```bash
BASE=http://localhost:8000
API=$BASE/api/v1

# 1. 登入取得 Bearer Session Token（ADR-009 權限認證）
# 透過 stdin 傳遞環境變數憑證，避免密碼留存於 Shell History 或 curl 程序參數。
TOKEN=$(python3 -c 'import json, os; print(json.dumps({"email": os.environ["BOOTSTRAP_ADMIN_EMAIL"], "password": os.environ["BOOTSTRAP_ADMIN_PASSWORD"]}))' \
  | curl -s -X POST "$BASE/auth/login" -H 'Content-Type: application/json' --data-binary @- \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 每個經過認證的請求均使用 Authorization: Bearer <token>（租戶資訊自動從 Session Context 解析）
H=(-H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json")

# 參考資料（貨幣、計量單位）與初始公司已在 bootstrap 階段建立。
# 查詢已建立的 UoM：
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

# --- 真正的 O2C 那條線 ---

ORDER_ID=$(curl -s -X POST $API/sales-orders "${H[@]}" \
  -d "{\"customer_id\":\"$CUSTOMER_ID\",\"lines\":[{\"product_id\":\"$PRODUCT_ID\",\"qty\":\"2\",\"unit_price\":\"100\"}]}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X POST $API/sales-orders/$ORDER_ID/confirm "${H[@]}" > /dev/null
curl -s -X POST $API/sales-orders/$ORDER_ID/ship "${H[@]}"
# {"...","status":"shipped","total":"200.000000",...}  — 過 Dr 5000 COGS 60 / Cr 1300 Inventory 60

INVOICE_ID=$(curl -s -X POST $API/receivables/invoices "${H[@]}" -d "{\"order_id\":\"$ORDER_ID\"}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
# 過 Dr 1100 AR 200 / Cr 4000 Revenue 200

PAYMENT_ID=$(curl -s -X POST $API/receivables/payments "${H[@]}" \
  -d '{"customer_id":"'"$CUSTOMER_ID"'","external_ref":"PAY-001","amount":"200"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
# 過 Dr 1000 Cash 200 / Cr 1100 AR 200

curl -s -X POST $API/receivables/payments/$PAYMENT_ID/allocations "${H[@]}" \
  -d "{\"request_ref\":\"ALLOC-001\",\"allocations\":[{\"invoice_id\":\"$INVOICE_ID\",\"amount\":\"200\"}]}" \
  > /dev/null
# 只是明細帳層級的沖款記錄（ADR-008 Decision 2）——不過任何傳票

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

Σ借方 = Σ貸方 = 460——這個 project 裡每一筆過帳都遵守的複式簿記
不變量，不只這一條流程，`tests/e2e/test_property_o2c_balances.py`
在許多 Hypothesis 產生的合法 O2C 序列上都證實了這一點。

## 測試

```bash
uv sync --group dev
uv run pytest -v
```

測試一律對著**真正的 PostgreSQL 跑，絕不用 SQLite/mock**。
`tests/conftest.py` 會自動挑後端：有 Docker 可用時用
`testcontainers.postgres.PostgresContainer`（一個用完即丟的
`postgres:16-alpine` 容器）——CI 跟大多數貢獻者的機器都是走這條路——
沒有的話就退回內嵌的 [`pgserver`](https://pypi.org/project/pgserver/)
binary，一樣是真的 Postgres，只是不需要容器執行環境。不管走哪條路，
都會先對這個暫時性的資料庫跑 `alembic upgrade head`（
`tests/test_migrations.py` 也會明確地驗證跑出來的 schema），然後在
測試之間清空租戶範圍的資料表，同一個 session 內保留已經 seed 好的
參考資料（幣別/UoM）。

除了每個模組各自的一般 CRUD/整合測試之外：

- **跨公司隔離**（`tests/*/test_cross_company_isolation.py`）：對每一個
  租戶範圍的 endpoint，證明公司 A 建立的資源，公司 B 完全讀不到/改不到
  /刪不到（回 404）、也不會出現在列表裡，再加上一個 DB 層測試，證明
  沒有綁定公司 context 時，ORM 過濾本身會 fail-closed（直接拋錯）。
- **完整 O2C 與 P2P 端到端**（`tests/e2e/test_o2c_end_to_end.py`、`tests/e2e/test_p2p_end_to_end.py`）：對著真的
  Postgres 跑一遍 confirm → ship/receive → invoice/bill → pay →
  allocate，每一步都斷言精確的傳票異動（不只是最後檢查「有平衡就好」
  ——某一步過錯金額或過錯科目都會馬上大聲失敗）。
- **Property-based 不變量**（`tests/ledger/test_property_trial_balance.py`、
  `tests/e2e/test_property_o2c_balances.py`、
  `tests/e2e/test_property_p2p_balances.py`）：用 Hypothesis 產生隨機
  （但一定合法、長度有界）的操作序列，斷言試算表一定平衡、AR ↔ ledger
  `1100`、AP ↔ ledger `2000` 以及未開發票 GR/IR ↔ ledger `2110` 控制科目對得起來、
  且庫存 `on_hand` 與實際出入庫完全吻合——不只驗證 E2E 測試走的那一條
  流程，而是驗證訂單/出貨/收貨/發票/帳單/付款許多種合法交錯順序下都成立。
- **CLI 冪等性**（`tests/e2e/test_seed_idempotent.py`）：`seed_demo`
  對著同一個真實資料庫跑兩次，列數、庫存、餘額都不會變。

## 設計決策

下面每一個非瑣碎的決策都寫成完整的 ADR，放在
[`docs/adr/`](docs/adr/README.md) 下；ADR-003 到 ADR-008 在實作*之前*
都經過真正的 `codex` CLI 架構共識審查（不是自己審自己——每份 ADR 的
「Consensus Revisions」段落都有逐項發現的完整紀錄）。這張表只是地圖、
不是替代品——真正的推理過程請點連結進去看。

| 主題 | ADR |
|---|---|
| Modular monolith，不是 microservices | [ADR-001](docs/adr/ADR-001-modular-monolith.md) |
| Append-only 事實表 + 可重建的彙總表 | [ADR-002](docs/adr/ADR-002-append-only-ledgers.md) |
| 過帳引擎（事件 → 平衡的傳票） | [ADR-003](docs/adr/ADR-003-posting-engine.md) |
| Event bus | [ADR-004](docs/adr/ADR-004-event-bus.md) |
| Ledger/傳票設計 | [ADR-005](docs/adr/ADR-005-ledger-journal-design.md) |
| Sales 模組、hook registry | [ADR-006](docs/adr/ADR-006-sales-and-hook-registry.md) |
| Inventory、出貨 | [ADR-007](docs/adr/ADR-007-inventory-and-shipping.md) |
| Receivables ——開票、收款、帳齡 | [ADR-008](docs/adr/ADR-008-receivables.md) |
| `platform.permissions` ——身分驗證、RBAC 與授權埠 | [ADR-009](docs/adr/ADR-009-platform-permissions.md) |
| `platform.plugins` ——插件載入器、租戶啟用治理與公開介面隔離 | [ADR-010](docs/adr/ADR-010-platform-plugins.md) |
| `platform.customfields` ——租戶自訂欄位治理引擎、強型別正規化與公開埠隔離 | [ADR-011](docs/adr/ADR-011-platform-customfields.md) |
| `platform.workflow` ——狀態機、多階審批、職能分工（SoD）與業務交易把關 | [ADR-012](docs/adr/ADR-012-platform-workflow.md) |
| `platform.integration` ——Webhooks、Outbox Worker、批次匯入/匯出與 SSRF 防護 | [ADR-013](docs/adr/ADR-013-platform-integration.md) |
| Phase 3 Suites 藍圖（P2P / GR/IR / Costing / MRP 路線圖） | [Phase 3 Overview](docs/adr/PHASE3-suites-architecture-overview.md) |
| 採購模組與供應商主檔（PO、驗收入庫、GR/IR 暫估入帳） | [ADR-014](docs/adr/ADR-014-purchase-and-supplier-masterdata.md) |
| Payables ——應付帳單、GR/IR 結清、供應商付款與 AP 帳齡 | [ADR-015](docs/adr/ADR-015-payables.md) |
| Costing ——移動加權平均成本子帳、附帶成本、PPV 與存貨重估 | [ADR-016](docs/adr/ADR-016-costing.md) |
| MRP ——多階 BOM、工單執行、`1310` WIP 明細帳與拓撲淨需求 | [ADR-017](docs/adr/ADR-017-mrp.md) |
| Pre-Phase 4 Staging 安全加固（VULN-06 密鑰加密、PostgreSQL RLS、Session 強化與 CORS／Secret Scan） | [ADR-018](docs/adr/ADR-018-staging-security-hardening.md) |
| Phase 4 台灣本地化（`tw_einvoice` MIG 4.0、`tw_tax` 401/81B/`1260`–`2204`、`tw_reports` EAS/T-IFRS） | [ADR-019](docs/adr/ADR-019-phase4-taiwan-localization.md) |
| Phase 5A 不可變稽核軌跡（`platform.audit`、混合 ORM/Core 擷取、Compare-Then-Redact、SHA-256 `record_hash`） | [ADR-020](docs/adr/ADR-020-platform-audit.md) |
| Phase 5B 多幣別實質結算與期末匯兌重估（`app.core.fx`、雙幣別總帳、GR/IR 與 AR/AP 已實現匯差 `7130`/`7530`、自動迴轉重估 `7135`/`7535`） | [ADR-021](docs/adr/ADR-021-multicurrency-fx-settlement-and-revaluation.md) |
| Phase 5C 國際化與多語系平台（`app.core.i18n`、`platform.i18n`、`en`/`zh-TW` 訊息目錄、透明讀取本地化、`58` RLS 表與 `176` 路由） | [ADR-022](docs/adr/ADR-022-platform-i18n.md) |

還有幾個沒有獨立編號 ADR、但看程式碼的人一定要知道的跨模組決策：

**多租戶（Multi-tenancy）。** `app/core/tenancy.py` 用一個
`contextvars.ContextVar` 保存目前生效的公司 id，由 `AuthenticationMiddleware`
（`app/main.py`）在每個 request 開始時，從通過認證的 Bearer Session Token
綁定進去（ADR-009）。`app/core/db.py` 註冊了一個 SQLAlchemy 的
`do_orm_execute` hook，對每一個碰到租戶範圍資料表的 ORM
**`SELECT`** 都會注入 `with_loader_criteria` 過濾成目前生效的公司
（對任何非 `SELECT` 的敘述會直接返回不處理——寫入是另外一套機制，見
下方），而且**沒有綁定 context 就直接拋錯**，而不是悄悄回傳零筆或
全部——這是 fail-closed，不是 fail-open。這也是為什麼跨公司的
`GET`/`PATCH`/`DELETE`（用 id 查）結果都是 `404`：每一個用 id
修改資料列的 service function，都會先透過這個被 hook 過濾過的
`SELECT` 把資料撈出來一次（例如 `receivables.service.get_invoice`），
所以在任何寫入動作被嘗試之前，那一列資料根本就是「不可見」的——
「屬於別家公司」跟「根本不存在」在設計上刻意做成無法區分。寫入則同時受應用層與資料庫層雙重保護：
每一個 `INSERT` 的 `company_id` 都是從 `require_current_company_id()` 蓋上去的，絕不會來自 client
輸入（`*Create` 這些 schema 根本沒有 `company_id` 欄位），且 PostgreSQL 強制列級安全性
（Forced RLS，`mini_erp_app` / `NOBYPASSRLS` 角色上的 `tenant_isolation_policy`）已在全系統
**58 張單租戶表**強制驗證 `company_id = current_setting('app.current_company_id')`（`ADR-018`–`ADR-022`）。
存取受 `platform.permissions` 的 Bearer Session 與精細權限檢查所保護。

**金額與多幣別匯兌（Money & Multi-Currency FX，`ADR-021`）。** 每一個金額欄位都是 `NUMERIC(20, 6)`；`exchange_rates.rate` 是 `NUMERIC(20, 10)` 並帶 `rate_date`（`app/core/fx.py` 採直接匯率 fail-closed 查詢，停用 `1 / rate` 反推）。自 Phase 5B（`ADR-021`）起已解除 `companies.functional_currency_code` 與客戶／供應商／交易幣別的 TWD-only 限制（預設仍為 `TWD`），單據發生後鎖定夥伴幣別（`409`），而台灣法規外掛（`tw_einvoice`、`tw_tax`）維持 TWD fail-closed。GR/IR 結清與 AR/AP 沖銷之已實現匯差自動過帳至 `7130`/`7530`（最後一期全額沖銷零殘差 `allocate_functional_amount()`）；期末重估（`app/modules/ledger/revaluation.py`、`fx_revaluation_runs`/`fx_revaluation_lines`）過帳至 `7135`/`7535` 並預設 `auto_reverse=True` 同交易自動產生次期首日迴轉傳票。所有金額欄位在 Pydantic schema 層皆強制採銀行家捨入法（`ROUND_HALF_EVEN`），`credit_limit`／價格／成本允許為零，收付款與沖款則嚴格拒絕零金額（`_round_and_reject_zero`）。

**Ledger（總帳）。** 複式簿記、雙幣別行項、一個
`DEFERRED CONSTRAINT TRIGGER` 在 commit 時擋下不平衡的傳票、透過
`BEFORE UPDATE OR DELETE` trigger 確保不可變（更正只能用反轉分錄）、
以及在 row-level 鎖定下的無空隙傳票編號。試算表永遠是即時從
`journal_lines` 算出來的——`accounts` 上沒有維護一個餘額欄位（見
ADR-002，說明這是刻意的、逐領域決定的取捨，跟同樣有維護欄位的
`stock_summary`/`invoices.settled_amount` 並不矛盾）。

**Event bus。** `app/core/events.py` 是同步、in-process 的：
`publish()` 會先驗證 payload 符合已註冊的 schema、在呼叫者自己的
交易內寫一列到 `outbox`，然後依序同步呼叫每一個訂閱的 handler——
任何一個 handler 拋出例外都會讓整個交易一起 rollback。不是每一個
已註冊的事件都有訂閱者：`sales.order_confirmed`、`purchase.order_confirmed` 與 `mrp.work_order_confirmed`
均有註冊（讓 `publish()`/replay 依然能驗證其 schema、依然會產生一筆 outbox 紀錄）
但刻意不綁定副作用訂閱者（ADR-006 Decision 4、ADR-014 Decision 4、ADR-017 Decision 2）——沒有任何東西會對
「confirmed」這件事本身自動記帳。`app/modules/ledger/posting.py`
訂閱了 `sales.goods_shipped`、`purchase.goods_received`、全部 4 個 `receivables.*` 事件及 `receivables.fx_realized_posted`、全部 4 個 `payables.*` 事件及 `payables.fx_realized_posted`、`costing.*` 成本調整事件與 `mrp.{material_issued,material_returned,production_received}` 事件，透過一張
宣告式規則表，把每一個都轉成一筆平衡的傳票；同時統馭科目 `1100`（AR）、`1310`（WIP）、`2000`（AP）與 `2110`（GR/IR 暫估）一律拒絕手動分錄與手動反轉，確保明細帳與總帳恆常勾稽。
`app/modules/inventory/service.py` 與 `app/modules/costing/service.py` **也**
分別訂閱了 `sales.goods_shipped`、`purchase.goods_received` 與 `mrp.*` 事件，用來異動庫存與維護 MWA 成本子帳——
對實體貨物流轉與生產領退入庫事件來說，**訂閱順序是規範性的、不是隨意的**（ADR-007 Decision 1、ADR-014 Decision 4、ADR-016 Decision 1、ADR-017 Decision 2）：
`inventory` 先行、接著 `costing` 更新 MWA 成本子帳、最後 `ledger.posting` 過帳（出貨過 `Dr 5000 COGS / Cr 1300 Inventory`、驗收入庫過 `Dr 1300 Inventory / Cr 2110 Accrued Purchases`、MRP 領退完工入庫過 `1300` <-> `1310`），「先搬貨、再計價、最後記帳」。
三者都在跟 publish 同一個交易裡執行，所以不管順序為何都會一起 commit 或一起
rollback；順序只影響 `ship` 或 `receive` 失敗時，是哪個 handler 的例外被歸咎為
失敗原因。`app.cli.replay_outbox` 會把任何 `dispatched_at IS NULL`
的 `outbox` 列，直接重新分派給它的 handler。

**Plugins。** In-process、沒有沙箱——跟 Odoo 一樣的信任模型（見
`SECURITY.md`）：plugin 是管理者自己選擇安裝的程式碼，不是不受信任
的第三方輸入。插件宣告 `PluginManifest`（`app/core/plugins.py`，自 `ADR-019` 起亦支援宣告式 `permissions` 與 HTTP `routers`），並透過
確定性 Kahn 拓撲排序載入器（`app/platform/plugins/loader.py`）進行動態探索與啟動。
各公司的啟用狀態與 JSONB 設定（例如 `credit_limit.grace_amount`、`tw_tax`、`tw_einvoice`、`tw_reports`）儲存在
`company_plugins` 表，透過 `/api/v1/plugins`（及 `app/cli/manage_plugins.py`）進行治理，
並在業務交易執行時由 `PluginRuntimeGate`、在插件 HTTP 路由上由 `RequirePluginEnabled`（`app/core/plugin_routing.py`）強制把關。Import-linter 嚴格限制插件只能引用模組的
公開 `service` 與 `schemas` 層，禁止直接 import 內部 ORM model 或 router（ADR-010）。

**Custom fields（自訂欄位）。** 15 大主要租戶範圍交易實體（`Customer`、`Supplier`、`Product`、
`Account`、`AccountingPeriod`、`JournalEntry`、`SalesOrder`、`PurchaseOrder`、`Invoice`、`Payment`、`VendorBill`、`VendorPayment`、`CostAdjustment`、`Bom`、`WorkOrder`）
皆具備 `custom_data JSONB` 欄位，由各公司於 `custom_field_definitions` 表透過
`/api/v1/custom-fields`（及 `app/cli/manage_custom_fields.py`）獨立治理（ADR-011）。
欄位定義異動一律透過 `lock_company_unchecked`（`SELECT ... FOR UPDATE`）序列化以防範
TOCTOU 競爭條件；業務模組在建立與更新時僅透過輕量核心埠（`app/core/customfields.py`）
執行驗證與正規化，不直接依賴 `app.platform.customfields`：未定義欄位一律 fail-closed
拒絕（`422`），`DECIMAL` 欄位強制以銀行家捨入法（`ROUND_HALF_EVEN`）正規化至
`NUMERIC(20, 6)`，且系統事件驅動的自動過帳分錄不受手動傳票自訂必填欄位阻擋。

**審批工作流（Workflows and approvals）。** 關鍵業務交易狀態轉換（橫跨 9 種實體共 12 組轉換：`sales_order.confirm`、
`sales_order.cancel`、`purchase_order.confirm`、`purchase_order.cancel`、`work_order.confirm`、`work_order.cancel`、
`invoice.void`、`payment.void`、`vendor_bill.void`、`vendor_payment.void`、`cost_adjustment.void` 及 `journal_entry.reverse`）
由租戶層級的工作流定義（`app/platform/workflow/`）透過輕量核心埠（`app/core/workflow.py`，ADR-012）
把關。審批定義支援依金額門檻下限（`min_amount`）進行多階段路由、指派特定審批權限，
並落實嚴格的職能分工原則（Separation of Duties，預設 `allow_self_approval=False`，申請者不得核准自己的申請）。
系統採用權威端點解析器（Server-side authoritative target resolver），以嚴格限定於 `company_id`
的 SQLAlchemy Core 表格即時重新鎖定並計算實際財務金額，拒絕客戶端偽造的金額。業務交易在呼叫者的 active
資料庫交易內執行審批驗證（`verify_workflow_approval`），悲觀鎖定已核准實例（`SELECT ... FOR UPDATE`），
比對目標實體與門檻狀態無誤後原子性標記為 `consumed`，杜絕重複使用（double-spending）與重放攻擊（anti-replay）。
管理端點由 `/api/v1/workflows` 與 `app/cli/manage_workflows.py` 提供。

**外部整合與批次資料交換（Integrations & batch exchange）。** 外部 Webhook 訂閱（`app/platform/integration/`）透過獨立的 PostgreSQL `SKIP LOCKED` Outbox Worker（`app/cli/run_outbox_worker.py`）派送已提交之 `outbox` 領域事件，並搭配協定與埠號白名單、IP 鎖定 TCP 連線（`_PinnedIPNetworkBackend` 防範 DNS rebinding TOCTOU）、位元組上限串流讀取、`asyncio.timeout` 時限保護，以及支援金鑰輪換重疊窗口的 HMAC-SHA256 `X-Webhook-Signature: t=...,v1=...` 簽章（見 ADR-013）。同步 CSV/JSON 主檔匯入與業務單據匯出透過核心整合埠（`app/core/integration.py`）執行，具備自訂欄位型別驗證、純文字原樣保留與僅於 CSV 匯出端套用的強化型公式注入防護，由 `/api/v1/integrations` 與 `app/cli/manage_integrations.py` 提供管理介面。

**不可變稽核軌跡（Immutable audit trail）。** 第 6 個平台模組（`app/platform/audit/`，`ADR-020`）結合 SQLAlchemy `Session.before_flush` 自動攔截全系統 **45** 張受稽核 `TenantScopedMixin` 資料表與核心埠（`app/core/audit.py`）顯式事件（涵蓋 `costing.sync_standard_cost`、認證工作階段生命週期 `AUTH_{LOGIN,SWITCH_COMPANY,ROTATE_SESSION,LOGOUT,LOGOUT_ALL,UPDATE_LOCALE}` 與 `BATCH_EXPORT`）。所有紀錄於同一交易內原子寫入，經先比對後遮罩（`"[REDACTED]"`）保護機敏密鑰並計算無鎖定 Canonical SHA-256 `record_hash`，存入具備強制 PostgreSQL RLS（全系統 **58** 表）、`mini_erp_app` 僅 `SELECT`/`INSERT` 權限與 `trg_audit_logs_immutable` 觸發器之 `audit_logs`；並提供唯讀查詢／匯出端點（`/api/v1/audit/logs*`、`platform.audit.read`）、`BatchEntityType.AUDIT_LOG` 批次匯出及 `app/cli/manage_audit.py`（`verify-integrity` / `export-archive`）。

**國際化與多語系平台（`platform.i18n`，`ADR-022`）。** 第 7 個平台模組（`app/platform/i18n/`）奠基於零依賴的 `app/core/i18n.py` 與 `app/core/i18n_catalog.py`（`en` / `zh-TW` 100% Key 對稱）。語系解析優先序為 `?lang=` > `Accept-Language`（有界 RFC 9110 `q`-value 解析）> `users.preferred_locale`（`PATCH /auth/me/locale`）> `companies.default_locale` > `MINI_ERP_DEFAULT_LOCALE`（`en`），所有回應附帶 `Content-Language` 與 `Vary: Accept-Language, X-Raw-Names`（CORS 透出 `Content-Language`），錯誤回應採向後相容之 `{"detail", "error_code"}`。租戶多語名稱存於強制 RLS 且受稽核之 `entity_translations`（`customer`/`supplier`/`product`/`account` `name`、`custom_field_definition` `label`、`bom` `notes`），寫入時驗證當前公司所有權（`404`）、攔截控制字元（`422`）並於主檔硬刪除時同交易連動清除；全球參照資料（`uom`/`currency`）翻譯存於 `global_translations`（公開讀取、僅限 CLI `app/cli/manage_i18n.py` 寫入）。`masterdata`、`customfields`、`mrp` BOM 與 `tw_reports` GET 端點均以批次查詢透明套用至 Pydantic DTO 副本（絕不就地修改 ORM 實體），並支援 `X-Raw-Names: true` 管理逃生口。至 `ADR-022` 為止全系統規模：**58** 張強制 RLS 表、**45** 張受稽核 ORM 表、**107** 項權限、**16/16** `import-linter` 邊界契約、**18** 種批次匯出實體與 **176** 條 `APIRoute`（`7 Public / 5 Authenticated / 164 RequiresPermission`）。

## 專案目錄結構

```
app/
├── core/            # 設定、crypto（VULN-06 MultiFernet 加密）、fx（ADR-021）、i18n/i18n_catalog（ADR-022）、
│                     # async DB session 與 PostgreSQL RLS 同步、租戶 context/過濾器、event bus、hook registry、平台公開埠、例外
├── modules/
│   ├── masterdata/   # 公司、客戶、供應商、商品、UoM、科目、幣別、匯率查詢
│   ├── ledger/       # 傳票、會計期間、試算表、過帳引擎、期末匯兌重估（ADR-021）
│   ├── sales/        # 訂單：draft → confirmed → shipped，hook registry 的使用者
│   ├── purchase/     # ADR-014 採購單：draft → confirmed → received，發布 GR/IR 事件
│   ├── inventory/    # stock_moves（append-only）+ stock_summary，goods_shipped/received 與 mrp.* 的訂閱者
│   ├── costing/      # ADR-016 MWA 成本子帳、附帶成本、PPV 與存貨重估調整
│   ├── mrp/          # ADR-017 多階 BOM、工單執行、1310 WIP 明細帳與拓撲 MRP 淨需求
│   ├── receivables/  # 應收發票、收款、沖款、已實現匯差、AR 帳齡
│   └── payables/     # ADR-015 應付帳單、付款、沖款、已實現匯差、AP 帳齡
├── platform/
│   ├── permissions/  # ADR-009 RBAC 模型、認證/session/語系服務、/auth router
│   ├── plugins/      # ADR-010 拓撲載入器、company_plugins 服務、/api/v1/plugins router
│   ├── customfields/ # ADR-011 custom_field_definitions 服務、執行期驗證器、/api/v1/custom-fields router
│   ├── workflow/     # ADR-012 workflow 定義/實例服務、執行期審批閘門、/api/v1/workflows router
│   ├── integration/  # ADR-013 webhooks、outbox worker、批次引擎、/api/v1/integrations router
│   ├── audit/        # ADR-020 不可變 audit_logs、ORM/Core 擷取、Compare-Then-Redact、/api/v1/audit router
│   └── i18n/         # ADR-022 租戶/全球翻譯表、語系與訊息目錄 API、/api/v1/i18n router
├── plugins/          # credit_limit.py ＋ Phase 4 台灣本地化（tw_common、tw_einvoice、tw_tax、tw_reports）
├── cli/              # bootstrap_admin、manage_companies、manage_reference_data、manage_i18n、manage_plugins、manage_custom_fields、manage_workflows、manage_integrations、manage_audit、manage_sessions、run_outbox_worker、seed_demo、demo_o2c、demo_platform、demo_suites、demo_taiwan、replay_outbox、rebuild_ar_balances、rebuild_ap_balances、rebuild_stock_summary、rebuild_cost_summaries、rebuild_mrp_balances
└── main.py           # FastAPI app、最外層 CORS + AuthenticationMiddleware、執行期安全驗證、路由分類、例外處理、router 掛載
alembic/               # async migration；唯一真實來源是 app.core.settings
scripts/               # secret_scan.py（ADR-018）、d5_security_gate.py
docs/
├── adr/               # 架構決策紀錄，含 WEEK7-phase1-hardening-brief.md
│                       # （見上方「設計決策」表）
├── open-erp-master-plan.md
└── mini-erp-architecture.md
tests/
├── conftest.py        # 真 Postgres fixture（testcontainers，或 pgserver 備援）
├── e2e/                # 完整 O2C 流程、property-based 不變量、冪等 seed 測試
└── <module>/           # 每個模組各自的 CRUD + 跨公司隔離整合測試
```

## 工程品質關卡（CI）

`ruff check`（lint）→ `ruff format --check` → `mypy` → `import-linter`
（16/16 模組獨立性與平台邊界契約——業務模組之間不能 import 彼此的 `models`/`service`，
core 不能 import 業務模組或 plugins）→ `secret-scan`（CI 與 `make secret-scan` 執行 `scripts/secret_scan.py --git-history`；`make check` 執行工作目錄掃描 `scripts/secret_scan.py`）
→ 對著一個真的 Postgres service container 跑 `pytest`。見 `.github/workflows/ci.yml`。

## 授權條款

Apache-2.0（見 `LICENSE`）——選這個是為了對企業採用更友善。
