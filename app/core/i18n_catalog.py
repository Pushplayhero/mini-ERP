"""Built-in bilingual message catalog (`en` / `zh-TW`) — ADR-022 / Phase 5C.

Zero-dependency dictionary mapping stable message keys to format templates.
Unit tests assert 100% key parity across every locale in `CATALOG`.
"""

from __future__ import annotations

CATALOG: dict[str, dict[str, str]] = {
    "en": {
        # -------------------------------------------------------------------
        # Core & HTTP Errors
        # -------------------------------------------------------------------
        "error.common.not_found": "{entity} {entity_id!r} not found",
        "error.common.tenancy_context_required": (
            "No company context is set. Every tenant-scoped operation must "
            "run inside a bound company context (see app.core.tenancy)."
        ),
        "error.common.action_denied": "Action denied.",
        "error.common.conflict": "The request conflicts with current resource state.",
        "error.common.domain_validation": "The request failed domain validation.",
        # Auth
        "error.auth.not_authenticated": "Not authenticated.",
        "error.auth.invalid_credentials": "Invalid email or password.",
        "error.auth.invalid_session": "Invalid or expired session.",
        "error.auth.user_disabled": "User account is disabled.",
        "error.auth.no_company_entitlement": "User has no assigned company access.",
        "error.auth.ambiguous_company_selection": (
            "Multiple companies are available; specify company_id at login."
        ),
        "error.auth.company_not_entitled": "You are not entitled to access the requested company.",
        "error.auth.too_many_login_attempts": "Too many login attempts. Try again later.",
        # Ledger / Sales / Platform / FX
        "error.ledger.period_not_open": (
            "No open accounting period for {year:04d}-{month:02d} ({reason})"
        ),
        "error.ledger.reversal_not_allowed": "Reversal is not allowed for this journal entry.",
        "error.sales.credit_limit_exceeded": "Credit limit exceeded for this customer.",
        "error.plugins.disabled": "Plugin is disabled for the active company.",
        "error.workflow.approval_required": (
            "Workflow approval is required before completing this action."
        ),
        "error.customfields.validation_failed": "Custom field validation failed.",
        "error.fx.rate_not_found": (
            "No direct exchange rate found for {from_currency}->{to_currency} "
            "on or before {as_of_date} (ADR-021: inverse-rate fallback is disabled; "
            "register a direct rate or supply an explicit exchange_rate)"
        ),
        # i18n
        "error.i18n.unsupported_locale": (
            "Unsupported locale {locale!r}. Supported locales: {supported}."
        ),
        "error.i18n.unsupported_entity_field": (
            "Field {field_name!r} is not translatable for entity_type {entity_type!r}."
        ),
        "error.i18n.duplicate_translation_key": (
            "Duplicate translation key in batch: ({entity_type}, {entity_id}, "
            "{field_name}, {locale})."
        ),
        "error.i18n.translation_target_not_found": (
            "{entity_type} {entity_id!r} not found in the active company."
        ),
        "error.i18n.global_target_not_found": "{entity_type} {entity_key!r} not found.",
        # -------------------------------------------------------------------
        # Entity Display Labels
        # -------------------------------------------------------------------
        "entity.company": "Company",
        "entity.customer": "Customer",
        "entity.supplier": "Supplier",
        "entity.product": "Product",
        "entity.account": "Account",
        "entity.accounting_period": "Accounting Period",
        "entity.journal_entry": "Journal Entry",
        "entity.sales_order": "Sales Order",
        "entity.purchase_order": "Purchase Order",
        "entity.invoice": "Invoice",
        "entity.payment": "Customer Payment",
        "entity.vendor_bill": "Vendor Bill",
        "entity.vendor_payment": "Vendor Payment",
        "entity.cost_adjustment": "Cost Adjustment",
        "entity.bom": "Bill of Materials",
        "entity.work_order": "Work Order",
        "entity.custom_field_definition": "Custom Field Definition",
        "entity.entity_translation": "Translation",
        "entity.audit_log": "Audit Log",
        "entity.uom": "Unit of Measure",
        "entity.currency": "Currency",
        # -------------------------------------------------------------------
        # Common Field Labels
        # -------------------------------------------------------------------
        "field.code": "Code",
        "field.name": "Name",
        "field.label": "Label",
        "field.notes": "Notes",
        "field.status": "Status",
        "field.currency_code": "Currency",
        "field.exchange_rate": "Exchange Rate",
        "field.rate_date": "Rate Date",
        "field.total": "Total",
        "field.functional_total": "Functional Total",
        "field.is_active": "Active",
        "field.preferred_locale": "Preferred Locale",
        "field.default_locale": "Default Locale",
        # -------------------------------------------------------------------
        # Common Document Statuses
        # -------------------------------------------------------------------
        "status.draft": "Draft",
        "status.confirmed": "Confirmed",
        "status.shipped": "Shipped",
        "status.received": "Received",
        "status.in_progress": "In Progress",
        "status.completed": "Completed",
        "status.cancelled": "Cancelled",
        "status.open": "Open",
        "status.partial": "Partially Settled",
        "status.paid": "Paid",
        "status.closed": "Closed",
        "status.voided": "Voided",
    },
    "zh-TW": {
        # -------------------------------------------------------------------
        # Core & HTTP Errors
        # -------------------------------------------------------------------
        "error.common.not_found": "找不到 {entity} {entity_id!r}。",
        "error.common.tenancy_context_required": (
            "尚未綁定公司上下文（company_context）；所有租戶操作必須在已授權的公司上下文內執行。"
        ),
        "error.common.action_denied": "權限不足，操作被拒絕。",
        "error.common.conflict": "請求與目前的資料狀態衝突。",
        "error.common.domain_validation": "請求違反業務邏輯驗證規則。",
        # Auth
        "error.auth.not_authenticated": "尚未驗證身分。",
        "error.auth.invalid_credentials": "電子郵件或密碼錯誤。",
        "error.auth.invalid_session": "工作階段無效或已過期。",
        "error.auth.user_disabled": "使用者帳號已停用。",
        "error.auth.no_company_entitlement": "使用者尚未被指派任何公司存取權限。",
        "error.auth.ambiguous_company_selection": (
            "此帳號擁有多家公司權限，登入時請指定 company_id。"
        ),
        "error.auth.company_not_entitled": "您無權存取所指定的公司。",
        "error.auth.too_many_login_attempts": "登入嘗試次數過多，請稍後再試。",
        # Ledger / Sales / Platform / FX
        "error.ledger.period_not_open": "會計期間 {year:04d}-{month:02d} 未開啟（{reason}）。",
        "error.ledger.reversal_not_allowed": "此傳票不允許執行迴轉。",
        "error.sales.credit_limit_exceeded": "超過該客戶信用額度。",
        "error.plugins.disabled": "目前公司尚未啟用此擴充套件。",
        "error.workflow.approval_required": "執行此操作前須先通過審批流程。",
        "error.customfields.validation_failed": "自訂欄位驗證失敗。",
        "error.fx.rate_not_found": (
            "找不到 {as_of_date}（含）以前 {from_currency}->{to_currency} 的直接匯率"
            "（ADR-021：停用反推匯率，請先建立直接匯率或手動指定 exchange_rate）。"
        ),
        # i18n
        "error.i18n.unsupported_locale": "不支援的語系 {locale!r}；目前支援：{supported}。",
        "error.i18n.unsupported_entity_field": (
            "實體類型 {entity_type!r} 的欄位 {field_name!r} 不支援多語翻譯。"
        ),
        "error.i18n.duplicate_translation_key": (
            "批次資料中存在重複的翻譯鍵：({entity_type}, {entity_id}, {field_name}, {locale})。"
        ),
        "error.i18n.translation_target_not_found": (
            "目前公司下找不到目標實體 {entity_type} {entity_id!r}。"
        ),
        "error.i18n.global_target_not_found": "找不到全球參照資料 {entity_type} {entity_key!r}。",
        # -------------------------------------------------------------------
        # Entity Display Labels
        # -------------------------------------------------------------------
        "entity.company": "公司",
        "entity.customer": "客戶",
        "entity.supplier": "供應商",
        "entity.product": "商品",
        "entity.account": "會計科目",
        "entity.accounting_period": "會計期間",
        "entity.journal_entry": "會計傳票",
        "entity.sales_order": "銷售訂單",
        "entity.purchase_order": "採購單",
        "entity.invoice": "應收發票",
        "entity.payment": "客戶收款單",
        "entity.vendor_bill": "應付帳單",
        "entity.vendor_payment": "廠商付款單",
        "entity.cost_adjustment": "成本調整單",
        "entity.bom": "物料清單（BOM）",
        "entity.work_order": "工單",
        "entity.custom_field_definition": "自訂欄位定義",
        "entity.entity_translation": "多語翻譯",
        "entity.audit_log": "稽核紀錄",
        "entity.uom": "計量單位",
        "entity.currency": "幣別",
        # -------------------------------------------------------------------
        # Common Field Labels
        # -------------------------------------------------------------------
        "field.code": "代碼",
        "field.name": "名稱",
        "field.label": "顯示標籤",
        "field.notes": "備註",
        "field.status": "狀態",
        "field.currency_code": "幣別",
        "field.exchange_rate": "匯率",
        "field.rate_date": "匯率日期",
        "field.total": "交易金額",
        "field.functional_total": "功能幣金額",
        "field.is_active": "啟用中",
        "field.preferred_locale": "偏好語系",
        "field.default_locale": "預設語系",
        # -------------------------------------------------------------------
        # Common Document Statuses
        # -------------------------------------------------------------------
        "status.draft": "草稿",
        "status.confirmed": "已確認",
        "status.shipped": "已出貨",
        "status.received": "已收貨",
        "status.in_progress": "進行中",
        "status.completed": "已完成",
        "status.cancelled": "已取消",
        "status.open": "未結",
        "status.partial": "部分結清",
        "status.paid": "已結清",
        "status.closed": "已關帳",
        "status.voided": "已作廢",
    },
}
