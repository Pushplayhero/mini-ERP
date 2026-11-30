"""Tests for Slice 1: RequirePluginEnabled HTTP gate, router validation, and tw_common."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import events, hooks
from app.core.authorization import Public, RequiresPermission
from app.core.exceptions import ActionDeniedError
from app.core.plugin_routing import RequirePluginEnabled
from app.core.plugins import (
    PluginDisabledError,
    PluginLoadError,
    PluginManifest,
    get_current_plugin_config,
    get_plugin_http_gate,
    set_plugin_http_gate,
)
from app.core.tenancy import company_context
from app.main import _classify_routes_or_crash
from app.platform.plugins import loader
from app.platform.plugins import service as plugins_service
from app.platform.plugins.schemas import CompanyPluginUpdate
from app.plugins.tw_common.validators import (
    compute_twd_vat_exclusive,
    date_to_roc_bimonth,
    parse_bounded_decimal,
    prev_roc_bimonth,
    roc_bimonth_date_range,
    sanitize_csv_cell,
    split_twd_vat_inclusive,
    validate_cdc_barcode,
    validate_gui_number,
    validate_love_code,
    validate_mobile_barcode,
    validate_tw_ban,
)
from tests._auth_helpers import setup_company_with_admin
from tests.conftest import TEST_ADMIN_ACTOR


class SampleRouterPluginConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    greeting: str = "taiwan"


def test_plugin_manifest_rejects_invalid_permissions_and_routers() -> None:
    with pytest.raises(PluginLoadError, match="invalid permission code"):
        PluginManifest(
            name="bad_perm_plugin",
            version="1.0.0",
            title="Bad Perm",
            description="",
            permissions=("INVALID SPACE",),
        )

    with pytest.raises(PluginLoadError, match="duplicate permission code"):
        PluginManifest(
            name="dup_perm_plugin",
            version="1.0.0",
            title="Dup Perm",
            description="",
            permissions=("tw_test.item.read", "tw_test.item.read"),
        )

    rtr = APIRouter()
    with pytest.raises(PluginLoadError, match="more than once"):
        PluginManifest(
            name="dup_router_plugin",
            version="1.0.0",
            title="Dup Router",
            description="",
            routers=(rtr, rtr),
        )


def test_loader_rejects_ungated_and_unclassified_plugin_routers() -> None:
    ungated = APIRouter(prefix="/tw/ungated")

    @ungated.get("/ping", dependencies=[Depends(RequiresPermission("platform.plugin.read"))])
    async def ping_ungated() -> dict[str, bool]:
        return {"ok": True}

    manifest_ungated = PluginManifest(
        name="ungated_plugin",
        version="1.0.0",
        title="Ungated",
        description="",
        routers=(ungated,),
    )
    with pytest.raises(PluginLoadError, match="must attach RequirePluginEnabled"):
        loader.resolve_and_validate_plugins([manifest_ungated])

    unclassified = APIRouter(
        prefix="/tw/unclassified",
        dependencies=[Depends(RequirePluginEnabled("unclassified_plugin"))],
    )

    @unclassified.get("/ping")
    async def ping_unclassified() -> dict[str, bool]:
        return {"ok": True}

    manifest_unclassified = PluginManifest(
        name="unclassified_plugin",
        version="1.0.0",
        title="Unclassified",
        description="",
        routers=(unclassified,),
    )
    with pytest.raises(PluginLoadError, match="carries 0 classification markers"):
        loader.resolve_and_validate_plugins([manifest_unclassified])


def test_loader_rejects_duplicate_plugin_routes_across_manifests() -> None:
    rtr_a = APIRouter(prefix="/tw/dup", dependencies=[Depends(RequirePluginEnabled("plugin_a"))])
    rtr_b = APIRouter(prefix="/tw/dup", dependencies=[Depends(RequirePluginEnabled("plugin_b"))])

    @rtr_a.get("/items", dependencies=[Depends(RequiresPermission("platform.plugin.read"))])
    async def a_items() -> list[str]:
        return []

    @rtr_b.get("/items", dependencies=[Depends(RequiresPermission("platform.plugin.read"))])
    async def b_items() -> list[str]:
        return []

    m_a = PluginManifest(
        name="plugin_a", version="1.0.0", title="A", description="", routers=(rtr_a,)
    )
    m_b = PluginManifest(
        name="plugin_b", version="1.0.0", title="B", description="", routers=(rtr_b,)
    )
    with pytest.raises(PluginLoadError, match="collides with plugin 'plugin_a'"):
        loader.resolve_and_validate_plugins([m_a, m_b])


@pytest.mark.asyncio
async def test_require_plugin_enabled_http_gate_enforces_tenant_isolation(
    db_session: AsyncSession,
    client: AsyncClient,
) -> None:
    from app import main as _app_main
    from app.core.authorization import actor_context

    saved_http_gate = get_plugin_http_gate()
    saved_loaded = dict(loader._loaded_plugins)
    saved_hook_specs = dict(hooks._hook_specs)
    saved_handlers = {k: list(v) for k, v in hooks._handlers.items()}
    saved_event_schemas = dict(events._schemas)
    saved_event_handlers = {k: list(v) for k, v in events._handlers.items()}

    gated_router = APIRouter(
        prefix="/tw/gated-probe",
        dependencies=[Depends(RequirePluginEnabled("probe_plugin"))],
    )

    @gated_router.get(
        "/echo",
        dependencies=[Depends(RequiresPermission("platform.plugin.read"))],
    )
    async def echo_probe() -> dict[str, str]:
        cfg = get_current_plugin_config(SampleRouterPluginConfig)
        return {"greeting": cfg.greeting}

    probe_manifest = PluginManifest(
        name="probe_plugin",
        version="1.0.0",
        title="Probe",
        description="",
        default_enabled=False,
        config_schema=SampleRouterPluginConfig,
        routers=(gated_router,),
    )

    # Verify _classify_routes_or_crash accepts router with RequirePluginEnabled + RequiresPermission
    probe_app = FastAPI()

    @probe_app.exception_handler(ActionDeniedError)
    async def _denied(_req: object, exc: ActionDeniedError) -> object:
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": str(exc)}, status_code=403)

    @probe_app.get("/health", dependencies=[Depends(Public())])
    async def _health() -> dict[str, str]:
        return {"status": "ok"}

    probe_app.include_router(gated_router, prefix="/api/v1")
    _classify_routes_or_crash(probe_app)

    co_a = await setup_company_with_admin(client, code="PRGA")
    co_b = await setup_company_with_admin(client, code="PRGB")

    loader.bootstrap_plugins(
        [*_app_main.BUILTIN_PLUGIN_MANIFESTS, probe_manifest],
        enable_entrypoints=False,
    )
    set_plugin_http_gate(plugins_service.require_plugin_enabled_and_config_unchecked)
    try:
        async with AsyncClient(transport=ASGITransport(app=probe_app), base_url="http://t") as ac:
            # Enable only for company A with custom config
            with actor_context(TEST_ADMIN_ACTOR), company_context(co_a.company_id):
                await plugins_service.update_company_plugin(
                    db_session,
                    "probe_plugin",
                    CompanyPluginUpdate(is_enabled=True, config={"greeting": "formosa"}),
                )

            # Bind company A + actor via dependency context simulation
            with actor_context(TEST_ADMIN_ACTOR), company_context(co_a.company_id):
                r_ok = await ac.get("/api/v1/tw/gated-probe/echo")
                assert r_ok.status_code == 200
                assert r_ok.json() == {"greeting": "formosa"}

            # Company B still has probe_plugin disabled -> 403 Forbidden
            with actor_context(TEST_ADMIN_ACTOR), company_context(co_b.company_id):
                r_denied = await ac.get("/api/v1/tw/gated-probe/echo")
                assert r_denied.status_code == 403
                assert "disabled" in r_denied.json()["detail"]

            with (
                actor_context(TEST_ADMIN_ACTOR),
                company_context(co_b.company_id),
                pytest.raises(PluginDisabledError),
            ):
                await plugins_service.require_plugin_enabled_and_config_unchecked(
                    db_session, "probe_plugin"
                )
    finally:
        set_plugin_http_gate(saved_http_gate)
        loader.reset_loaded_plugins()
        loader._loaded_plugins.update(saved_loaded)
        hooks._hook_specs.clear()
        hooks._hook_specs.update(saved_hook_specs)
        hooks._handlers.clear()
        hooks._handlers.update(saved_handlers)
        events._schemas.clear()
        events._schemas.update(saved_event_schemas)
        events._handlers.clear()
        events._handlers.update(saved_event_handlers)


def test_tw_common_validators_and_vat_math() -> None:
    # BAN: 2023 mod-5 + legacy mod-10 + 7th digit = '7'
    assert validate_tw_ban("24536806") == "24536806"  # TSMC BAN
    assert validate_tw_ban("04595257") == "04595257"  # classic valid BAN
    assert validate_tw_ban("00000079") == "00000079"  # 7th digit '7' special rule (19 + 1 = 20)
    assert validate_tw_ban("00000005") == "00000005"  # mod 5 valid under 2023 rule
    with pytest.raises(ValueError, match="checksum"):
        validate_tw_ban("00000005", strict_legacy_mod10=True)
    with pytest.raises(ValueError, match="must be 8 digits"):
        validate_tw_ban("1234567")

    assert validate_gui_number("ab12345678") == "AB12345678"
    assert validate_mobile_barcode("/ab12+.-") == "/AB12+.-"
    assert validate_cdc_barcode("ab12345678901234") == "AB12345678901234"
    assert validate_love_code("16888") == "16888"

    assert date_to_roc_bimonth(dt.date(2026, 1, 15)) == "11502"
    assert date_to_roc_bimonth(dt.date(2026, 12, 31)) == "11512"
    assert roc_bimonth_date_range("11502") == (dt.date(2026, 1, 1), dt.date(2026, 2, 28))

    # VAT split & compute
    sales, tax = split_twd_vat_inclusive(Decimal("1050.000000"))
    assert sales == Decimal("1000.000000")
    assert tax == Decimal("50.000000")
    assert sales + tax == Decimal("1050.000000")

    sales2, tax2 = split_twd_vat_inclusive(Decimal("100.000000"))
    assert tax2 == Decimal("5.000000")
    assert sales2 == Decimal("95.000000")
    assert sales2 + tax2 == Decimal("100.000000")

    assert compute_twd_vat_exclusive(Decimal("1000.000000")) == Decimal("50.000000")
    assert sanitize_csv_cell("=cmd|'/C calc'!A0") == "'=cmd|'/C calc'!A0"
    assert sanitize_csv_cell("Normal Text") == "Normal Text"
    # Signed decimals stay numeric while invisible/quote/pipe/newline vectors are neutralized
    assert sanitize_csv_cell("-1800.000000") == "-1800.000000"
    assert sanitize_csv_cell("+42.50") == "+42.50"
    assert sanitize_csv_cell(" =1+1") == "' =1+1"
    assert sanitize_csv_cell("\u200b=1+1") == "'\u200b=1+1"
    assert sanitize_csv_cell("|calc") == "'|calc"
    assert sanitize_csv_cell(";cmd") == "';cmd"
    assert sanitize_csv_cell('"=1+1"') == '\'"=1+1"'
    assert sanitize_csv_cell("ok\n=1+1") == "'ok\n=1+1"

    assert prev_roc_bimonth("11502") == "11412"
    assert prev_roc_bimonth("11404") == "11402"
    assert prev_roc_bimonth("00102") is None

    for bad_dec in ("NaN", "Infinity", "-Infinity", "100000000000000", 1.5, True):
        with pytest.raises(ValueError):
            parse_bounded_decimal(bad_dec, field_name="amount")


def test_parameterized_route_collision_and_core_shadowing_rejected() -> None:
    rtr_a = APIRouter(prefix="/tw/pcol", dependencies=[Depends(RequirePluginEnabled("plug_x"))])
    rtr_b = APIRouter(prefix="/tw/pcol", dependencies=[Depends(RequirePluginEnabled("plug_y"))])

    @rtr_a.get("/{doc_id}", dependencies=[Depends(RequiresPermission("platform.plugin.read"))])
    async def get_x(doc_id: str) -> dict[str, str]:
        return {"id": doc_id}

    @rtr_b.get("/{other_id}", dependencies=[Depends(RequiresPermission("platform.plugin.read"))])
    async def get_y(other_id: str) -> dict[str, str]:
        return {"id": other_id}

    mx = PluginManifest(name="plug_x", version="1.0.0", title="X", description="", routers=(rtr_a,))
    my = PluginManifest(name="plug_y", version="1.0.0", title="Y", description="", routers=(rtr_b,))
    with pytest.raises(PluginLoadError, match="collides with plugin 'plug_x'"):
        loader.resolve_and_validate_plugins([mx, my])

    shadow_app = FastAPI()

    @shadow_app.get("/api/v1/items/{id}", dependencies=[Depends(Public())])
    async def core_item(id: str) -> dict[str, str]:
        return {"id": id}

    @shadow_app.get("/api/v1/items/{item_uuid}", dependencies=[Depends(Public())])
    async def plugin_shadow(item_uuid: str) -> dict[str, str]:
        return {"id": item_uuid}

    with pytest.raises(RuntimeError, match="Duplicate/shadowing application route"):
        _classify_routes_or_crash(shadow_app)


@pytest.mark.asyncio
async def test_cross_plugin_config_owner_isolation_and_fail_closed_gate(
    db_session: AsyncSession,
    client: AsyncClient,
) -> None:
    from app.core.plugins import plugin_config_context, resolve_plugin_config_or_raise
    from app.plugins.tw_reports.schemas import TwReportsPluginConfig
    from app.plugins.tw_tax.schemas import TwTaxPluginConfig

    co = await setup_company_with_admin(client, code="XPLG")
    r_en = await client.patch(
        "/api/v1/plugins/tw_reports",
        json={"is_enabled": True, "config": {"roc_year_format": False}},
        headers=co.headers,
    )
    assert r_en.status_code == 200

    # Active plugin_config_context owned by tw_tax must NOT leak into tw_reports resolution
    with (
        company_context(co.company_id),
        plugin_config_context(TwTaxPluginConfig(), plugin_name="tw_tax"),
    ):
        resolved = await resolve_plugin_config_or_raise(
            db_session, "tw_reports", TwReportsPluginConfig
        )
        assert isinstance(resolved, TwReportsPluginConfig)
        assert resolved.roc_year_format is False

    # Unwired HTTP gate fails closed with PluginDisabledError
    saved_gate = get_plugin_http_gate()
    set_plugin_http_gate(None)
    try:
        with company_context(co.company_id), pytest.raises(PluginDisabledError):
            await resolve_plugin_config_or_raise(db_session, "tw_reports", TwReportsPluginConfig)
    finally:
        set_plugin_http_gate(saved_gate)
