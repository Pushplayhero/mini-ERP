"""Unit and DB tests for `app.core.fx` multi-currency primitives (ADR-021)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError
from app.core.fx import (
    ONE_RATE,
    allocate_functional_amount,
    convert_to_functional,
    ensure_active_currency,
    resolve_exchange_rate,
    round_half_even_6dp,
    round_half_even_10dp,
)
from app.modules.masterdata.models import Currency, ExchangeRate


def test_bankers_rounding_and_exact_exhaustion_residual() -> None:
    assert round_half_even_6dp(Decimal("10.0000025")) == Decimal("10.000002")
    assert round_half_even_6dp(Decimal("10.0000035")) == Decimal("10.000004")
    assert round_half_even_10dp(Decimal("30.12345678905")) == Decimal("30.1234567890")
    assert convert_to_functional(Decimal("100"), Decimal("30.333333")) == Decimal("3033.333300")

    # 3-slice settlement of 100 USD @ 30.333333 = 3033.333300 TWD leaves zero residual dust
    rate = Decimal("30.333333")
    rem_txn = Decimal("100.000000")
    rem_fn = convert_to_functional(rem_txn, rate)

    s1 = allocate_functional_amount(
        alloc_txn=Decimal("33.330000"),
        remaining_txn=rem_txn,
        remaining_functional=rem_fn,
        exchange_rate=rate,
    )
    rem_txn -= Decimal("33.330000")
    rem_fn -= s1

    s2 = allocate_functional_amount(
        alloc_txn=Decimal("33.330000"),
        remaining_txn=rem_txn,
        remaining_functional=rem_fn,
        exchange_rate=rate,
    )
    rem_txn -= Decimal("33.330000")
    rem_fn -= s2

    s3 = allocate_functional_amount(
        alloc_txn=Decimal("33.340000"),
        remaining_txn=rem_txn,
        remaining_functional=rem_fn,
        exchange_rate=rate,
    )
    assert s1 + s2 + s3 == Decimal("3033.333300")
    assert rem_fn - s3 == Decimal("0.000000")


@pytest.mark.asyncio
async def test_resolve_exchange_rate_direct_pair_and_fail_closed_policies(
    db_session: AsyncSession,
) -> None:
    db_session.add(Currency(code="EUR", name="Euro", decimal_places=2, is_active=True))
    db_session.add(Currency(code="ZZD", name="Inactive Dollar", decimal_places=2, is_active=False))
    db_session.add_all(
        [
            ExchangeRate(
                from_currency_code="USD",
                to_currency_code="TWD",
                rate=Decimal("30.1000000000"),
                rate_date=date(2026, 6, 1),
            ),
            ExchangeRate(
                from_currency_code="USD",
                to_currency_code="TWD",
                rate=Decimal("31.2500000000"),
                rate_date=date(2026, 6, 30),
            ),
        ]
    )
    await db_session.commit()

    # Same currency returns exact 1.0000000000
    same = await resolve_exchange_rate(
        db_session,
        from_currency="twd",
        to_currency="TWD",
        as_of_date=date(2026, 6, 15),
    )
    assert same.rate == ONE_RATE

    # Same currency rejects non-1 explicit rate
    with pytest.raises(DomainValidationError, match="must be 1"):
        await resolve_exchange_rate(
            db_session,
            from_currency="TWD",
            to_currency="TWD",
            as_of_date=date(2026, 6, 15),
            explicit_rate=Decimal("1.05"),
        )

    # Prior effective date lookup picks latest rate_date <= as_of_date
    mid = await resolve_exchange_rate(
        db_session,
        from_currency="USD",
        to_currency="TWD",
        as_of_date=date(2026, 6, 15),
    )
    assert mid.rate == Decimal("30.1000000000")
    assert mid.rate_date == date(2026, 6, 1)

    end = await resolve_exchange_rate(
        db_session,
        from_currency="USD",
        to_currency="TWD",
        as_of_date=date(2026, 6, 30),
    )
    assert end.rate == Decimal("31.2500000000")

    # Inverse-rate lookup TWD->USD fails closed (never auto-inverts 1/31.25)
    with pytest.raises(DomainValidationError, match="inverse-rate fallback is disabled"):
        await resolve_exchange_rate(
            db_session,
            from_currency="TWD",
            to_currency="USD",
            as_of_date=date(2026, 6, 30),
        )

    # Date earlier than any recorded rate fails closed
    with pytest.raises(DomainValidationError, match="No direct exchange rate found"):
        await resolve_exchange_rate(
            db_session,
            from_currency="USD",
            to_currency="TWD",
            as_of_date=date(2026, 5, 31),
        )

    # Explicit rate override works cleanly without DB lookup
    override = await resolve_exchange_rate(
        db_session,
        from_currency="EUR",
        to_currency="TWD",
        as_of_date=date(2026, 6, 15),
        explicit_rate=Decimal("34.56789"),
        explicit_rate_date=date(2026, 6, 14),
    )
    assert override.rate == Decimal("34.5678900000")
    assert override.rate_date == date(2026, 6, 14)

    # Inactive or unregistered currencies fail closed
    with pytest.raises(DomainValidationError, match="inactive"):
        await ensure_active_currency(db_session, "ZZD")
    with pytest.raises(DomainValidationError, match="not registered"):
        await ensure_active_currency(db_session, "XXX")
