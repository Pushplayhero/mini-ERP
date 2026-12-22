"""Core multi-currency & exchange-rate port — ADR-021 / Phase 5B.

Zero-dependency (no `app.modules.*` / `app.platform.*` / `app.plugins.*` imports)
primitives shared across `masterdata`, `ledger`, `sales`, `purchase`,
`receivables`, and `payables` via lightweight `sqlalchemy.table()` references:

- Banker's Rounding helpers (`NUMERIC(20, 6)` amounts, `NUMERIC(20, 10)` rates)
- `convert_to_functional()` and `allocate_functional_amount()` (exact exhaustion
  residual on final settlement so zero sub-unit dust remains on AR/AP subledgers)
- `get_company_functional_currency()` / `ensure_active_currency()`
- `resolve_exchange_rate()`: direct-pair fail-closed lookup (`rate_date <= as_of_date`),
  no automatic `1 / rate` inversion, optional explicit rate override snapshot.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import ScalarSelect, select
from sqlalchemy import column as sa_column
from sqlalchemy import table as sa_table
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError

MONEY_QUANTUM = Decimal("0.000001")  # NUMERIC(20, 6)
RATE_QUANTUM = Decimal("0.0000000001")  # NUMERIC(20, 10)
ZERO_MONEY = Decimal("0.000000")
ONE_RATE = Decimal("1.0000000000")

_COMPANIES = sa_table(
    "companies",
    sa_column("id"),
    sa_column("functional_currency_code"),
)

_CURRENCIES = sa_table(
    "currencies",
    sa_column("code"),
    sa_column("is_active"),
)

_EXCHANGE_RATES = sa_table(
    "exchange_rates",
    sa_column("from_currency_code"),
    sa_column("to_currency_code"),
    sa_column("rate"),
    sa_column("rate_date"),
)


@dataclass(frozen=True, slots=True)
class ResolvedExchangeRate:
    """Immutable snapshot of the exchange rate applied to a transaction or revaluation."""

    from_currency_code: str
    to_currency_code: str
    rate: Decimal
    rate_date: date


def normalize_currency_code(code: str) -> str:
    """Normalize an ISO-style 3-letter currency code to uppercase."""
    normalized = code.strip().upper()
    if len(normalized) != 3 or not normalized.isalpha() or not normalized.isascii():
        raise DomainValidationError(
            f"currency_code must be a 3-letter ASCII ISO code (got {code!r})"
        )
    return normalized


def round_half_even_6dp(value: Decimal) -> Decimal:
    """Quantize monetary values to `NUMERIC(20, 6)` using Banker's Rounding."""
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_EVEN)


def round_half_even_10dp(value: Decimal) -> Decimal:
    """Quantize exchange rates to `NUMERIC(20, 10)` using Banker's Rounding."""
    return value.quantize(RATE_QUANTUM, rounding=ROUND_HALF_EVEN)


def convert_to_functional(txn_amount: Decimal, exchange_rate: Decimal) -> Decimal:
    """Convert a transaction-currency amount into functional currency (6dp half-even)."""
    if exchange_rate <= 0:
        raise DomainValidationError(f"exchange_rate must be > 0 (got {exchange_rate})")
    return round_half_even_6dp(txn_amount * exchange_rate)


def allocate_functional_amount(
    *,
    alloc_txn: Decimal,
    remaining_txn: Decimal,
    remaining_functional: Decimal,
    exchange_rate: Decimal,
) -> Decimal:
    """Compute functional amount relieved by a partial/full settlement allocation.

    On exact final exhaustion (`alloc_txn == remaining_txn`), consumes the exact
    remaining functional balance (`remaining_functional`) so rounding dust never
    strands an open functional balance on a paid invoice/bill or exhausted payment.
    On partial allocations, computes `round_half_even_6dp(alloc_txn * exchange_rate)`
    and clamps strictly within `(0, remaining_functional]` when positive.
    """
    if alloc_txn <= 0:
        raise DomainValidationError(f"allocation amount must be > 0 (got {alloc_txn})")
    if alloc_txn > remaining_txn:
        raise DomainValidationError(
            f"allocation amount {alloc_txn} exceeds remaining transaction balance {remaining_txn}"
        )
    if alloc_txn == remaining_txn:
        return round_half_even_6dp(remaining_functional)
    computed = convert_to_functional(alloc_txn, exchange_rate)
    if computed > remaining_functional:
        return round_half_even_6dp(remaining_functional)
    if computed <= 0 and remaining_functional > 0:
        # Sub-micro functional remainder on a non-final partial slice: defer to final exhaustion
        # or take the minimum positive quantum only if strictly safe.
        raise DomainValidationError(
            "partial allocation functional amount rounded to 0 while functional balance remains; "
            "settle in a larger tranche or full remaining balance"
        )
    return computed


