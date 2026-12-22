"""Unit tests for the integration Core Port (ADR-013 / Week 13 Slice A)."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, DomainValidationError
from app.core.integration import (
    EXPORT_SUPPORTED_ENTITIES,
    IMPORT_SUPPORTED_ENTITIES,
    BatchEntityType,
    BatchImportValidationError,
    IntegrationError,
    UnsupportedBatchEntityError,
    get_export_provider,
    is_supported_export_entity,
    is_supported_import_entity,
    register_export_provider,
    reset_export_providers,
)


@pytest.fixture(autouse=True)
def _clean_export_providers() -> Any:
    """Save and restore export providers around port tests."""
    from app.core import integration

    original = dict(integration._export_providers)
    reset_export_providers()
    yield
    reset_export_providers()
    integration._export_providers.update(original)


def test_batch_entity_type_enums() -> None:
    assert len(BatchEntityType) == 18
    assert BatchEntityType.CUSTOMER.value == "customer"
    assert BatchEntityType.SUPPLIER.value == "supplier"
    assert BatchEntityType.PRODUCT.value == "product"
    assert BatchEntityType.ACCOUNT.value == "account"
    assert BatchEntityType.SALES_ORDER.value == "sales_order"
    assert BatchEntityType.PURCHASE_ORDER.value == "purchase_order"
    assert BatchEntityType.INVOICE.value == "invoice"
    assert BatchEntityType.PAYMENT.value == "payment"
    assert BatchEntityType.VENDOR_BILL.value == "vendor_bill"
    assert BatchEntityType.VENDOR_PAYMENT.value == "vendor_payment"
    assert BatchEntityType.JOURNAL_ENTRY.value == "journal_entry"
    assert BatchEntityType.STOCK_SUMMARY.value == "stock_summary"
    assert BatchEntityType.COST_ADJUSTMENT.value == "cost_adjustment"
    assert BatchEntityType.PRODUCT_COST_SUMMARY.value == "product_cost_summary"
    assert BatchEntityType.BOM.value == "bom"
    assert BatchEntityType.WORK_ORDER.value == "work_order"
    assert BatchEntityType.AUDIT_LOG.value == "audit_log"
    assert BatchEntityType.ENTITY_TRANSLATION.value == "entity_translation"


def test_supported_entity_subsets() -> None:
    expected_import = frozenset(
        {
            BatchEntityType.CUSTOMER,
            BatchEntityType.SUPPLIER,
            BatchEntityType.PRODUCT,
            BatchEntityType.ACCOUNT,
        }
    )
    assert expected_import == IMPORT_SUPPORTED_ENTITIES
    assert frozenset(BatchEntityType) == EXPORT_SUPPORTED_ENTITIES

    # is_supported_import_entity
    assert is_supported_import_entity(BatchEntityType.CUSTOMER) is True
    assert is_supported_import_entity(BatchEntityType.SUPPLIER) is True
    assert is_supported_import_entity("customer") is True
    assert is_supported_import_entity("supplier") is True
    assert is_supported_import_entity("product") is True
    assert is_supported_import_entity("account") is True
    assert is_supported_import_entity("sales_order") is False
    assert is_supported_import_entity("purchase_order") is False
    assert is_supported_import_entity("vendor_bill") is False
    assert is_supported_import_entity("vendor_payment") is False
    assert is_supported_import_entity("audit_log") is False
    assert is_supported_import_entity("entity_translation") is False
    assert is_supported_import_entity("nonexistent") is False

    # is_supported_export_entity
    assert is_supported_export_entity(BatchEntityType.SALES_ORDER) is True
    assert is_supported_export_entity(BatchEntityType.PURCHASE_ORDER) is True
    assert is_supported_export_entity(BatchEntityType.VENDOR_BILL) is True
    assert is_supported_export_entity(BatchEntityType.VENDOR_PAYMENT) is True
    assert is_supported_export_entity(BatchEntityType.AUDIT_LOG) is True
    assert is_supported_export_entity(BatchEntityType.ENTITY_TRANSLATION) is True
    assert is_supported_export_entity("sales_order") is True
    assert is_supported_export_entity("purchase_order") is True
    assert is_supported_export_entity("vendor_bill") is True
    assert is_supported_export_entity("vendor_payment") is True
    assert is_supported_export_entity("stock_summary") is True
    assert is_supported_export_entity("audit_log") is True
    assert is_supported_export_entity("entity_translation") is True
    assert is_supported_export_entity("nonexistent") is False


def test_exceptions_hierarchy() -> None:
    assert issubclass(IntegrationError, AppError)
    assert issubclass(UnsupportedBatchEntityError, DomainValidationError)
    assert issubclass(UnsupportedBatchEntityError, IntegrationError)
    assert issubclass(BatchImportValidationError, DomainValidationError)
    assert issubclass(BatchImportValidationError, IntegrationError)


@pytest.mark.asyncio
async def test_register_and_get_export_provider() -> None:
    assert get_export_provider(BatchEntityType.SALES_ORDER) is None
    assert get_export_provider("sales_order") is None

    mock_provider = AsyncMock(return_value=[{"order_no": "SO-001", "total": "100.00"}])
    register_export_provider(BatchEntityType.SALES_ORDER, mock_provider)

    provider = get_export_provider("sales_order")
    assert provider is mock_provider
    assert provider is not None

    mock_session = AsyncMock(spec=AsyncSession)
    company_id = uuid.uuid4()
    rows = await provider(mock_session, company_id)
    assert rows == [{"order_no": "SO-001", "total": "100.00"}]
    mock_provider.assert_awaited_once_with(mock_session, company_id)

    reset_export_providers()
    assert get_export_provider(BatchEntityType.SALES_ORDER) is None
