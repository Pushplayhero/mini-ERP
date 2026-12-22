"""masterdata FastAPI routes — thin: parse request, call service, serialize.

`company_id` is never accepted as a path/body parameter for tenant-scoped
resources: it is always resolved server-side from the tenancy context set by
`AuthenticationMiddleware` (see `app.main`). Cross-company GET/PATCH/DELETE by id
resolve to 404 because the row is invisible to the requester's company
context (enforced by `app.core.db`'s ORM filter) — see
`tests/masterdata/test_cross_company_isolation.py`.

WEEK9 Slice E (ADR-009 Decision 11 & 12): Global reference data writes
(UoM, UoM conversions, currencies, exchange rates) and tenant root creation
(companies) have moved to CLI tools (`app.cli.manage_reference_data` and
`app.cli.manage_companies`). Only read endpoints remain on HTTP.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import Public, RequiresPermission
from app.core.db import get_db_session
from app.core.i18n import (
    GlobalTranslatableEntityType,
    TranslatableEntityType,
    resolve_entity_translations,
    resolve_global_translations,
)
from app.modules.masterdata import service
from app.modules.masterdata.schemas import (
    AccountCreate,
    AccountRead,
    AccountUpdate,
    CompanyRead,
    CurrencyRead,
    CustomerCreate,
    CustomerRead,
    CustomerUpdate,
    ExchangeRateRead,
    ExchangeRateResolveRead,
    ProductCreate,
    ProductRead,
    ProductUpdate,
    SupplierCreate,
    SupplierRead,
    SupplierUpdate,
    UomConversionRead,
    UomRead,
)

router = APIRouter(tags=["masterdata"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]

# ---------------------------------------------------------------------------
# Companies (tenant root — bootstrap endpoints, not tenant-filtered)
# ---------------------------------------------------------------------------


@router.get(
    "/companies",
    response_model=list[CompanyRead],
    dependencies=[Depends(RequiresPermission("masterdata.company.read"))],
)
async def list_companies(session: DbSession) -> list[CompanyRead]:
    companies = await service.list_companies(session)
    return [CompanyRead.model_validate(c) for c in companies]


@router.get(
    "/companies/{company_id}",
    response_model=CompanyRead,
    dependencies=[Depends(RequiresPermission("masterdata.company.read"))],
)
async def get_company(company_id: uuid.UUID, session: DbSession) -> CompanyRead:
    company = await service.get_company(session, company_id)
    return CompanyRead.model_validate(company)


# ---------------------------------------------------------------------------
# Customers
# ---------------------------------------------------------------------------


@router.post(
    "/customers",
    response_model=CustomerRead,
    status_code=201,
    dependencies=[Depends(RequiresPermission("masterdata.customer.create"))],
)
async def create_customer(payload: CustomerCreate, session: DbSession) -> CustomerRead:
    customer = await service.create_customer(session, payload)
    return CustomerRead.model_validate(customer)


@router.get(
    "/customers",
    response_model=list[CustomerRead],
    dependencies=[Depends(RequiresPermission("masterdata.customer.read"))],
)
async def list_customers(session: DbSession) -> list[CustomerRead]:
    customers = await service.list_customers(session)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.CUSTOMER,
        [c.id for c in customers],
        field_name="name",
    )
    return [
        (dto.model_copy(update={"name": tx_map[c.id]}) if c.id in tx_map else dto)
        for c in customers
        for dto in (CustomerRead.model_validate(c),)
    ]


@router.get(
    "/customers/{customer_id}",
    response_model=CustomerRead,
    dependencies=[Depends(RequiresPermission("masterdata.customer.read"))],
)
async def get_customer(customer_id: uuid.UUID, session: DbSession) -> CustomerRead:
    customer = await service.get_customer(session, customer_id)
    dto = CustomerRead.model_validate(customer)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.CUSTOMER,
        [customer.id],
        field_name="name",
    )
    return dto.model_copy(update={"name": tx_map[customer.id]}) if customer.id in tx_map else dto


@router.patch(
    "/customers/{customer_id}",
    response_model=CustomerRead,
    dependencies=[Depends(RequiresPermission("masterdata.customer.update"))],
)
async def update_customer(
    customer_id: uuid.UUID, payload: CustomerUpdate, session: DbSession
) -> CustomerRead:
    customer = await service.update_customer(session, customer_id, payload)
    return CustomerRead.model_validate(customer)


@router.delete(
    "/customers/{customer_id}",
    status_code=204,
    response_model=None,
    dependencies=[Depends(RequiresPermission("masterdata.customer.delete"))],
)
async def delete_customer(customer_id: uuid.UUID, session: DbSession) -> None:
    await service.delete_customer(session, customer_id)


# ---------------------------------------------------------------------------
# Suppliers (ADR-014)
# ---------------------------------------------------------------------------


@router.post(
    "/suppliers",
    response_model=SupplierRead,
    status_code=201,
    dependencies=[Depends(RequiresPermission("masterdata.supplier.create"))],
)
async def create_supplier(payload: SupplierCreate, session: DbSession) -> SupplierRead:
    supplier = await service.create_supplier(session, payload)
    return SupplierRead.model_validate(supplier)


@router.get(
    "/suppliers",
    response_model=list[SupplierRead],
    dependencies=[Depends(RequiresPermission("masterdata.supplier.read"))],
)
async def list_suppliers(session: DbSession) -> list[SupplierRead]:
    suppliers = await service.list_suppliers(session)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.SUPPLIER,
        [s.id for s in suppliers],
        field_name="name",
    )
    return [
        (dto.model_copy(update={"name": tx_map[s.id]}) if s.id in tx_map else dto)
        for s in suppliers
        for dto in (SupplierRead.model_validate(s),)
    ]


@router.get(
    "/suppliers/{supplier_id}",
    response_model=SupplierRead,
    dependencies=[Depends(RequiresPermission("masterdata.supplier.read"))],
)
async def get_supplier(supplier_id: uuid.UUID, session: DbSession) -> SupplierRead:
    supplier = await service.get_supplier(session, supplier_id)
    dto = SupplierRead.model_validate(supplier)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.SUPPLIER,
        [supplier.id],
        field_name="name",
    )
    return dto.model_copy(update={"name": tx_map[supplier.id]}) if supplier.id in tx_map else dto


@router.patch(
    "/suppliers/{supplier_id}",
    response_model=SupplierRead,
    dependencies=[Depends(RequiresPermission("masterdata.supplier.update"))],
)
async def update_supplier(
    supplier_id: uuid.UUID, payload: SupplierUpdate, session: DbSession
) -> SupplierRead:
    supplier = await service.update_supplier(session, supplier_id, payload)
    return SupplierRead.model_validate(supplier)


@router.delete(
    "/suppliers/{supplier_id}",
    status_code=204,
    response_model=None,
    dependencies=[Depends(RequiresPermission("masterdata.supplier.delete"))],
)
async def delete_supplier(supplier_id: uuid.UUID, session: DbSession) -> None:
    await service.delete_supplier(session, supplier_id)


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------


@router.post(
    "/products",
    response_model=ProductRead,
    status_code=201,
    dependencies=[Depends(RequiresPermission("masterdata.product.create"))],
)
async def create_product(payload: ProductCreate, session: DbSession) -> ProductRead:
    product = await service.create_product(session, payload)
    return ProductRead.model_validate(product)


@router.get(
    "/products",
    response_model=list[ProductRead],
    dependencies=[Depends(RequiresPermission("masterdata.product.read"))],
)
async def list_products(session: DbSession) -> list[ProductRead]:
    products = await service.list_products(session)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.PRODUCT,
        [p.id for p in products],
        field_name="name",
    )
    return [
        (dto.model_copy(update={"name": tx_map[p.id]}) if p.id in tx_map else dto)
        for p in products
        for dto in (ProductRead.model_validate(p),)
    ]


@router.get(
    "/products/{product_id}",
    response_model=ProductRead,
    dependencies=[Depends(RequiresPermission("masterdata.product.read"))],
)
async def get_product(product_id: uuid.UUID, session: DbSession) -> ProductRead:
    product = await service.get_product(session, product_id)
    dto = ProductRead.model_validate(product)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.PRODUCT,
        [product.id],
        field_name="name",
    )
    return dto.model_copy(update={"name": tx_map[product.id]}) if product.id in tx_map else dto


@router.patch(
    "/products/{product_id}",
    response_model=ProductRead,
    dependencies=[Depends(RequiresPermission("masterdata.product.update"))],
)
async def update_product(
    product_id: uuid.UUID, payload: ProductUpdate, session: DbSession
) -> ProductRead:
    product = await service.update_product(session, product_id, payload)
    return ProductRead.model_validate(product)


@router.delete(
    "/products/{product_id}",
    status_code=204,
    response_model=None,
    dependencies=[Depends(RequiresPermission("masterdata.product.delete"))],
)
async def delete_product(product_id: uuid.UUID, session: DbSession) -> None:
    await service.delete_product(session, product_id)


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


@router.post(
    "/accounts",
    response_model=AccountRead,
    status_code=201,
    dependencies=[Depends(RequiresPermission("masterdata.account.create"))],
)
async def create_account(payload: AccountCreate, session: DbSession) -> AccountRead:
    account = await service.create_account(session, payload)
    return AccountRead.model_validate(account)


@router.get(
    "/accounts",
    response_model=list[AccountRead],
    dependencies=[Depends(RequiresPermission("masterdata.account.read"))],
)
async def list_accounts(session: DbSession) -> list[AccountRead]:
    accounts = await service.list_accounts(session)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.ACCOUNT,
        [a.id for a in accounts],
        field_name="name",
    )
    return [
        (dto.model_copy(update={"name": tx_map[a.id]}) if a.id in tx_map else dto)
        for a in accounts
        for dto in (AccountRead.model_validate(a),)
    ]


@router.get(
    "/accounts/{account_id}",
    response_model=AccountRead,
    dependencies=[Depends(RequiresPermission("masterdata.account.read"))],
)
async def get_account(account_id: uuid.UUID, session: DbSession) -> AccountRead:
    account = await service.get_account(session, account_id)
    dto = AccountRead.model_validate(account)
    tx_map = await resolve_entity_translations(
        session,
        TranslatableEntityType.ACCOUNT,
        [account.id],
        field_name="name",
    )
    return dto.model_copy(update={"name": tx_map[account.id]}) if account.id in tx_map else dto


@router.patch(
    "/accounts/{account_id}",
    response_model=AccountRead,
    dependencies=[Depends(RequiresPermission("masterdata.account.update"))],
)
async def update_account(
    account_id: uuid.UUID, payload: AccountUpdate, session: DbSession
) -> AccountRead:
    account = await service.update_account(session, account_id, payload)
    return AccountRead.model_validate(account)


@router.delete(
    "/accounts/{account_id}",
    status_code=204,
    response_model=None,
    dependencies=[Depends(RequiresPermission("masterdata.account.delete"))],
)
async def delete_account(account_id: uuid.UUID, session: DbSession) -> None:
    await service.delete_account(session, account_id)


# ---------------------------------------------------------------------------
# UoM / UoM conversion (global reference data - read only via HTTP)
# ---------------------------------------------------------------------------


@router.get(
    "/uom",
    response_model=list[UomRead],
    dependencies=[Depends(Public())],
)
async def list_uoms(session: DbSession) -> list[UomRead]:
    uoms = await service.list_uoms(session)
    tx_map = await resolve_global_translations(
        session,
        GlobalTranslatableEntityType.UOM,
        [u.code for u in uoms],
        field_name="name",
    )
    return [
        (dto.model_copy(update={"name": tx_map[u.code]}) if u.code in tx_map else dto)
        for u in uoms
        for dto in (UomRead.model_validate(u),)
    ]


@router.get(
    "/uom-conversions",
    response_model=list[UomConversionRead],
    dependencies=[Depends(RequiresPermission("masterdata.uom_conversion.read"))],
)
async def list_uom_conversions(session: DbSession) -> list[UomConversionRead]:
    conversions = await service.list_uom_conversions(session)
    return [UomConversionRead.model_validate(c) for c in conversions]


# ---------------------------------------------------------------------------
# Currencies / exchange rates (global reference data - read only via HTTP)
# ---------------------------------------------------------------------------


@router.get(
    "/currencies",
    response_model=list[CurrencyRead],
    dependencies=[Depends(Public())],
)
async def list_currencies(session: DbSession) -> list[CurrencyRead]:
    currencies = await service.list_currencies(session)
    tx_map = await resolve_global_translations(
        session,
        GlobalTranslatableEntityType.CURRENCY,
        [c.code for c in currencies],
        field_name="name",
    )
    return [
        (dto.model_copy(update={"name": tx_map[c.code]}) if c.code in tx_map else dto)
        for c in currencies
        for dto in (CurrencyRead.model_validate(c),)
    ]


@router.get(
    "/exchange-rates",
    response_model=list[ExchangeRateRead],
    dependencies=[Depends(RequiresPermission("masterdata.exchange_rate.read"))],
)
async def list_exchange_rates(session: DbSession) -> list[ExchangeRateRead]:
    rates = await service.list_exchange_rates(session)
    return [ExchangeRateRead.model_validate(r) for r in rates]


@router.get(
    "/exchange-rates/resolve",
    response_model=ExchangeRateResolveRead,
    dependencies=[Depends(RequiresPermission("masterdata.exchange_rate.read"))],
)
async def resolve_exchange_rate(
    session: DbSession,
    from_currency: str,
    to_currency: str,
    as_of_date: date,
) -> ExchangeRateResolveRead:
    return await service.resolve_exchange_rate_read(
        session,
        from_currency=from_currency,
        to_currency=to_currency,
        as_of_date=as_of_date,
    )
