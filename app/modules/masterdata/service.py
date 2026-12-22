"""masterdata service layer — business logic + transaction boundary.

Routers stay thin (parse request, call service, serialize response). All
writes to tenant-scoped tables stamp `company_id` from the ambient tenancy
context (`app.core.tenancy.require_current_company_id`) — it is never taken
from the DTO. All reads of tenant-scoped tables go through `select(...)`,
which `app.core.db`'s `do_orm_execute` hook filters to the active company
automatically; a row belonging to another company is therefore
indistinguishable from a row that doesn't exist, which is what turns
cross-company access attempts into 404s "for free" at the router layer.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from sqlalchemy import column as sa_column
from sqlalchemy import select, text
from sqlalchemy import table as sa_table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import require_current_actor, require_permission
from app.core.customfields import CustomFieldEntityType, validate_and_normalize_custom_data
from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
    TenancyContextError,
)
from app.core.fx import ensure_active_currency, resolve_exchange_rate
from app.core.i18n import TranslatableEntityType, purge_entity_translations
from app.core.tenancy import require_current_company_id
from app.modules.masterdata.models import (
    Account,
    Company,
    Currency,
    Customer,
    ExchangeRate,
    Product,
    Supplier,
    Uom,
    UomConversion,
)
from app.modules.masterdata.schemas import (
    AccountCreate,
    AccountSnapshot,
    AccountUpdate,
    CompanyCreate,
    CompanySnapshot,
    CurrencyCreate,
    CustomerCreate,
    CustomerUpdate,
    ExchangeRateCreate,
    ExchangeRateResolveRead,
    PartnerSnapshot,
    ProductCreate,
    ProductUpdate,
    SupplierCreate,
    SupplierUpdate,
    UomConversionCreate,
    UomCreate,
)

_SALES_ORDERS_REF = sa_table(
    "sales_orders", sa_column("id"), sa_column("company_id"), sa_column("customer_id")
)
_INVOICES_REF = sa_table(
    "invoices", sa_column("id"), sa_column("company_id"), sa_column("customer_id")
)
_PAYMENTS_REF = sa_table(
    "payments", sa_column("id"), sa_column("company_id"), sa_column("customer_id")
)
_PURCHASE_ORDERS_REF = sa_table(
    "purchase_orders", sa_column("id"), sa_column("company_id"), sa_column("supplier_id")
)
_VENDOR_BILLS_REF = sa_table(
    "vendor_bills", sa_column("id"), sa_column("company_id"), sa_column("supplier_id")
)
_VENDOR_PAYMENTS_REF = sa_table(
    "vendor_payments", sa_column("id"), sa_column("company_id"), sa_column("supplier_id")
)


async def _customer_has_transactions(
    session: AsyncSession, company_id: uuid.UUID, customer_id: uuid.UUID
) -> bool:
    for tbl in (_SALES_ORDERS_REF, _INVOICES_REF, _PAYMENTS_REF):
        hit = (
            await session.execute(
                select(tbl.c.id)
                .where(tbl.c.company_id == company_id, tbl.c.customer_id == customer_id)
                .limit(1)
            )
        ).first()
        if hit is not None:
            return True
    return False


async def _supplier_has_transactions(
    session: AsyncSession, company_id: uuid.UUID, supplier_id: uuid.UUID
) -> bool:
    for tbl in (_PURCHASE_ORDERS_REF, _VENDOR_BILLS_REF, _VENDOR_PAYMENTS_REF):
        hit = (
            await session.execute(
                select(tbl.c.id)
                .where(tbl.c.company_id == company_id, tbl.c.supplier_id == supplier_id)
                .limit(1)
            )
        ).first()
        if hit is not None:
            return True
    return False


async def _commit_or_conflict(session: AsyncSession, *, entity: str) -> None:
    """Commit, translating DB constraint violations into `ConflictError` (409).

    Fixes the Important finding from /CODEX REVIEW DIFF (2026-08-13): every
    `create_*` below writes to a table with a unique constraint and/or a
    foreign key (e.g. `company_id` sourced from the authenticated session context).
    Before this fix, a duplicate code/SKU or a nonexistent company id surfaced as
    `sqlalchemy.exc.IntegrityError` -> generic 500, even though
    `ConflictError` already existed and was wired to a 409 handler in
    `app.main`. This is the single choke point every create path funnels
    through instead of calling `session.commit()` directly.
    """
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(f"{entity} violates a uniqueness or reference constraint") from exc


# ---------------------------------------------------------------------------
# Company (tenant root — not tenant-scoped, no company_id stamping)
# ---------------------------------------------------------------------------


async def create_company(session: AsyncSession, data: CompanyCreate) -> Company:
    require_permission("masterdata.company.create")
    await ensure_active_currency(session, data.functional_currency_code)
    company = Company(**data.model_dump())
    session.add(company)
    await _commit_or_conflict(session, entity="Company")
    await session.refresh(company)
    return company


async def list_companies_unchecked(session: AsyncSession) -> Sequence[Company]:
    result = await session.execute(select(Company).order_by(Company.code))
    return result.scalars().all()


async def list_companies(session: AsyncSession) -> Sequence[Company]:
    require_permission("masterdata.company.read")
    actor = require_current_actor()
    query = (
        select(Company)
        .where(
            Company.id.in_(
                select(text("company_id"))
                .select_from(text("user_company_roles"))
                .where(text("user_id = :uid"))
            )
        )
        .order_by(Company.code)
        .params(uid=actor.user_id)
    )
    result = await session.execute(query)
    return result.scalars().all()


async def load_company_unchecked(session: AsyncSession, company_id: uuid.UUID) -> Company:
    result = await session.execute(select(Company).where(Company.id == company_id))
    company = result.scalars().first()
    if company is None:
        raise NotFoundError("Company", company_id)
    return company


async def lock_company_unchecked(session: AsyncSession, company_id: uuid.UUID) -> Company:
    """Lock the tenant root row via SELECT ... FOR UPDATE (ADR-010).

    Enforces fail-closed tenancy: `company_id` must match the active company context.
    Serializes tenant plugin enablement/configuration mutations, preventing
    READ COMMITTED write-skew.
    """
    active = require_current_company_id()
    if company_id != active:
        raise TenancyContextError(
            f"Cannot lock company {company_id}: does not match active company context {active}"
        )
    result = await session.execute(
        select(Company).where(Company.id == company_id).with_for_update()
    )
    company = result.scalars().first()
    if company is None:
        raise NotFoundError("Company", company_id)
    return company


async def get_company(session: AsyncSession, company_id: uuid.UUID) -> Company:
    require_permission("masterdata.company.read")
    actor = require_current_actor()
    entitled_res = await session.execute(
        select(text("1"))
        .select_from(text("user_company_roles"))
        .where(text("user_id = :uid AND company_id = :cid"))
        .params(uid=actor.user_id, cid=company_id)
    )
    if entitled_res.first() is None:
        raise NotFoundError("Company", company_id)
    return await load_company_unchecked(session, company_id)


# ---------------------------------------------------------------------------
# Customer
# ---------------------------------------------------------------------------


async def create_customer(session: AsyncSession, data: CustomerCreate) -> Customer:
    require_permission("masterdata.customer.create")
    company_id = require_current_company_id()
    await ensure_active_currency(session, data.currency_code)
    normalized_custom_data = await validate_and_normalize_custom_data(
        session,
        entity_type=CustomFieldEntityType.CUSTOMER,
        raw_custom_data=data.custom_data,
        is_create=True,
    )
    payload = data.model_dump()
    payload["custom_data"] = normalized_custom_data
    customer = Customer(company_id=company_id, **payload)
    session.add(customer)
    await _commit_or_conflict(session, entity="Customer")
    await session.refresh(customer)
    return customer


async def list_customers(session: AsyncSession) -> Sequence[Customer]:
    require_permission("masterdata.customer.read")
    result = await session.execute(select(Customer).order_by(Customer.code))
    return result.scalars().all()


async def load_customer_unchecked(session: AsyncSession, customer_id: uuid.UUID) -> Customer:
    result = await session.execute(select(Customer).where(Customer.id == customer_id))
    customer = result.scalars().first()
    if customer is None:
        raise NotFoundError("Customer", customer_id)
    return customer


async def lock_customer_credit_limit_unchecked(
    session: AsyncSession, customer_id: uuid.UUID
) -> Decimal:
    """Lock the customer row FOR UPDATE and return its credit_limit (ADR-010 §5.1).

    Intra-transaction helper invoked by plugins after the entry-point service
    has authorized the business operation. Enforces fail-closed tenancy via
    `require_current_company_id()` + `TenantScopedMixin` loader criteria without
    requiring `masterdata.customer.read`.
    """
    require_current_company_id()
    result = await session.execute(
        select(Customer.credit_limit).where(Customer.id == customer_id).with_for_update()
    )
    credit_limit = result.scalar_one_or_none()
    if credit_limit is None:
        raise DomainValidationError(
            f"customer {customer_id} not found or does not belong to this company"
        )
    return credit_limit


async def get_customer(session: AsyncSession, customer_id: uuid.UUID) -> Customer:
    require_permission("masterdata.customer.read")
    return await load_customer_unchecked(session, customer_id)


async def update_customer(
    session: AsyncSession, customer_id: uuid.UUID, data: CustomerUpdate
) -> Customer:
    require_permission("masterdata.customer.update")
    company_id = require_current_company_id()
    customer = (
        await session.execute(select(Customer).where(Customer.id == customer_id).with_for_update())
    ).scalar_one_or_none()
    if customer is None:
        raise NotFoundError("Customer", customer_id)
    updates = data.model_dump(exclude_unset=True)
    if "currency_code" in updates and updates["currency_code"] is not None:
        new_currency = await ensure_active_currency(session, updates["currency_code"])
        if new_currency != customer.currency_code and await _customer_has_transactions(
            session, company_id, customer.id
        ):
            raise ConflictError(
                f"Cannot change currency_code of Customer {customer_id} from "
                f"{customer.currency_code!r} to {new_currency!r}: customer already has transactions"
            )
        updates["currency_code"] = new_currency
    if "custom_data" in updates:
        if updates["custom_data"] is not None:
            updates["custom_data"] = await validate_and_normalize_custom_data(
                session,
                entity_type=CustomFieldEntityType.CUSTOMER,
                raw_custom_data=updates["custom_data"],
                is_create=False,
                existing_custom_data=customer.custom_data,
            )
        else:
            updates.pop("custom_data")
    for field, value in updates.items():
        setattr(customer, field, value)
    await session.commit()
    await session.refresh(customer)
    return customer


async def delete_customer(session: AsyncSession, customer_id: uuid.UUID) -> None:
    require_permission("masterdata.customer.delete")
    customer = await load_customer_unchecked(session, customer_id)
    await purge_entity_translations(session, TranslatableEntityType.CUSTOMER, customer_id)
    await session.delete(customer)
    await _commit_or_conflict(session, entity="Customer")


# ---------------------------------------------------------------------------
# Supplier (ADR-014)
# ---------------------------------------------------------------------------


async def create_supplier(session: AsyncSession, data: SupplierCreate) -> Supplier:
    require_permission("masterdata.supplier.create")
    company_id = require_current_company_id()
    await ensure_active_currency(session, data.currency_code)
    normalized_custom_data = await validate_and_normalize_custom_data(
        session,
        entity_type=CustomFieldEntityType.SUPPLIER,
        raw_custom_data=data.custom_data,
        is_create=True,
    )
    payload = data.model_dump()
    payload["custom_data"] = normalized_custom_data
    supplier = Supplier(company_id=company_id, **payload)
    session.add(supplier)
    await _commit_or_conflict(session, entity="Supplier")
    await session.refresh(supplier)
    return supplier


async def list_suppliers(session: AsyncSession) -> Sequence[Supplier]:
    require_permission("masterdata.supplier.read")
    result = await session.execute(select(Supplier).order_by(Supplier.code))
    return result.scalars().all()


async def load_supplier_unchecked(session: AsyncSession, supplier_id: uuid.UUID) -> Supplier:
    result = await session.execute(select(Supplier).where(Supplier.id == supplier_id))
    supplier = result.scalars().first()
    if supplier is None:
        raise NotFoundError("Supplier", supplier_id)
    return supplier


async def get_supplier(session: AsyncSession, supplier_id: uuid.UUID) -> Supplier:
    require_permission("masterdata.supplier.read")
    return await load_supplier_unchecked(session, supplier_id)


async def update_supplier(
    session: AsyncSession, supplier_id: uuid.UUID, data: SupplierUpdate
) -> Supplier:
    require_permission("masterdata.supplier.update")
    company_id = require_current_company_id()
    supplier = (
        await session.execute(select(Supplier).where(Supplier.id == supplier_id).with_for_update())
    ).scalar_one_or_none()
    if supplier is None:
        raise NotFoundError("Supplier", supplier_id)
    updates = data.model_dump(exclude_unset=True)
    if "currency_code" in updates and updates["currency_code"] is not None:
        new_currency = await ensure_active_currency(session, updates["currency_code"])
        if new_currency != supplier.currency_code and await _supplier_has_transactions(
            session, company_id, supplier.id
        ):
            raise ConflictError(
                f"Cannot change currency_code of Supplier {supplier_id} from "
                f"{supplier.currency_code!r} to {new_currency!r}: supplier already has transactions"
            )
        updates["currency_code"] = new_currency
    if "custom_data" in updates:
        if updates["custom_data"] is not None:
            updates["custom_data"] = await validate_and_normalize_custom_data(
                session,
                entity_type=CustomFieldEntityType.SUPPLIER,
                raw_custom_data=updates["custom_data"],
                is_create=False,
                existing_custom_data=supplier.custom_data,
            )
        else:
            updates.pop("custom_data")
    for field, value in updates.items():
        setattr(supplier, field, value)
    await _commit_or_conflict(session, entity="Supplier")
    await session.refresh(supplier)
    return supplier


async def delete_supplier(session: AsyncSession, supplier_id: uuid.UUID) -> None:
    require_permission("masterdata.supplier.delete")
    supplier = await load_supplier_unchecked(session, supplier_id)
    await purge_entity_translations(session, TranslatableEntityType.SUPPLIER, supplier_id)
    await session.delete(supplier)
    await _commit_or_conflict(session, entity="Supplier")


# ---------------------------------------------------------------------------
# Product
# ---------------------------------------------------------------------------


async def create_product(session: AsyncSession, data: ProductCreate) -> Product:
    require_permission("masterdata.product.create")
    company_id = require_current_company_id()
    normalized_custom_data = await validate_and_normalize_custom_data(
        session,
        entity_type=CustomFieldEntityType.PRODUCT,
        raw_custom_data=data.custom_data,
        is_create=True,
    )
    payload = data.model_dump()
    payload["custom_data"] = normalized_custom_data
    product = Product(company_id=company_id, **payload)
    session.add(product)
    await _commit_or_conflict(session, entity="Product")
    await session.refresh(product, attribute_names=["uom"])
    return product


async def list_products(session: AsyncSession) -> Sequence[Product]:
    require_permission("masterdata.product.read")
    result = await session.execute(select(Product).order_by(Product.sku))
    return result.scalars().all()


async def load_product_unchecked(session: AsyncSession, product_id: uuid.UUID) -> Product:
    result = await session.execute(select(Product).where(Product.id == product_id))
    product = result.scalars().first()
    if product is None:
        raise NotFoundError("Product", product_id)
    return product


async def get_product(session: AsyncSession, product_id: uuid.UUID) -> Product:
    require_permission("masterdata.product.read")
    return await load_product_unchecked(session, product_id)


async def update_product(
    session: AsyncSession, product_id: uuid.UUID, data: ProductUpdate
) -> Product:
    require_permission("masterdata.product.update")
    product = await load_product_unchecked(session, product_id)
    updates = data.model_dump(exclude_unset=True)
    if "custom_data" in updates:
        if updates["custom_data"] is not None:
            updates["custom_data"] = await validate_and_normalize_custom_data(
                session,
                entity_type=CustomFieldEntityType.PRODUCT,
                raw_custom_data=updates["custom_data"],
                is_create=False,
                existing_custom_data=product.custom_data,
            )
        else:
            updates.pop("custom_data")
    for field, value in updates.items():
        setattr(product, field, value)
    await session.commit()
    await session.refresh(product)
    return product


async def delete_product(session: AsyncSession, product_id: uuid.UUID) -> None:
    require_permission("masterdata.product.delete")
    product = await load_product_unchecked(session, product_id)
    await purge_entity_translations(session, TranslatableEntityType.PRODUCT, product_id)
    await session.delete(product)
    await _commit_or_conflict(session, entity="Product")


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------


async def create_account(session: AsyncSession, data: AccountCreate) -> Account:
    require_permission("masterdata.account.create")
    company_id = require_current_company_id()
    normalized_custom_data = await validate_and_normalize_custom_data(
        session,
        entity_type=CustomFieldEntityType.ACCOUNT,
        raw_custom_data=data.custom_data,
        is_create=True,
    )
    payload = data.model_dump()
    payload["custom_data"] = normalized_custom_data
    account = Account(company_id=company_id, **payload)
    session.add(account)
    await _commit_or_conflict(session, entity="Account")
    await session.refresh(account)
    return account


async def list_accounts(session: AsyncSession) -> Sequence[Account]:
    require_permission("masterdata.account.read")
    result = await session.execute(select(Account).order_by(Account.code))
    return result.scalars().all()


async def load_account_unchecked(session: AsyncSession, account_id: uuid.UUID) -> Account:
    result = await session.execute(select(Account).where(Account.id == account_id))
    account = result.scalars().first()
    if account is None:
        raise NotFoundError("Account", account_id)
    return account


async def get_account(session: AsyncSession, account_id: uuid.UUID) -> Account:
    require_permission("masterdata.account.read")
    return await load_account_unchecked(session, account_id)


async def update_account(
    session: AsyncSession, account_id: uuid.UUID, data: AccountUpdate
) -> Account:
    require_permission("masterdata.account.update")
    account = await load_account_unchecked(session, account_id)
    updates = data.model_dump(exclude_unset=True)
    if "custom_data" in updates:
        if updates["custom_data"] is not None:
            updates["custom_data"] = await validate_and_normalize_custom_data(
                session,
                entity_type=CustomFieldEntityType.ACCOUNT,
                raw_custom_data=updates["custom_data"],
                is_create=False,
                existing_custom_data=account.custom_data,
            )
        else:
            updates.pop("custom_data")
    for field, value in updates.items():
        setattr(account, field, value)
    await session.commit()
    await session.refresh(account)
    return account


async def delete_account(session: AsyncSession, account_id: uuid.UUID) -> None:
    require_permission("masterdata.account.delete")
    account = await load_account_unchecked(session, account_id)
    await purge_entity_translations(session, TranslatableEntityType.ACCOUNT, account_id)
    await session.delete(account)
    await _commit_or_conflict(session, entity="Account")


# ---------------------------------------------------------------------------
# UoM / UoM conversion (global reference data — no tenant stamping/filtering)
# ---------------------------------------------------------------------------


async def create_uom(session: AsyncSession, data: UomCreate) -> Uom:
    require_permission("masterdata.uom.create")
    uom = Uom(**data.model_dump())
    session.add(uom)
    await _commit_or_conflict(session, entity="Uom")
    await session.refresh(uom)
    return uom


async def list_uoms(session: AsyncSession) -> Sequence[Uom]:
    result = await session.execute(select(Uom).order_by(Uom.code))
    return result.scalars().all()


async def create_uom_conversion(session: AsyncSession, data: UomConversionCreate) -> UomConversion:
    require_permission("masterdata.uom_conversion.create")
    conversion = UomConversion(**data.model_dump())
    session.add(conversion)
    await _commit_or_conflict(session, entity="UomConversion")
    await session.refresh(conversion)
    return conversion


async def list_uom_conversions(session: AsyncSession) -> Sequence[UomConversion]:
    require_permission("masterdata.uom_conversion.read")
    result = await session.execute(select(UomConversion))
    return result.scalars().all()


# ---------------------------------------------------------------------------
# Currency / exchange rate (global reference data)
# ---------------------------------------------------------------------------


async def create_currency(session: AsyncSession, data: CurrencyCreate) -> Currency:
    require_permission("masterdata.currency.create")
    currency = Currency(**data.model_dump())
    session.add(currency)
    await _commit_or_conflict(session, entity="Currency")
    await session.refresh(currency)
    return currency


async def list_currencies(session: AsyncSession) -> Sequence[Currency]:
    result = await session.execute(select(Currency).order_by(Currency.code))
    return result.scalars().all()


async def create_exchange_rate(session: AsyncSession, data: ExchangeRateCreate) -> ExchangeRate:
    require_permission("masterdata.exchange_rate.create")
    if data.from_currency_code == data.to_currency_code:
        raise DomainValidationError(
            f"ExchangeRate from_currency_code and to_currency_code must differ "
            f"(got {data.from_currency_code!r})"
        )
    await ensure_active_currency(session, data.from_currency_code)
    await ensure_active_currency(session, data.to_currency_code)
    rate = ExchangeRate(**data.model_dump())
    session.add(rate)
    await _commit_or_conflict(session, entity="ExchangeRate")
    await session.refresh(rate)
    return rate


async def list_exchange_rates(session: AsyncSession) -> Sequence[ExchangeRate]:
    require_permission("masterdata.exchange_rate.read")
    result = await session.execute(select(ExchangeRate).order_by(ExchangeRate.rate_date.desc()))
    return result.scalars().all()


async def resolve_exchange_rate_read(
    session: AsyncSession,
    *,
    from_currency: str,
    to_currency: str,
    as_of_date: date,
) -> ExchangeRateResolveRead:
    require_permission("masterdata.exchange_rate.read")
    resolved = await resolve_exchange_rate(
        session,
        from_currency=from_currency,
        to_currency=to_currency,
        as_of_date=as_of_date,
    )
    return ExchangeRateResolveRead(
        from_currency_code=resolved.from_currency_code,
        to_currency_code=resolved.to_currency_code,
        rate=resolved.rate,
        rate_date=resolved.rate_date,
    )


# ---------------------------------------------------------------------------
# Localization / plugin read-only snapshot ports (ADR-019)
# ---------------------------------------------------------------------------


async def get_company_snapshot_unchecked(
    session: AsyncSession, company_id: uuid.UUID
) -> CompanySnapshot:
    """Return read-only snapshot of active company for plugins (fail-closed tenant check)."""
    active = require_current_company_id()
    if company_id != active:
        raise TenancyContextError(
            f"Cannot read company {company_id}: does not match active company context {active}"
        )
    company = await load_company_unchecked(session, company_id)
    return CompanySnapshot(
        id=company.id,
        code=company.code,
        name=company.name,
        functional_currency_code=company.functional_currency_code,
        custom_data=dict(company.custom_data),
    )


async def get_customer_snapshot_unchecked(
    session: AsyncSession, customer_id: uuid.UUID
) -> PartnerSnapshot:
    """Return read-only customer snapshot for active tenant."""
    require_current_company_id()
    customer = await load_customer_unchecked(session, customer_id)
    return PartnerSnapshot(
        id=customer.id,
        code=customer.code,
        name=customer.name,
        currency_code=customer.currency_code,
        custom_data=dict(customer.custom_data),
    )


async def get_supplier_snapshot_unchecked(
    session: AsyncSession, supplier_id: uuid.UUID
) -> PartnerSnapshot:
    """Return read-only supplier snapshot for active tenant."""
    require_current_company_id()
    supplier = await load_supplier_unchecked(session, supplier_id)
    return PartnerSnapshot(
        id=supplier.id,
        code=supplier.code,
        name=supplier.name,
        currency_code=supplier.currency_code,
        custom_data=dict(supplier.custom_data),
    )


async def list_account_snapshots_unchecked(session: AsyncSession) -> list[AccountSnapshot]:
    """Return read-only chart of accounts snapshots for active tenant."""
    require_current_company_id()
    result = await session.execute(select(Account).order_by(Account.code))
    accounts = result.scalars().all()
    return [
        AccountSnapshot(
            id=acc.id,
            code=acc.code,
            name=acc.name,
            type=acc.type,
            is_control=acc.is_control,
            is_active=acc.is_active,
            custom_data=dict(acc.custom_data),
        )
        for acc in accounts
    ]


async def resolve_account_id_by_code_unchecked(
    session: AsyncSession, code: str, *, reject_control: bool = False
) -> uuid.UUID:
    """Resolve an active account id by `code` in the active company or fail 422."""
    require_current_company_id()
    res = await session.execute(
        select(Account.id, Account.is_active, Account.is_control).where(Account.code == code)
    )
    row = res.first()
    if row is None or not row.is_active:
        raise DomainValidationError(
            f"Required account code {code!r} is missing or inactive "
            "in active company chart of accounts"
        )
    if reject_control and row.is_control:
        raise DomainValidationError(
            f"Account code {code!r} is a protected control account and cannot be used here"
        )
    return uuid.UUID(str(row.id))
