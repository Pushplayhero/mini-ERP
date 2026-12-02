"""Tests for `app.cli.manage_audit` CLI and `AUDIT_CLI_ACTOR` least privilege (ADR-020)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests._auth_helpers import setup_company_with_admin

from app.cli import manage_audit
from app.core.authorization import actor_context
from app.core.exceptions import ActionDeniedError, DomainValidationError
from app.core.tenancy import company_context
from app.modules.masterdata import service as masterdata_service
from app.modules.masterdata.schemas import CompanyCreate


@pytest.mark.asyncio
async def test_audit_cli_actor_least_privilege(db_session: AsyncSession) -> None:
    """`AUDIT_CLI_ACTOR` carries only `platform.audit.read` and cannot mutate masterdata."""
    with (
        actor_context(manage_audit.AUDIT_CLI_ACTOR),
        pytest.raises(ActionDeniedError, match="lacks permission 'masterdata.company.create'"),
    ):
        await masterdata_service.create_company(
            db_session,
            CompanyCreate(code="NOAUD", name="Unauthorized Co", functional_currency_code="TWD"),
        )


@pytest.mark.asyncio
async def test_manage_audit_verify_integrity_and_export_archive(
    client: AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    co1_code = f"AUD1_{uuid.uuid4().hex[:4].upper()}"
    co2_code = f"AUD2_{uuid.uuid4().hex[:4].upper()}"
    co1 = await setup_company_with_admin(client, code=co1_code)
    co2 = await setup_company_with_admin(client, code=co2_code)

    assert (
        await client.post(
            "/api/v1/customers",
            json={"code": "CLI-01", "name": "CLI Audit Customer", "currency_code": "TWD"},
            headers=co1.headers,
        )
    ).status_code == 201
    assert (
        await client.post(
            "/api/v1/customers",
            json={"code": "CLI-02", "name": "CLI Audit Customer 2", "currency_code": "TWD"},
            headers=co2.headers,
        )
    ).status_code == 201

    # Missing target flags fails closed
    with pytest.raises(DomainValidationError, match="--all-companies"):
        await manage_audit.verify_audit_integrity(session=db_session)
    assert await manage_audit._main(["verify-integrity"], dispose=False) == 1

    # Single company & all-companies integrity checks succeed cleanly
    assert (
        await manage_audit._main(["verify-integrity", "--company-code", co1_code], dispose=False)
        == 0
    )
    assert await manage_audit._main(["verify-integrity", "--all-companies"], dispose=False) == 0

    # Export JSONL and CSV archives
    jsonl_out = tmp_path / "audit.jsonl"
    csv_out = tmp_path / "audit.csv"
    assert (
        await manage_audit._main(
            [
                "export-archive",
                "--company-code",
                co1_code,
                "--format",
                "jsonl",
                "--output",
                str(jsonl_out),
            ],
            dispose=False,
        )
        == 0
    )
    assert jsonl_out.exists()
    assert "CLI Audit Customer" in jsonl_out.read_text(encoding="utf-8")

    assert (
        await manage_audit._main(
            [
                "export-archive",
                "--company-id",
                str(co2.company_id),
                "--format",
                "csv",
                "--include-bom",
                "--output",
                str(csv_out),
            ],
            dispose=False,
        )
        == 0
    )
    assert csv_out.read_text(encoding="utf-8").startswith("\ufeff")

    # Simulate tampered row on co1 -> verify-integrity exits with 1
    with company_context(co1.company_id):
        row_id = (
            await db_session.execute(
                text(
                    "SELECT id FROM audit_logs WHERE company_id = :cid ORDER BY occurred_at LIMIT 1"
                ),
                {"cid": str(co1.company_id)},
            )
        ).scalar_one()

    async with db_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE audit_logs DISABLE TRIGGER trg_audit_logs_immutable"))
        try:
            await conn.execute(
                text("UPDATE audit_logs SET action = 'FORGED' WHERE id = :id"),
                {"id": str(row_id)},
            )
        finally:
            await conn.execute(
                text("ALTER TABLE audit_logs ENABLE TRIGGER trg_audit_logs_immutable")
            )

    assert await manage_audit._main(["verify-integrity", "--all-companies"], dispose=False) == 1


@pytest.mark.asyncio
async def test_manage_audit_export_archive_exact_count_unicode_separators_and_atomic_write(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """M-4: exact row count despite U+2028/U+2029/newlines, escaped JSONL, atomic write."""
    from app.core.audit import AuditAction, AuditEventSpec, AuditSource, record_audit_event
    from app.core.exceptions import DomainValidationError

    co = await setup_company_with_admin(client, code="AUDARC")
    with company_context(co.company_id):
        await record_audit_event(
            db_session,
            AuditEventSpec(
                entity_type="multiline_probe",
                entity_id="line1\nline2",
                action=AuditAction.CREATE.value,
                source=AuditSource.SERVICE,
                after_state={"notes": "a\u2028b\u2029c\nd"},
            ),
        )
        await db_session.commit()

    jsonl_path = tmp_path / "archive.jsonl"
    csv_path = tmp_path / "archive.csv"

    row_count_jsonl, _ = await manage_audit.export_audit_archive(
        output_path=jsonl_path,
        company_id=co.company_id,
        fmt="jsonl",
        session=db_session,
    )
    raw_jsonl = jsonl_path.read_text(encoding="utf-8")
    assert "\u2028" not in raw_jsonl
    assert "\u2029" not in raw_jsonl
    assert "\\u2028" in raw_jsonl
    assert "\\u2029" in raw_jsonl

    row_count_csv, _ = await manage_audit.export_audit_archive(
        output_path=csv_path,
        company_id=co.company_id,
        fmt="csv",
        session=db_session,
    )
    assert row_count_jsonl == row_count_csv
    # Exact row count matches actual audit_logs count for this company (not splitlines inflation)
    with company_context(co.company_id):
        actual_count = int(
            (
                await db_session.execute(
                    text("SELECT COUNT(*) FROM audit_logs WHERE company_id = :cid"),
                    {"cid": str(co.company_id)},
                )
            ).scalar_one()
        )
    assert row_count_jsonl == actual_count

    with pytest.raises(DomainValidationError, match="directory"):
        await manage_audit.export_audit_archive(
            output_path=tmp_path,
            company_id=co.company_id,
            fmt="jsonl",
            session=db_session,
        )
