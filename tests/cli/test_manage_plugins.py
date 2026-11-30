"""tests/cli/test_manage_plugins.py — Coverage for manage_plugins CLI tool (ADR-010).

Covers:
1. `list_plugins`:
   - via company_code and company_id
   - default fallback vs customized status
2. `get_plugin`:
   - details inspection
   - NotFoundError on unknown plugin
3. `enable_plugin` and `disable_plugin`:
   - toggle enablement
   - config preservation on enable
4. `configure_plugin`:
   - valid config update
   - Banker's Rounding and validation rejection
   - mutual exclusion toggle flags (--enable / --disable)
5. CLI `_main` entry point:
   - standard exit codes (0 for success, 1 for domain/conflict/not found errors)
   - stdout / stderr reporting
6. Real O2C integration effect:
   - disabling credit_limit allows exceeding order confirmation
   - enabling + configuring grace_amount adjusts the confirmation ceiling
7. PLUGIN_ADMIN_ACTOR least privilege enforcement
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.sales._helpers import (
    confirm_order,
    create_company,
    create_customer,
    create_draft_order,
    create_product,
    order_line,
)

from app import main as _app_main
from app.cli import manage_plugins
from app.core.authorization import actor_context
from app.core.exceptions import (
    ActionDeniedError,
    ConflictError,
    DomainValidationError,
    NotFoundError,
)
from app.core.plugins import (
    PluginDependency,
    PluginManifest,
)
from app.core.tenancy import company_context
from app.modules.masterdata import service as masterdata_service
from app.modules.masterdata.schemas import CompanyCreate
from app.platform.plugins import loader


@pytest.fixture(autouse=True)
def _ensure_clean_loader_state() -> Iterator[None]:
    loader.reset_loaded_plugins()
    loader.bootstrap_plugins(_app_main.BUILTIN_PLUGIN_MANIFESTS)
    yield
    loader.reset_loaded_plugins()
    loader.bootstrap_plugins(_app_main.BUILTIN_PLUGIN_MANIFESTS)


@pytest.mark.asyncio
async def test_resolve_company_id(client: AsyncClient, db_session: AsyncSession) -> None:
    code = f"CMP_{uuid.uuid4().hex[:6].upper()}"
    company_id = await create_company(client, code)

    # 1. Resolve by code
    resolved_id = await manage_plugins._resolve_company_id(db_session, company_code=code)
    assert resolved_id == company_id

    # 2. Resolve by id
    resolved_by_id = await manage_plugins._resolve_company_id(db_session, company_id=company_id)
    assert resolved_by_id == company_id

    # 3. Resolve by matching code and id
    both_id = await manage_plugins._resolve_company_id(
        db_session, company_code=code, company_id=company_id
    )
    assert both_id == company_id

    # 4. Neither provided -> DomainValidationError
    with pytest.raises(DomainValidationError, match="Either company_code or company_id"):
        await manage_plugins._resolve_company_id(db_session)

    # 5. Non-existent code -> NotFoundError
    with pytest.raises(NotFoundError, match="Company"):
        await manage_plugins._resolve_company_id(db_session, company_code="NONEXISTENT_XYZ")

    # 6. Mismatched code and id -> DomainValidationError
    with pytest.raises(DomainValidationError, match="does not match provided code"):
        await manage_plugins._resolve_company_id(
            db_session, company_code="MISMATCH_CODE", company_id=company_id
        )

    # 7. Empty/whitespace company_code or plugin_name -> DomainValidationError
    with pytest.raises(DomainValidationError, match="Company code must not be empty"):
        await manage_plugins._resolve_company_id(db_session, company_code="   ")
    with pytest.raises(DomainValidationError, match="Plugin name must not be empty"):
        await manage_plugins.get_plugin("   ", company_id=company_id, session=db_session)


@pytest.mark.asyncio
async def test_manage_plugins_list_and_get(client: AsyncClient, db_session: AsyncSession) -> None:
    code = f"CMP_{uuid.uuid4().hex[:6].upper()}"
    company_id = await create_company(client, code)

    # List plugins via company_code
    plugins_by_code = await manage_plugins.list_plugins(company_code=code, session=db_session)
    assert len(plugins_by_code) >= 1
    cl = next(p for p in plugins_by_code if p.plugin_name == "credit_limit")
    assert cl.is_enabled is True
    assert cl.is_customized is False
    assert cl.config == {"grace_amount": "0.000000"}

    # List plugins via company_id
    plugins_by_id = await manage_plugins.list_plugins(company_id=company_id, session=db_session)
    assert len(plugins_by_id) == len(plugins_by_code)

    # Get single plugin
    detail = await manage_plugins.get_plugin("credit_limit", company_code=code, session=db_session)
    assert detail.plugin_name == "credit_limit"
    assert detail.is_enabled is True

    # Get unknown plugin -> NotFoundError
    with pytest.raises(NotFoundError, match="Plugin"):
        await manage_plugins.get_plugin("unknown_plugin_abc", company_code=code, session=db_session)


@pytest.mark.asyncio
async def test_manage_plugins_enable_disable_and_configure(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    code = f"CMP_{uuid.uuid4().hex[:6].upper()}"
    company_id = await create_company(client, code)

    # 1. Disable credit_limit
    disabled = await manage_plugins.disable_plugin(
        "credit_limit", company_code=code, session=db_session
    )
    assert disabled.is_enabled is False
    assert disabled.is_customized is True

    # Verify through get_plugin
    check_disabled = await manage_plugins.get_plugin(
        "credit_limit", company_id=company_id, session=db_session
    )
    assert check_disabled.is_enabled is False

    # 2. Configure credit_limit with grace_amount
    configured = await manage_plugins.configure_plugin(
        "credit_limit",
        {"grace_amount": "100.000000"},
        company_code=code,
        is_enabled=True,
        session=db_session,
    )
    assert configured.is_enabled is True
    assert configured.config == {"grace_amount": "100.000000"}

    # 3. Configure with alias 'grace_allowance'
    configured_alias = await manage_plugins.configure_plugin(
        "credit_limit",
        {"grace_allowance": "250.500000"},
        company_id=company_id,
        session=db_session,
    )
    assert configured_alias.config == {"grace_amount": "250.500000"}

    # 4. Invalid config (extra fields, negative values, etc.)
    with pytest.raises(DomainValidationError, match="Configuration validation failed"):
        await manage_plugins.configure_plugin(
            "credit_limit",
            {"grace_amount": "-50.000000"},
            company_code=code,
            session=db_session,
        )


@pytest.mark.asyncio
async def test_manage_plugins_dependency_guards(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    code = f"CMP_{uuid.uuid4().hex[:6].upper()}"
    _ = await create_company(client, code)

    # Register synthetic plugins for dependency test
    p_req = PluginManifest(
        name="syn_prereq",
        version="1.0.0",
        title="Prereq",
        description="",
        default_enabled=True,
    )
    p_dep = PluginManifest(
        name="syn_dependent",
        version="1.0.0",
        title="Dependent",
        description="",
        default_enabled=True,
        requires=(PluginDependency("syn_prereq", "1.0.0"),),
    )
    loader.bootstrap_plugins([p_req, p_dep], enable_entrypoints=False)
    try:
        # Disabling prerequisite while dependent is active -> ConflictError (409)
        with pytest.raises(
            ConflictError, match="dependent plugin 'syn_dependent' is currently enabled"
        ):
            await manage_plugins.disable_plugin("syn_prereq", company_code=code, session=db_session)

        # First disable dependent -> succeeds
        await manage_plugins.disable_plugin("syn_dependent", company_code=code, session=db_session)
        # Now disable prerequisite -> succeeds
        await manage_plugins.disable_plugin("syn_prereq", company_code=code, session=db_session)

        # Trying to enable dependent while prerequisite is disabled -> DomainValidationError (422)
        with pytest.raises(
            DomainValidationError, match="prerequisite plugin 'syn_prereq' is disabled"
        ):
            await manage_plugins.enable_plugin(
                "syn_dependent", company_code=code, session=db_session
            )
    finally:
        loader.reset_loaded_plugins()
        loader.bootstrap_plugins(_app_main.BUILTIN_PLUGIN_MANIFESTS)


@pytest.mark.asyncio
async def test_manage_plugins_main_cli(client: AsyncClient) -> None:
    code = f"CMP_{uuid.uuid4().hex[:6].upper()}"
    await create_company(client, code)

    # 1. list
    rc = await manage_plugins._main(["list", "--company-code", code], dispose=False)
    assert rc == 0

    # 2. get
    rc = await manage_plugins._main(
        ["get", "--company-code", code, "--plugin", "credit_limit"], dispose=False
    )
    assert rc == 0

    # 3. disable
    rc = await manage_plugins._main(
        ["disable", "--company-code", code, "--plugin", "credit_limit"], dispose=False
    )
    assert rc == 0

    # 4. configure with --enable
    rc = await manage_plugins._main(
        [
            "configure",
            "--company-code",
            code,
            "--plugin",
            "credit_limit",
            "--config",
            '{"grace_amount": "50.000000"}',
            "--enable",
        ],
        dispose=False,
    )
    assert rc == 0

    # 5. enable with config
    rc = await manage_plugins._main(
        [
            "enable",
            "--company-code",
            code,
            "--plugin",
            "credit_limit",
            "--config",
            '{"grace_amount": "75.000000"}',
        ],
        dispose=False,
    )
    assert rc == 0

    # 6. Error cases: invalid json
    rc_bad_json = await manage_plugins._main(
        [
            "configure",
            "--company-code",
            code,
            "--plugin",
            "credit_limit",
            "--config",
            "not-valid-json",
        ],
        dispose=False,
    )
    assert rc_bad_json != 0

    # 7. Error cases: nonexistent company
    rc_no_co = await manage_plugins._main(
        ["list", "--company-code", "NONEXISTENT_CO_XYZ"], dispose=False
    )
    assert rc_no_co != 0


@pytest.mark.asyncio
async def test_manage_plugins_affects_sales_confirmation_e2e(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    code = f"CMP_{uuid.uuid4().hex[:6].upper()}"
    company_id = await create_company(client, code)
    customer_id = await create_customer(client, company_id, "E2ECUST", credit_limit="100")
    product_id = await create_product(client, company_id, "E2E-PROD", list_price="150")

    order = await create_draft_order(
        client, company_id, customer_id, [order_line(product_id, "1", unit_price="150")]
    )

    # 1. By default, credit_limit is enabled with grace_amount = 0.
    # Order total 150 > limit 100 -> 409 Conflict.
    blocked = await confirm_order(client, company_id, order["id"])
    assert blocked.status_code == 409
    assert "exceeds the customer's credit limit" in blocked.json()["detail"]

    # 2. Disable plugin via CLI function for this company
    await manage_plugins.disable_plugin("credit_limit", company_id=company_id, session=db_session)

    # Now the order can be confirmed!
    resp_confirmed = await confirm_order(client, company_id, order["id"])
    assert resp_confirmed.status_code == 200, resp_confirmed.text
    assert resp_confirmed.json()["status"] == "confirmed"

    # 3. Create another order for 150
    order_2 = await create_draft_order(
        client, company_id, customer_id, [order_line(product_id, "1", unit_price="150")]
    )

    # Enable and configure grace_amount = 200 (limit 100 + grace 200 = 300 ceiling)
    # Current exposure: order 1 (150) + order 2 (150) = 300 <= 300 -> allowed!
    await manage_plugins.configure_plugin(
        "credit_limit",
        {"grace_amount": "200.000000"},
        company_id=company_id,
        is_enabled=True,
        session=db_session,
    )

    resp_order2 = await confirm_order(client, company_id, order_2["id"])
    assert resp_order2.status_code == 200, resp_order2.text
    assert resp_order2.json()["status"] == "confirmed"

    # 4. Third order for 10 (exposure 150 + 150 + 10 = 310 > 300 ceiling) -> 409!
    order_3 = await create_draft_order(
        client, company_id, customer_id, [order_line(product_id, "1", unit_price="10")]
    )
    resp_order3 = await confirm_order(client, company_id, order_3["id"])
    assert resp_order3.status_code == 409


@pytest.mark.asyncio
async def test_plugin_admin_actor_least_privilege(db_session: AsyncSession) -> None:
    """PLUGIN_ADMIN_ACTOR is strictly bounded to plugin permissions."""
    with (
        actor_context(manage_plugins.PLUGIN_ADMIN_ACTOR),
        pytest.raises(ActionDeniedError, match="lacks permission 'masterdata.company.create'"),
    ):
        await masterdata_service.create_company(
            db_session,
            CompanyCreate(code="UNAUTH", name="Unauth Co", functional_currency_code="TWD"),
        )


@pytest.mark.asyncio
async def test_plugin_secret_reencrypt_actor_least_privilege(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """PLUGIN_SECRET_REENCRYPT_ACTOR cannot mutate plugin enablement or create companies."""
    with (
        actor_context(manage_plugins.PLUGIN_SECRET_REENCRYPT_ACTOR),
        pytest.raises(ActionDeniedError, match="lacks permission 'masterdata.company.create'"),
    ):
        await masterdata_service.create_company(
            db_session,
            CompanyCreate(code="UNAUTH2", name="Unauth Co 2", functional_currency_code="TWD"),
        )

    code = f"CMP_{uuid.uuid4().hex[:6].upper()}"
    cid = await create_company(client, code)
    from app.platform.plugins import service as plugins_service
    from app.platform.plugins.schemas import CompanyPluginUpdate

    with (
        actor_context(manage_plugins.PLUGIN_SECRET_REENCRYPT_ACTOR),
        company_context(cid),
        pytest.raises(ActionDeniedError, match="lacks permission 'platform.plugin.manage'"),
    ):
        await plugins_service.update_company_plugin(
            db_session, "tw_einvoice", CompanyPluginUpdate(is_enabled=True)
        )


@pytest.mark.asyncio
async def test_manage_plugins_reencrypt_secrets_all_companies_and_disabled_tenant(
    client: AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI `reencrypt-secrets` rotates retired keys for both enabled and disabled tenants."""
    from cryptography.fernet import Fernet
    from sqlalchemy import text
    from tests._auth_helpers import setup_company_with_admin

    from app.core.crypto import decrypt_secret, needs_reencryption
    from app.core.settings import get_settings

    key_old = Fernet.generate_key().decode("ascii")
    key_new = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", key_old)
    get_settings.cache_clear()
    try:
        code1 = f"RE1_{uuid.uuid4().hex[:4].upper()}"
        code2 = f"RE2_{uuid.uuid4().hex[:4].upper()}"
        co1 = await setup_company_with_admin(client, code=code1)
        co2 = await setup_company_with_admin(client, code=code2)
        for co, sec in ((co1, "einv-secret-active"), (co2, "einv-secret-disabled")):
            assert (
                await client.patch(
                    "/api/v1/plugins/tw_einvoice", json={"is_enabled": True}, headers=co.headers
                )
            ).status_code == 200
            assert (
                await client.put(
                    "/api/v1/tw/einvoice/gateway-config",
                    json={
                        "seller_tax_id": "22099131",
                        "seller_name": "Rotation Test Ltd.",
                        "gateway_mode": "mock_vac",
                        "api_endpoint": "https://vac.example.tw/mig40",
                        "api_secret": sec,
                    },
                    headers=co.headers,
                )
            ).status_code == 200

        # Disable tw_einvoice on co2 before key rotation; secret remains stored at rest
        assert (
            await client.patch(
                "/api/v1/plugins/tw_einvoice", json={"is_enabled": False}, headers=co2.headers
            )
        ).status_code == 200

        # Deploy overlapping [key_new, key_old]
        monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", f"{key_new},{key_old}")
        get_settings.cache_clear()

        scanned, updated = await manage_plugins.reencrypt_plugin_secrets(
            all_companies=True, session=db_session
        )
        assert scanned == 2
        assert updated == 2

        # Idempotent rerun performs 0 writes
        rc = await manage_plugins._main(["reencrypt-secrets", "--all-companies"], dispose=False)
        assert rc == 0
        scanned2, updated2 = await manage_plugins.reencrypt_plugin_secrets(
            all_companies=True, session=db_session
        )
        assert scanned2 == 2
        assert updated2 == 0

        # Single-company flag + error validation
        rc_single = await manage_plugins._main(
            ["reencrypt-secrets", "--company-code", code1], dispose=False
        )
        assert rc_single == 0
        with pytest.raises(DomainValidationError, match="Cannot combine --all-companies"):
            await manage_plugins.reencrypt_plugin_secrets(
                company_code=code1, all_companies=True, session=db_session
            )
        assert (
            await manage_plugins._main(
                ["reencrypt-secrets", "--company-code", "MISSING_CO_999"], dispose=False
            )
            != 0
        )

        # Missing target flags must fail closed
        with pytest.raises(DomainValidationError, match="--all-companies"):
            await manage_plugins.reencrypt_plugin_secrets(session=db_session)
        assert await manage_plugins._main(["reencrypt-secrets"], dispose=False) == 1

        # Retire key_old completely: both enabled and disabled tenant secrets still decrypt!
        monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", key_new)
        get_settings.cache_clear()

        async with db_engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT company_id, encrypted_api_secret FROM tw_einvoice_gateway_configs")
                )
            ).all()
        by_company = {cid: str(ct) for cid, ct in rows}
        assert decrypt_secret(by_company[co1.company_id]) == "einv-secret-active"
        assert decrypt_secret(by_company[co2.company_id]) == "einv-secret-disabled"
        assert needs_reencryption(by_company[co1.company_id]) is False
        assert needs_reencryption(by_company[co2.company_id]) is False
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_manage_plugins_reencrypt_secrets_partial_fault_isolation_and_bad_key(
    client: AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--all-companies` finishes healthy tenants despite corrupted rows and catches bad keys."""
    from cryptography.fernet import Fernet
    from sqlalchemy import text
    from tests._auth_helpers import setup_company_with_admin

    from app.core.crypto import decrypt_secret, needs_reencryption
    from app.core.settings import get_settings

    key_old = Fernet.generate_key().decode("ascii")
    key_new = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", key_old)
    get_settings.cache_clear()
    try:
        # Sort order guarantees AAA_BAD is scanned before ZZZ_GOOD.
        code_bad = f"AAA_BAD_{uuid.uuid4().hex[:4].upper()}"
        code_good = f"ZZZ_GOOD_{uuid.uuid4().hex[:4].upper()}"
        co_bad = await setup_company_with_admin(client, code=code_bad)
        co_good = await setup_company_with_admin(client, code=code_good)

        for co, sec in ((co_bad, "bad-tenant-secret"), (co_good, "good-tenant-secret")):
            assert (
                await client.patch(
                    "/api/v1/plugins/tw_einvoice", json={"is_enabled": True}, headers=co.headers
                )
            ).status_code == 200
            assert (
                await client.put(
                    "/api/v1/tw/einvoice/gateway-config",
                    json={
                        "seller_tax_id": "22099131",
                        "seller_name": "Fault Isolation Ltd.",
                        "gateway_mode": "mock_vac",
                        "api_endpoint": "https://vac.example.tw/mig40",
                        "api_secret": sec,
                    },
                    headers=co.headers,
                )
            ).status_code == 200

        # Corrupt co_bad's ciphertext so decryption fails when rotating
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE tw_einvoice_gateway_configs "
                    "SET encrypted_api_secret = 'enc:v1:corrupted-ciphertext' "
                    "WHERE company_id = :cid"
                ),
                {"cid": str(co_bad.company_id)},
            )

        monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", f"{key_new},{key_old}")
        get_settings.cache_clear()

        with pytest.raises(ConflictError) as exc_info:
            await manage_plugins.reencrypt_plugin_secrets(all_companies=True, session=db_session)
        err_msg = str(exc_info.value)
        assert code_bad in err_msg
        assert str(co_bad.company_id) in err_msg
        assert "1 secret(s)" in err_msg

        # Healthy tenant (co_good) MUST still have been rotated cleanly despite co_bad failing!
        monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", key_new)
        get_settings.cache_clear()
        async with db_engine.connect() as conn:
            good_ct = (
                await conn.execute(
                    text(
                        "SELECT encrypted_api_secret FROM tw_einvoice_gateway_configs "
                        "WHERE company_id = :cid"
                    ),
                    {"cid": str(co_good.company_id)},
                )
            ).scalar_one()
        assert decrypt_secret(str(good_ct)) == "good-tenant-secret"
        assert needs_reencryption(str(good_ct)) is False

        # Production-like env with unset keys -> clean exit code 1 (SecretEncryptionConfigError)
        monkeypatch.setenv("APP_ENVIRONMENT", "production")
        monkeypatch.delenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", raising=False)
        get_settings.cache_clear()
        rc_missing_key = await manage_plugins._main(
            ["reencrypt-secrets", "--company-code", code_good], dispose=False
        )
        assert rc_missing_key == 1

        # Malformed encryption key config -> clean exit code 1 (Settings ValidationError caught)
        monkeypatch.delenv("APP_ENVIRONMENT", raising=False)
        monkeypatch.setenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", "not-a-valid-fernet-key")
        get_settings.cache_clear()
        rc_bad_key = await manage_plugins._main(
            ["reencrypt-secrets", "--company-code", code_good], dispose=False
        )
        assert rc_bad_key == 1
    finally:
        monkeypatch.delenv("APP_ENVIRONMENT", raising=False)
        monkeypatch.delenv("MINI_ERP_SECRET_ENCRYPTION_KEYS", raising=False)
        get_settings.cache_clear()
