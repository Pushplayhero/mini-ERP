"""CLI tests for `app.cli.manage_i18n` (ADR-022 / Phase 5C)."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests._auth_helpers import setup_company_with_admin
from tests.sales._helpers import create_customer

from app.cli import manage_i18n


@pytest.mark.asyncio
async def test_manage_i18n_cli_global_and_entity_lifecycle(
    client: AsyncClient,
    db_session: AsyncSession,
    capsys: pytest.CaptureFixture[str],
) -> None:
    co = await setup_company_with_admin(client, code="I18NCLI")
    cust_id = await create_customer(client, co.company_id, "CLI-CUST")

    rc = await manage_i18n._main(
        [
            "set-global",
            "--entity-type",
            "currency",
            "--key",
            "twd",
            "--locale",
            "zh-TW",
            "--value",
            "新台幣",
        ],
        session=db_session,
    )
    assert rc == 0
    assert "currency:TWD.name [zh-TW] = 新台幣" in capsys.readouterr().out

    rc = await manage_i18n._main(
        ["list-global", "--entity-type", "currency", "--locale", "zh-TW"],
        session=db_session,
    )
    assert rc == 0
    assert "currency:TWD.name [zh-TW] = 新台幣" in capsys.readouterr().out

    rc = await manage_i18n._main(
        [
            "set-entity",
            "--company-id",
            str(co.company_id),
            "--entity-type",
            "customer",
            "--entity-id",
            str(cust_id),
            "--field",
            "name",
            "--locale",
            "zh-TW",
            "--value",
            "命令列客戶",
        ],
        session=db_session,
    )
    assert rc == 0
    assert "命令列客戶" in capsys.readouterr().out

    rc = await manage_i18n._main(
        ["list-entity", "--company-id", str(co.company_id), "--locale", "zh-TW"],
        session=db_session,
    )
    assert rc == 0
    assert "命令列客戶" in capsys.readouterr().out

    rc = await manage_i18n._main(
        [
            "delete-global",
            "--entity-type",
            "currency",
            "--key",
            "TWD",
            "--locale",
            "zh-TW",
        ],
        session=db_session,
    )
    assert rc == 0

    # Unsupported locale returns exit code 1 cleanly
    rc_bad = await manage_i18n._main(
        [
            "set-global",
            "--entity-type",
            "currency",
            "--key",
            "TWD",
            "--locale",
            "ko-KR",
            "--value",
            "Bad",
        ],
        session=db_session,
    )
    assert rc_bad == 1
    assert "manage_i18n error:" in capsys.readouterr().err
