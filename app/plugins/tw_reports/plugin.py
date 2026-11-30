"""PluginManifest declaration for `tw_reports` (ADR-019)."""

from __future__ import annotations

from app.core.plugins import PluginManifest
from app.plugins.tw_reports.router import router
from app.plugins.tw_reports.schemas import TwReportsPluginConfig

PLUGIN_MANIFEST = PluginManifest(
    name="tw_reports",
    version="1.0.0",
    title="Taiwan Financial Statements (EAS / T-IFRS)",
    description=(
        "Dual-standard EAS & T-IFRS Balance Sheet, Comprehensive Income Statement, and "
        "General Ledger audit exports (JSON + formula-safe UTF-8 BOM CSV) with custom "
        "per-tenant account mapping overrides."
    ),
    default_enabled=False,
    requires=(),
    config_schema=TwReportsPluginConfig,
    hooks=(),
    events=(),
    permissions=(
        "tw_reports.report.read",
        "tw_reports.mapping.manage",
    ),
    routers=(router,),
)
