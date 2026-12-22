"""Integration tests for `platform.audit` capture, redaction, and completeness (ADR-020)."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.main  # noqa: F401  (wires composition-root ORM listener and explicit audit sink)
from app.core.audit import (
    AuditAction,
    AuditRequestMetadata,
    AuditSource,
    audit_request_context,
    suppress_orm_audit,
)
from app.core.authorization import ActorContext, actor_context
from app.core.db import Base
from app.core.exceptions import ActionDeniedError
from app.core.integration import BatchDataFormat, BatchEntityType
from app.core.tenancy import TenantScopedMixin, company_context
from app.modules.costing import service as costing_service
from app.modules.costing.models import ProductCostSummary
from app.modules.masterdata import service as masterdata_service
from app.modules.masterdata.models import Customer, Product, Uom
from app.modules.masterdata.schemas import CustomerCreate, CustomerUpdate
from app.platform.audit import capture as audit_capture
from app.platform.audit import service as audit_service
from app.platform.audit.models import AuditLog
from app.platform.audit.redaction import REDACTED_PLACEHOLDER, is_sensitive_key, redact_state
from app.platform.integration import batch as integration_batch
from app.platform.integration import service as integration_service
from app.platform.integration.schemas import WebhookEndpointCreate
from app.platform.permissions import service as permissions_service
from tests._auth_helpers import setup_company_with_admin


def test_every_tenant_scoped_model_is_explicitly_classified_for_audit() -> None:
    """Every `TenantScopedMixin` ORM table must belong to AUDITED or EXCLUDED disjointly."""
    tenant_tables = {
        str(getattr(mapper.class_, "__tablename__", ""))
        for mapper in Base.registry.mappers
        if issubclass(mapper.class_, TenantScopedMixin)
    }
    audited = set(audit_capture.AUDITED_ORM_TABLES)
    excluded = set(audit_capture.EXCLUDED_ORM_AUDIT_TABLES)
    assert audited.isdisjoint(excluded)
    assert tenant_tables == (audited | excluded)
    assert len(audited) == 44


def test_redaction_rules_and_safe_exceptions() -> None:
    assert is_sensitive_key("encrypted_api_secret") is True
    assert is_sensitive_key("signing_secret") is True
    assert is_sensitive_key("previous_signing_secret") is True
    assert is_sensitive_key("password_hash") is True
    assert is_sensitive_key("token_hash") is True
    assert is_sensitive_key("apiKey") is True
    assert is_sensitive_key("fernet_key") is True
    assert is_sensitive_key("hmac_key") is True
    assert is_sensitive_key("master_keys") is True
    assert is_sensitive_key("private_pem") is True
    assert is_sensitive_key("pfx_bundle") is True
    assert is_sensitive_key("pkcs12_data") is True
    assert is_sensitive_key("secret_prefix") is False
    assert is_sensitive_key("has_api_secret") is False
    assert is_sensitive_key("previous_secret_expires_at") is False

    redacted = redact_state(
        {
            "name": "Acme",
            "signing_secret": "whsec_raw_secret",
            "secret_prefix": "whsec_ra",
            "config": {
                "webhook_token": "tok_abc",
                "fernet_key": "raw-fernet",
                "hmac_key": "raw-hmac",
                "private_pem": "-----BEGIN...",
                "nested": [{"api_key": "k_123"}],
            },
            "amount": Decimal("42.500000"),
            "tags": {"beta", "alpha", 10},
            "frozen_tags": frozenset({"z", "a"}),
        }
    )
    assert redacted == {
        "name": "Acme",
        "signing_secret": REDACTED_PLACEHOLDER,
        "secret_prefix": "whsec_ra",
        "config": {
            "webhook_token": REDACTED_PLACEHOLDER,
            "fernet_key": REDACTED_PLACEHOLDER,
            "hmac_key": REDACTED_PLACEHOLDER,
            "private_pem": REDACTED_PLACEHOLDER,
            "nested": [{"api_key": REDACTED_PLACEHOLDER}],
        },
        "amount": "42.500000",
        "tags": ["alpha", "beta", 10],
        "frozen_tags": ["a", "z"],
    }

    # Determinism: set normalization yields identical order regardless of insertion order
    left = redact_state({"items": {"c", "a", "b", 2, 1}})
    right = redact_state({"items": {1, "b", 2, "c", "a"}})
    assert left == right


@pytest.mark.asyncio
async def test_orm_capture_create_update_delete_noop_and_rollback(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    co = await setup_company_with_admin(client, code="AUDORM")
    actor_id = uuid.uuid4()
    actor = ActorContext(
        user_id=actor_id,
        permission_codes=frozenset(
            {
                "masterdata.customer.create",
                "masterdata.customer.read",
                "masterdata.customer.update",
                "masterdata.customer.delete",
                "platform.audit.read",
            }
        ),
    )
    req_meta = AuditRequestMetadata(
        session_id=uuid.uuid4(),
        ip_address="198.51.100.12",
        user_agent="pytest-audit/1.0",
        request_id="req-orm-1",
    )

    with company_context(co.company_id), actor_context(actor), audit_request_context(req_meta):
        created = await masterdata_service.create_customer(
            db_session,
            CustomerCreate(
                code="AUD-C1",
                name="Original Customer",
                credit_limit=Decimal("1000"),
                currency_code="TWD",
            ),
        )

        # Savepoint rollback must NOT persist phantom audit entries
        try:
            async with db_session.begin_nested():
                db_session.add(
                    Customer(
                        company_id=co.company_id,
                        code="AUD-ROLLBACK",
                        name="Should Rollback",
                        currency_code="TWD",
                    )
                )
                await db_session.flush()
                raise RuntimeError("abort savepoint")
        except RuntimeError:
            pass

        # No-op update (no changed business fields) produces ZERO UPDATE audit logs
        await masterdata_service.update_customer(db_session, created.id, CustomerUpdate())

        # Substantive update captures before/after diff cleanly
        await masterdata_service.update_customer(
            db_session,
            created.id,
            CustomerUpdate(name="Renamed Customer", credit_limit=Decimal("2500")),
        )

        # Delete captures deleted entity snapshot
        await masterdata_service.delete_customer(db_session, created.id)

        listed = await audit_service.list_audit_logs(
            db_session, entity_type="customer", entity_id=str(created.id)
        )
        assert listed.total == 3
        actions = [item.action for item in listed.items]
        assert actions == [
            AuditAction.DELETE.value,
            AuditAction.UPDATE.value,
            AuditAction.CREATE.value,
        ]

        delete_log, update_log, create_log = listed.items
        assert all(item.hash_verified is True for item in listed.items)
        assert all(item.request_id == "req-orm-1" for item in listed.items)
        assert all(item.actor_id == actor_id for item in listed.items)
        assert create_log.before_state is None
        assert create_log.after_state is not None
        assert create_log.after_state["code"] == "AUD-C1"

        assert update_log.before_state is not None
        assert update_log.after_state is not None
        assert update_log.before_state["name"] == "Original Customer"
        assert update_log.after_state["name"] == "Renamed Customer"
        assert update_log.before_state["credit_limit"] == "1000.000000"
        assert update_log.after_state["credit_limit"] == "2500.000000"

        assert delete_log.before_state is not None
        assert delete_log.before_state["name"] == "Renamed Customer"
        assert delete_log.after_state is None

        # Verify savepoint-rolled-back entity left zero audit rows
        phantom = await audit_service.list_audit_logs(db_session, entity_type="customer")
        assert all(
            item.after_state is None or item.after_state.get("code") != "AUD-ROLLBACK"
            for item in phantom.items
        )


@pytest.mark.asyncio
async def test_compare_then_redact_on_webhook_and_tw_einvoice_secret_rotation(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    co = await setup_company_with_admin(client, code="AUDSEC")
    actor = ActorContext(
        user_id=uuid.uuid4(),
        permission_codes=frozenset(
            {
                "platform.integration.manage",
                "platform.integration.read",
                "platform.audit.read",
            }
        ),
    )
    with company_context(co.company_id), actor_context(actor):
        created_ep, raw_secret = await integration_service.create_webhook_endpoint(
            db_session,
            WebhookEndpointCreate(
                name="Audit Secret Hook",
                url="https://93.184.216.34/webhook",
                event_types=["sales.goods_shipped"],
            ),
        )
        rotated_ep, new_secret = await integration_service.rotate_webhook_endpoint_secret(
            db_session, created_ep.id
        )
        assert rotated_ep.secret_prefix != created_ep.secret_prefix or new_secret != raw_secret

        logs = await audit_service.list_audit_logs(
            db_session,
            entity_type="webhook_endpoint",
            entity_id=str(created_ep.id),
        )
        assert logs.total == 2
        upd_log, create_log = logs.items
        assert create_log.after_state is not None
        assert create_log.after_state["signing_secret"] == REDACTED_PLACEHOLDER
        assert raw_secret not in str(create_log.after_state)

        assert upd_log.action == AuditAction.UPDATE.value
        assert upd_log.before_state is not None
        assert upd_log.after_state is not None
        assert upd_log.before_state["signing_secret"] == REDACTED_PLACEHOLDER
        assert upd_log.after_state["signing_secret"] == REDACTED_PLACEHOLDER
        assert new_secret not in str(upd_log.after_state)

    # Verify tw_einvoice gateway secret rotation via HTTP API also redacts encrypted_api_secret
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
                "seller_name": "Audit Secret Co.",
                "gateway_mode": "mock_vac",
                "api_endpoint": "https://vac.example.tw/mig40",
                "api_secret": "very-secret-token-1",
            },
            headers=co.headers,
        )
    ).status_code == 200
    assert (
        await client.post("/api/v1/tw/einvoice/gateway-config/rotate-secret", headers=co.headers)
    ).status_code == 200

    gw_logs = (
        await client.get(
            "/api/v1/audit/logs",
            params={"entity_type": "tw_einvoice_gateway_config"},
            headers=co.headers,
        )
    ).json()["items"]
    assert len(gw_logs) == 2
    gw_upd, gw_create = gw_logs
    assert gw_create["action"] == AuditAction.CREATE.value
    assert gw_create["after_state"]["encrypted_api_secret"] == REDACTED_PLACEHOLDER
    assert gw_upd["action"] == AuditAction.UPDATE.value
    assert gw_upd["before_state"]["encrypted_api_secret"] == REDACTED_PLACEHOLDER
    assert gw_upd["after_state"]["encrypted_api_secret"] == REDACTED_PLACEHOLDER
    assert "very-secret-token-1" not in str(gw_logs)


@pytest.mark.asyncio
async def test_explicit_audit_events_for_sync_standard_cost_auth_and_batch_export(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    co = await setup_company_with_admin(client, code="AUDEXP")
    actor = ActorContext(
        user_id=uuid.uuid4(),
        permission_codes=frozenset(
            {
                "costing.adjustment.create",
                "platform.integration.read",
                "platform.audit.read",
            }
        ),
    )

    with company_context(co.company_id), actor_context(actor):
        uom = (await db_session.scalars(select(Uom).where(Uom.code == "EA"))).first()
        assert uom is not None
        prod = Product(
            company_id=co.company_id,
            sku="SYNC-AUD-01",
            name="Cost Sync Item",
            uom_id=uom.id,
            list_price=Decimal("100.000000"),
            standard_cost=Decimal("50.000000"),
            is_active=True,
        )
        db_session.add(prod)
        await db_session.flush()
        db_session.add(
            ProductCostSummary(
                company_id=co.company_id,
                product_id=prod.id,
                tracked_qty=Decimal("10.000000"),
                total_cost_value=Decimal("650.000000"),
                moving_avg_cost=Decimal("65.000000"),
            )
        )
        await db_session.flush()

        await costing_service.sync_standard_cost(db_session, prod.id)
        await db_session.commit()

        cost_logs = await audit_service.list_audit_logs(
            db_session,
            entity_type="product",
            entity_id=str(prod.id),
            source=AuditSource.SERVICE.value,
        )
        assert cost_logs.total == 1
        assert cost_logs.items[0].before_state == {"standard_cost": "50.000000"}
        assert cost_logs.items[0].after_state == {"standard_cost": "65.000000"}

        # Batch export emits explicit BATCH_EXPORT audit entry
        _, job = await integration_batch.export_batch_data(
            db_session, BatchEntityType.PRODUCT, data_format=BatchDataFormat.CSV
        )
        export_logs = await audit_service.list_audit_logs(
            db_session,
            action=AuditAction.BATCH_EXPORT.value,
            entity_id=str(job.id),
        )
        assert export_logs.total == 1
        assert export_logs.items[0].after_state == {
            "format": "CSV",
            "include_bom": False,
            "total_rows": 1,
        }

    # setup_company_with_admin logged in -> AUTH_LOGIN recorded; verify failed 401 does NOT log
    login_logs = (
        await client.get(
            "/api/v1/audit/logs",
            params={"action": AuditAction.AUTH_LOGIN.value},
            headers=co.headers,
        )
    ).json()["items"]
    assert len(login_logs) >= 1

    count_before_401 = (await client.get("/api/v1/audit/logs", headers=co.headers)).json()["total"]
    bad_login = await client.post(
        "/auth/login",
        json={"email": "nobody@example.com", "password": "wrong-password-123"},
    )
    assert bad_login.status_code == 401
    count_after_401 = (await client.get("/api/v1/audit/logs", headers=co.headers)).json()["total"]
    assert count_after_401 == count_before_401

    # Rotate session and logout emit AUTH_ROTATE_SESSION / AUTH_LOGOUT
    co_b = await setup_company_with_admin(client, code="AUDEXP2")
    with company_context(co_b.company_id):
        # Resolve current session for co_b
        token_raw = co_b.headers["Authorization"].split(" ", 1)[1]
        resolved = await permissions_service.resolve_actor(db_session, token_raw)
    rot_resp = await client.post("/auth/rotate", headers=co_b.headers)
    assert rot_resp.status_code == 200
    new_headers = {"Authorization": f"Bearer {rot_resp.json()['access_token']}"}
    rot_logs = (
        await client.get(
            "/api/v1/audit/logs",
            params={"action": AuditAction.AUTH_ROTATE_SESSION.value},
            headers=new_headers,
        )
    ).json()["items"]
    assert len(rot_logs) == 1
    assert rot_logs[0]["session_id"] == str(resolved.session_id)


@pytest.mark.asyncio
async def test_audit_service_enforces_permission_and_suppress_context(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    co = await setup_company_with_admin(client, code="AUDPERM")
    no_perm = ActorContext(user_id=uuid.uuid4(), permission_codes=frozenset())
    with (
        company_context(co.company_id),
        actor_context(no_perm),
        pytest.raises(ActionDeniedError, match="platform.audit.read"),
    ):
        await audit_service.list_audit_logs(db_session)

    # suppress_orm_audit suppresses ORM capture inside explicit maintenance block
    with company_context(co.company_id):
        with suppress_orm_audit():
            db_session.add(
                Customer(
                    company_id=co.company_id,
                    code="SUPP-01",
                    name="Suppressed Customer",
                    currency_code="TWD",
                )
            )
            await db_session.commit()
        rows = list(
            (
                await db_session.scalars(
                    select(AuditLog).where(AuditLog.company_id == co.company_id)
                )
            ).all()
        )
        assert all(r.after_state is None or r.after_state.get("code") != "SUPP-01" for r in rows)


def test_redaction_hardening_depth_mapping_bytes_keys_and_urls() -> None:
    """H-3 / M-2 / L-1: depth cap fail-closed, bytearray/Mapping/Enum, dotted/infix keys, URLs."""
    from enum import Enum
    from types import MappingProxyType

    class _Color(str, Enum):
        RED = "red"

    # M-2: dotted keys, infix *_key_*, acronym CamelCase, and new sensitive tokens
    for secret_key in (
        "custom_data.password",
        "auth.secret",
        "gateway.api_key",
        "private_key_pem",
        "api_key_value",
        "signing_key_v1",
        "PRIVATEKey",
        "JWTKey",
        "jwt_payload",
        "bearer_header",
        "session_cookie",
        "postgres_dsn",
        "database_url",
        "connection_string",
        "tw_encrypted_blob",
    ):
        assert is_sensitive_key(secret_key), f"Expected sensitive key: {secret_key}"

    for safe_key in (
        "secret_prefix",
        "has_api_secret",
        "previous_secret_expires_at",
        "field_key",
        "idempotency_key",
        "api_endpoint",
        "primary_key",
    ):
        assert not is_sensitive_key(safe_key), f"Unexpected redaction of safe key: {safe_key}"

    # H-3: deeply nested dict (>= 16 levels) fails closed with REDACTED_PLACEHOLDER
    deep: dict[str, object] = {"password": "super-secret-value"}
    for _ in range(18):
        deep = {"nest": deep}
    redacted_deep = redact_state(deep)
    assert redacted_deep is not None
    assert "super-secret-value" not in str(redacted_deep)

    # H-3 & L-1: bytearray, memoryview, MappingProxyType, (str, Enum), and URL secrets
    payload = {
        "buf": bytearray(b"secret-bytes"),
        "mv": memoryview(b"more-secret-bytes"),
        "ro": MappingProxyType({"api_key_value": "k-123", "ok": "yes"}),
        "color": _Color.RED,
        "webhook_url": "https://user:s3cr3t@hooks.example.com/cb?token=abc&safe=1&sig=xyz",
        "plain_url": "https://hooks.example.com/cb?safe=1",
    }
    cleaned = redact_state(payload)
    assert cleaned is not None
    assert cleaned["buf"] == REDACTED_PLACEHOLDER
    assert cleaned["mv"] == REDACTED_PLACEHOLDER
    assert cleaned["ro"] == {"api_key_value": REDACTED_PLACEHOLDER, "ok": "yes"}
    assert type(cleaned["color"]) is str
    assert cleaned["color"] == "red"
    assert "s3cr3t" not in str(cleaned["webhook_url"])
    assert "abc" not in str(cleaned["webhook_url"])
    assert "xyz" not in str(cleaned["webhook_url"])
    assert "safe=1" in str(cleaned["webhook_url"])
    assert cleaned["plain_url"] == "https://hooks.example.com/cb?safe=1"


@pytest.mark.asyncio
async def test_create_snapshot_captures_child_parent_fks_and_defaults_and_multiflush_diff(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """H-2 & M-3: parent FKs + column defaults on CREATE; no false null on multi-flush."""
    from app.modules.masterdata.models import Account, AccountType
    from app.modules.sales.models import SalesOrder, SalesOrderLine, SalesOrderStatus

    co = await setup_company_with_admin(client, code="AUDFK")
    actor = ActorContext(
        user_id=uuid.uuid4(),
        permission_codes=frozenset({"platform.audit.read"}),
    )

    with company_context(co.company_id), actor_context(actor):
        uom = (await db_session.scalars(select(Uom).where(Uom.code == "EA"))).first()
        assert uom is not None
        cust = Customer(
            company_id=co.company_id,
            code="FK-C1",
            name="FK Customer",
            currency_code="TWD",
        )
        prod = Product(
            company_id=co.company_id,
            sku="FK-P1",
            name="FK Product",
            uom_id=uom.id,
            list_price=Decimal("100.000000"),
            standard_cost=Decimal("50.000000"),
        )
        db_session.add_all([cust, prod])
        await db_session.flush()

        # M-3: Flush 2 mutating a server_default NOT NULL column (`payment_terms_days`),
        # plus mutating an expired/unloaded NOT NULL column must NEVER fabricate None.
        cust.payment_terms_days = 45
        await db_session.flush()
        db_session.expire(cust, ["payment_terms_days"])
        cust.payment_terms_days = 60
        await db_session.flush()

        # H-2: Parent + child lines created via relationship assignment without child.order_id set
        so = SalesOrder(
            company_id=co.company_id,
            order_no="SO-FK-0001",
            customer_id=cust.id,
            currency_code="TWD",
            status=SalesOrderStatus.DRAFT,
            total=Decimal("200.000000"),
        )
        so.lines = [
            SalesOrderLine(
                company_id=co.company_id,
                line_no=1,
                product_id=prod.id,
                uom_id=uom.id,
                qty=Decimal("2.000000"),
                unit_price=Decimal("100.000000"),
                amount=Decimal("200.000000"),
            )
        ]
        # Account omits is_active (Python scalar default=True)
        acct = Account(
            company_id=co.company_id,
            code="9910",
            name="Default Check Account",
            type=AccountType.EXPENSE,
        )
        db_session.add_all([so, acct])
        await db_session.commit()

        line_logs = await audit_service.list_audit_logs(
            db_session, entity_type="sales_order_line", action=AuditAction.CREATE.value
        )
        assert line_logs.total == 1
        assert line_logs.items[0].after_state is not None
        assert line_logs.items[0].after_state.get("order_id") == str(so.id)

        acct_logs = await audit_service.list_audit_logs(
            db_session, entity_type="account", entity_id=str(acct.id)
        )
        assert acct_logs.total == 1
        assert acct_logs.items[0].after_state is not None
        assert acct_logs.items[0].after_state.get("is_active") is True

        cust_updates = await audit_service.list_audit_logs(
            db_session,
            entity_type="customer",
            entity_id=str(cust.id),
            action=AuditAction.UPDATE.value,
        )
        assert cust_updates.total == 2
        by_after = {
            (row.after_state or {}).get("payment_terms_days"): row for row in cust_updates.items
        }
        assert by_after[45].before_state == {"payment_terms_days": 30}
        assert "payment_terms_days" not in (by_after[60].before_state or {})


@pytest.mark.asyncio
async def test_multi_company_switch_logout_all_and_cli_revoke_isolation(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """H-4 & H-5: tenant-safe switch_company, per-tenant logout_all & CLI revoke_user_sessions."""
    from app.cli import manage_sessions
    from app.platform.permissions.models import User, UserCompanyRole

    co_a = await setup_company_with_admin(client, code="SW_A")
    co_b = await setup_company_with_admin(client, code="SW_B")

    # Create a dual-company user entitled to both co_a and co_b
    dual_email = f"dual_{uuid.uuid4().hex[:6]}@example.com"
    dual_pw = "dualpassword123"
    user = await permissions_service.add_user_with_grant(
        db_session,
        email=dual_email,
        password=dual_pw,
        company_id=co_a.company_id,
        role_code="admin",
    )
    db_session.add(
        UserCompanyRole(
            user_id=user.id,
            company_id=co_b.company_id,
            role_code="admin",
        )
    )
    await db_session.commit()

    # Login to co_a, switch to co_b -> co_b MUST NOT see co_a.company_id; co_a MUST log outbound
    login_a = await client.post(
        "/auth/login",
        json={"email": dual_email, "password": dual_pw, "company_id": str(co_a.company_id)},
    )
    assert login_a.status_code == 200
    tok_a = login_a.json()["access_token"]
    sw_resp = await client.post(
        "/auth/switch-company",
        json={"company_id": str(co_b.company_id)},
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert sw_resp.status_code == 200

    sw_logs_a = (
        await client.get(
            "/api/v1/audit/logs",
            params={"action": AuditAction.AUTH_SWITCH_COMPANY.value},
            headers=co_a.headers,
        )
    ).json()["items"]
    sw_logs_b = (
        await client.get(
            "/api/v1/audit/logs",
            params={"action": AuditAction.AUTH_SWITCH_COMPANY.value},
            headers=co_b.headers,
        )
    ).json()["items"]
    assert len(sw_logs_a) == 1
    assert sw_logs_a[0]["before_state"]["direction"] == "outbound"
    assert str(co_b.company_id) not in str(sw_logs_a[0])
    assert len(sw_logs_b) == 1
    assert sw_logs_b[0]["after_state"]["direction"] == "inbound"
    assert str(co_a.company_id) not in str(sw_logs_b[0])

    # Open a second session in co_a, then call /auth/logout-all from co_b session
    login_a2 = await client.post(
        "/auth/login",
        json={"email": dual_email, "password": dual_pw, "company_id": str(co_a.company_id)},
    )
    assert login_a2.status_code == 200
    lo_all = await client.post("/auth/logout-all", headers={"Authorization": f"Bearer {tok_a}"})
    assert lo_all.status_code == 204

    lo_a = (
        await client.get(
            "/api/v1/audit/logs",
            params={"action": AuditAction.AUTH_LOGOUT_ALL.value},
            headers=co_a.headers,
        )
    ).json()["items"]
    lo_b = (
        await client.get(
            "/api/v1/audit/logs",
            params={"action": AuditAction.AUTH_LOGOUT_ALL.value},
            headers=co_b.headers,
        )
    ).json()["items"]
    assert len(lo_a) == 1
    assert lo_a[0]["after_state"] == {"revoked_sessions": 1}
    assert len(lo_b) == 1
    assert lo_b[0]["after_state"] == {"revoked_sessions": 1}

    # H-5: CLI manage_sessions revoke-user writes per-company CLI audit logs
    login_cli_a = await client.post(
        "/auth/login",
        json={"email": dual_email, "password": dual_pw, "company_id": str(co_a.company_id)},
    )
    assert login_cli_a.status_code == 200
    assert await manage_sessions._amain(["revoke-user", "--email", dual_email], dispose=False) == 0

    cli_logs = (
        await client.get(
            "/api/v1/audit/logs",
            params={"action": AuditAction.AUTH_LOGOUT_ALL.value, "source": AuditSource.CLI.value},
            headers=co_a.headers,
        )
    ).json()["items"]
    assert len(cli_logs) == 1
    assert cli_logs[0]["actor_is_system"] is True
    assert cli_logs[0]["after_state"] == {"reason": "operator_revoke", "revoked_sessions": 1}
    assert isinstance(user, User)


@pytest.mark.asyncio
async def test_integrity_keyset_pagination_validation_and_date_filters(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """M-1 & M-5: batch_size >= 1, keyset pagination, inverted dates, naive UTC filter."""
    from datetime import UTC, datetime, timedelta

    from app.core.exceptions import DomainValidationError

    co = await setup_company_with_admin(client, code="AUDKEY")
    actor = ActorContext(
        user_id=uuid.uuid4(),
        permission_codes=frozenset({"platform.audit.read"}),
    )

    with company_context(co.company_id), actor_context(actor):
        for i in range(5):
            db_session.add(
                Customer(
                    company_id=co.company_id,
                    code=f"KS-{i}",
                    name=f"Keyset Cust {i}",
                    currency_code="TWD",
                )
            )
        await db_session.commit()

        with pytest.raises(DomainValidationError, match="batch_size"):
            await audit_service.verify_company_audit_integrity(db_session, batch_size=0)

        # Multi-page keyset verification across batch_size=2 checks every row cleanly
        report = await audit_service.verify_company_audit_integrity(db_session, batch_size=2)
        assert report.is_valid is True
        assert report.total_checked >= 5
        assert report.valid_count == report.total_checked

        # Inverted date range fails closed with DomainValidationError
        now_utc = datetime.now(UTC)
        with pytest.raises(DomainValidationError, match="occurred_from"):
            await audit_service.list_audit_logs(
                db_session,
                occurred_from=now_utc + timedelta(hours=1),
                occurred_to=now_utc - timedelta(hours=1),
            )

        # Naive UTC timestamps match UTC rows without host-timezone shift
        naive_from = (now_utc - timedelta(minutes=5)).replace(tzinfo=None)
        naive_to = (now_utc + timedelta(minutes=5)).replace(tzinfo=None)
        res = await audit_service.list_audit_logs(
            db_session,
            entity_type="customer",
            occurred_from=naive_from,
            occurred_to=naive_to,
        )
        assert res.total == 5
