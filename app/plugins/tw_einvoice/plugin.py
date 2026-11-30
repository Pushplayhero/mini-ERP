"""PluginManifest declaration for `tw_einvoice` (ADR-019)."""

from __future__ import annotations

from app.core.plugins import HookBinding, PluginManifest
from app.plugins.tw_einvoice.router import router
from app.plugins.tw_einvoice.schemas import TwEInvoicePluginConfig
from app.plugins.tw_einvoice.service import validate_ar_invoice_void_hook

PLUGIN_MANIFEST = PluginManifest(
    name="tw_einvoice",
    version="1.0.0",
    title="Taiwan MOF E-Invoice Integration",
    description=(
        "Ministry of Finance GUI track allocation (FOR UPDATE gapless numbering), "
        "B2B/B2C issue/void/allowance, BAN mod-5/mod-10 & carrier validation, "
        "deterministic MIG 4.0 XML generation, and encrypted Turnkey/VAC adapters."
    ),
    default_enabled=False,
    requires=(),
    config_schema=TwEInvoicePluginConfig,
    hooks=(
        HookBinding(
            hook_name="receivables.invoice.validate_void",
            required_version="1.0.0",
            handler=validate_ar_invoice_void_hook,
        ),
    ),
    events=(),
    permissions=(
        "tw_einvoice.config.manage",
        "tw_einvoice.track.read",
        "tw_einvoice.track.manage",
        "tw_einvoice.document.read",
        "tw_einvoice.document.manage",
    ),
    routers=(router,),
)
