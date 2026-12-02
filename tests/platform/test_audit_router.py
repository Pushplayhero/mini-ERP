"""HTTP router, export formula-safety, and cross-tenant isolation tests for `platform.audit`."""

from __future__ import annotations

import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditAction, AuditEventSpec, AuditSource, record_audit_event
from app.core.tenancy import company_context
from tests._auth_helpers import setup_company_with_admin
from tests.platform.permissions._helpers import (
    create_role_without_permissions,
    create_user_with_role,
)


@pytest.mark.asyncio
async def test_audit_router_filtering_isolation_and_export_security(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    co_a = await setup_company_with_admin(client, code="AUDA")
    co_b = await setup_company_with_admin(client, code="AUDB")

    # Seed formula-like entity payload under co_a to verify CSV formula neutralization
    cust_resp = await client.post(
        "/api/v1/customers",
        json={"code": "F-01", "name": '=HYPERLINK("http://evil.example")', "currency_code": "TWD"},
        headers=co_a.headers,
    )
    assert cust_resp.status_code == 201
    cust_id = cust_resp.json()["id"]

    # Also seed customer under co_b
    cust_b_resp = await client.post(
        "/api/v1/customers",
        json={"code": "B-01", "name": "Tenant B Customer", "currency_code": "TWD"},
        headers=co_b.headers,
    )
    assert cust_b_resp.status_code == 201

    # 1. List with filters on co_a returns only co_a entries
    list_resp = await client.get(
        "/api/v1/audit/logs",
        params={"entity_type": "customer", "entity_id": cust_id},
        headers=co_a.headers,
    )
    assert list_resp.status_code == 200
    body = list_resp.json()
    assert body["total"] == 1
    log_entry = body["items"][0]
    assert log_entry["company_id"] == str(co_a.company_id)
    assert log_entry["action"] == "CREATE"
    assert log_entry["hash_verified"] is True
    assert log_entry["request_id"] is not None

    # 2. Single log retrieval succeeds for owning tenant, returns 404 for foreign tenant
    get_ok = await client.get(f"/api/v1/audit/logs/{log_entry['id']}", headers=co_a.headers)
    assert get_ok.status_code == 200
    get_foreign = await client.get(f"/api/v1/audit/logs/{log_entry['id']}", headers=co_b.headers)
    assert get_foreign.status_code == 404

    # 3. CSV export applies BOM when requested and neutralizes formula payloads
    csv_resp = await client.get(
        "/api/v1/audit/logs/export",
        params={"format": "csv", "include_bom": "true", "entity_type": "customer"},
        headers=co_a.headers,
    )
    assert csv_resp.status_code == 200
    assert csv_resp.text.startswith("\ufeff")

    with company_context(co_a.company_id):
        await record_audit_event(
            db_session,
            AuditEventSpec(
                entity_type="formula_probe",
                entity_id="=1+1",
                action=AuditAction.CREATE.value,
                source=AuditSource.SERVICE,
            ),
        )
        await db_session.commit()

    formula_csv = await client.get(
        "/api/v1/audit/logs/export",
        params={"format": "csv", "entity_type": "formula_probe"},
        headers=co_a.headers,
    )
    assert formula_csv.status_code == 200
    assert "'=1+1" in formula_csv.text

    # 4. JSON export returns valid array containing hash_verified
    json_resp = await client.get(
        "/api/v1/audit/logs/export",
        params={"format": "json", "entity_type": "customer"},
        headers=co_a.headers,
    )
    assert json_resp.status_code == 200
    parsed = json.loads(json_resp.text)
    assert len(parsed) == 1
    assert parsed[0]["entity_id"] == cust_id
    assert parsed[0]["hash_verified"] is True

    # 5. Unprivileged user receives 403 on all 3 audit endpoints
    await create_role_without_permissions(db_session, "no_audit_role")
    await create_user_with_role(
        db_session,
        email="noaudit@example.com",
        password="pw123456",
        company_id=co_a.company_id,
        role_code="no_audit_role",
    )
    await db_session.commit()
    login_unpriv = await client.post(
        "/auth/login", json={"email": "noaudit@example.com", "password": "pw123456"}
    )
    unpriv_headers = {"Authorization": f"Bearer {login_unpriv.json()['access_token']}"}
    for path in (
        "/api/v1/audit/logs",
        "/api/v1/audit/logs/export",
        f"/api/v1/audit/logs/{log_entry['id']}",
    ):
        denied = await client.get(path, headers=unpriv_headers)
        assert denied.status_code == 403

    # 6. Write verbs on /api/v1/audit/logs fail closed (405 Method Not Allowed)
    post_resp = await client.post(
        "/api/v1/audit/logs",
        json={"entity_type": "customer", "entity_id": str(uuid.uuid4())},
        headers=co_a.headers,
    )
    assert post_resp.status_code == 405


@pytest.mark.asyncio
async def test_audit_router_export_headers_date_validation_and_batch_rbac(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """C-1 / M-5 / L-1: export security headers, date/offset 422, and batch RBAC 403."""
    from app.platform.permissions.models import Role, RolePermission

    co = await setup_company_with_admin(client, code="AUDRSEC")

    csv_resp = await client.get(
        "/api/v1/audit/logs/export",
        params={"format": "csv"},
        headers=co.headers,
    )
    assert csv_resp.status_code == 200
    assert csv_resp.headers["content-disposition"] == 'attachment; filename="audit_logs.csv"'
    assert csv_resp.headers["x-content-type-options"] == "nosniff"
    assert csv_resp.headers["cache-control"] == "no-store"

    json_resp = await client.get(
        "/api/v1/audit/logs/export",
        params={"format": "json"},
        headers=co.headers,
    )
    assert json_resp.status_code == 200
    assert json_resp.headers["content-disposition"] == 'attachment; filename="audit_logs.json"'

    bad_range = await client.get(
        "/api/v1/audit/logs",
        params={
            "occurred_from": "2026-12-02T12:00:00Z",
            "occurred_to": "2026-12-01T12:00:00Z",
        },
        headers=co.headers,
    )
    assert bad_range.status_code == 422
    bad_offset = await client.get(
        "/api/v1/audit/logs",
        params={"offset": 10_000_000},
        headers=co.headers,
    )
    assert bad_offset.status_code == 422

    integ_role = Role(code="integ_only_audit_probe", name="Integration Only")
    db_session.add(integ_role)
    await db_session.flush()
    db_session.add(
        RolePermission(
            role_code=integ_role.code,
            permission_code="platform.integration.read",
        )
    )
    await db_session.flush()
    await create_user_with_role(
        db_session,
        email="integonly@example.com",
        password="pw123456",
        company_id=co.company_id,
        role_code="integ_only_audit_probe",
    )
    await db_session.commit()
    login_integ = await client.post(
        "/auth/login", json={"email": "integonly@example.com", "password": "pw123456"}
    )
    integ_headers = {"Authorization": f"Bearer {login_integ.json()['access_token']}"}
    denied_batch = await client.post(
        "/api/v1/integrations/exports",
        json={"entity_type": "audit_log", "format": "JSON"},
        headers=integ_headers,
    )
    assert denied_batch.status_code == 403
    allowed_batch = await client.post(
        "/api/v1/integrations/exports",
        json={"entity_type": "audit_log", "format": "JSON"},
        headers=co.headers,
    )
    assert allowed_batch.status_code == 200