def company_functional_currency_subquery(company_id: uuid.UUID) -> ScalarSelect[str]:
    """Return a scalar subquery yielding `companies.functional_currency_code`.

    Allows single-statement aging reports to read the tenant functional currency
    under the same READ COMMITTED snapshot without adding an extra round-trip.
    """
    return (
        select(_COMPANIES.c.functional_currency_code)
        .where(_COMPANIES.c.id == company_id)
        .scalar_subquery()
    )


async def get_company_functional_currency(session: AsyncSession, company_id: uuid.UUID) -> str:
    """Read `companies.functional_currency_code` without importing `masterdata`."""
    result = await session.execute(
        select(_COMPANIES.c.functional_currency_code).where(_COMPANIES.c.id == company_id)
    )
    code = result.scalar_one_or_none()
    if code is None:
        raise DomainValidationError(f"Company {company_id} not found")
    return str(code).strip().upper()


async def ensure_active_currency(session: AsyncSession, currency_code: str) -> str:
    """Validate that `currency_code` exists in `currencies` and is active (422 otherwise)."""
    normalized = normalize_currency_code(currency_code)
    result = await session.execute(
        select(_CURRENCIES.c.is_active).where(_CURRENCIES.c.code == normalized)
    )
    is_active = result.scalar_one_or_none()
    if is_active is None:
        raise DomainValidationError(f"Currency {normalized!r} is not registered")
    if not is_active:
        raise DomainValidationError(f"Currency {normalized!r} is inactive")
    return normalized


async def resolve_exchange_rate(
    session: AsyncSession,
    *,
    from_currency: str,
    to_currency: str,
    as_of_date: date,
    explicit_rate: Decimal | None = None,
    explicit_rate_date: date | None = None,
) -> ResolvedExchangeRate:
    """Resolve the direct exchange rate snapshot `(from_currency -> to_currency)`.

    - Same currency: enforces `rate == 1` (rejects any explicit rate != 1).
    - Foreign currency with `explicit_rate`: quantizes to 10dp, enforces `> 0`,
      and uses `explicit_rate_date or as_of_date` (requiring `effective_date <= as_of_date`
      if explicitly supplied? Wait: allow explicit date as snapshot, callers control date).
    - Foreign currency without `explicit_rate`: selects the latest row in
      `exchange_rates` with exact direction `(from_currency, to_currency)` and
      `rate_date <= as_of_date`. Fails closed with 422 if absent — never computes
      `1 / inverse_rate` silently (ADR-021).
    """
    src = normalize_currency_code(from_currency)
    dst = normalize_currency_code(to_currency)

    if src == dst:
        if explicit_rate is not None and round_half_even_10dp(explicit_rate) != ONE_RATE:
            raise DomainValidationError(
                f"exchange_rate must be 1 when currency_code equals functional currency "
                f"({dst!r}), got {explicit_rate}"
            )
        return ResolvedExchangeRate(
            from_currency_code=src,
            to_currency_code=dst,
            rate=ONE_RATE,
            rate_date=explicit_rate_date or as_of_date,
        )

    await ensure_active_currency(session, src)
    await ensure_active_currency(session, dst)

    if explicit_rate is not None:
        quantized = round_half_even_10dp(explicit_rate)
        if quantized <= 0:
            raise DomainValidationError(
                f"exchange_rate must be > 0 after rounding to 10dp (got {explicit_rate})"
            )
        return ResolvedExchangeRate(
            from_currency_code=src,
            to_currency_code=dst,
            rate=quantized,
            rate_date=explicit_rate_date or as_of_date,
        )

    stmt = (
        select(_EXCHANGE_RATES.c.rate, _EXCHANGE_RATES.c.rate_date)
        .where(
            _EXCHANGE_RATES.c.from_currency_code == src,
            _EXCHANGE_RATES.c.to_currency_code == dst,
            _EXCHANGE_RATES.c.rate_date <= as_of_date,
        )
        .order_by(_EXCHANGE_RATES.c.rate_date.desc())
        .limit(1)
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        raise DomainValidationError(
            f"No direct exchange rate found for {src}->{dst} on or before {as_of_date.isoformat()} "
            "(ADR-021: inverse-rate fallback is disabled; register a direct rate or supply "
            "an explicit exchange_rate)",
            error_code="error.fx.rate_not_found",
            error_params={
                "from_currency": src,
                "to_currency": dst,
                "as_of_date": as_of_date.isoformat(),
            },
        )
    resolved_rate = round_half_even_10dp(Decimal(str(row.rate)))
    if resolved_rate <= 0:
        raise DomainValidationError(
            f"Stored exchange rate for {src}->{dst} on {row.rate_date} is non-positive: "
            f"{resolved_rate}"
        )
    return ResolvedExchangeRate(
        from_currency_code=src,
        to_currency_code=dst,
        rate=resolved_rate,
        rate_date=row.rate_date,
    )
