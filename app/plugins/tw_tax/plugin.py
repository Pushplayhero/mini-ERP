"""PluginManifest declaration for `tw_tax` (ADR-019)."""

from __future__ import annotations

from app.core.plugins import EventBinding, PluginManifest
from app.plugins.tw_tax.router import router
from app.plugins.tw_tax.schemas import TwTaxPluginConfig
from app.plugins.tw_tax.service import (
    handle_ap_bill_issued,
    handle_ap_bill_voided,
    handle_ar_invoice_issued,
    handle_ar_invoice_voided,
    handle_einvoice_allowance_issued,
    handle_einvoice_allowance_voided,
    handle_einvoice_issued,
    handle_einvoice_voided,
)

PLUGIN_MANIFEST = PluginManifest(
    name="tw_tax",
    version="1.0.0",
    title="Taiwan VAT 401 & Tax Accounting",
    description=(
        "Automatic 5% Taiwan VAT split and Input/Output VAT (1260/2204) journal "
        "reclassification on receivables/payables/e-invoice events, deductible/non-deductible "
        "input tax tracking, bi-monthly 401 declaration, and 81-byte MOF media TXT export."
    ),
    default_enabled=False,
    requires=(),
    config_schema=TwTaxPluginConfig,
    hooks=(),
    events=(
        EventBinding("receivables.invoice_issued", handle_ar_invoice_issued),
        EventBinding("receivables.invoice_voided", handle_ar_invoice_voided),
        EventBinding("payables.bill_issued", handle_ap_bill_issued),
        EventBinding("payables.bill_voided", handle_ap_bill_voided),
        EventBinding("tw_einvoice.invoice_issued", handle_einvoice_issued),
        EventBinding("tw_einvoice.invoice_voided", handle_einvoice_voided),
        EventBinding("tw_einvoice.allowance_issued", handle_einvoice_allowance_issued),
        EventBinding("tw_einvoice.allowance_voided", handle_einvoice_allowance_voided),
    ),
    permissions=(
        "tw_tax.voucher.read",
        "tw_tax.voucher.manage",
        "tw_tax.declaration.read",
        "tw_tax.declaration.manage",
    ),
    routers=(router,),
)
