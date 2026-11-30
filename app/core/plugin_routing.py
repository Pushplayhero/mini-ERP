"""FastAPI tenant-enablement and config-context dependency for plugin routers (ADR-019)."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db_session
from app.core.plugins import (
    PluginDisabledError,
    get_plugin_http_gate,
    plugin_config_context,
)
from app.core.tenancy import require_current_company_id


class RequirePluginEnabled:
    """FastAPI dependency enforcing tenant enablement and binding validated plugin config.

    Attach at the plugin router level (`dependencies=[Depends(RequirePluginEnabled("tw_tax"))]`)
    alongside each route's single `RequiresPermission(...)` classification marker so every
    plugin HTTP endpoint fails closed with 403 Forbidden for tenants that have not enabled it.
    """

    def __init__(self, plugin_name: str) -> None:
        self.plugin_name = plugin_name

    async def __call__(
        self,
        session: Annotated[AsyncSession, Depends(get_db_session)],
    ) -> AsyncIterator[None]:
        require_current_company_id()
        gate = get_plugin_http_gate()
        if gate is None:
            raise PluginDisabledError(
                f"Plugin HTTP gate is not configured for plugin {self.plugin_name!r}."
            )
        config_model = await gate(session, self.plugin_name)
        with plugin_config_context(config_model, plugin_name=self.plugin_name):
            yield
