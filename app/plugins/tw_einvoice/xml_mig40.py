"""Deterministic MOF MIG 4.0 XML generators for Taiwan e-invoices (ADR-019)."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from app.plugins.tw_common.validators import (
    TAIWAN_TZ,
    strip_illegal_xml_chars,
    to_taiwan_datetime,
)
from app.plugins.tw_einvoice.models import (
    EInvoiceCarrierType,
    EInvoiceTaxType,
    TwEInvoiceAllowance,
    TwEInvoiceDocument,
)

_TAX_TYPE_CODE_MAP: dict[EInvoiceTaxType, str] = {
    EInvoiceTaxType.TAXABLE: "1",
    EInvoiceTaxType.ZERO_RATED: "2",
    EInvoiceTaxType.EXEMPT: "3",
    EInvoiceTaxType.SPECIAL: "4",
}

_CARRIER_TYPE_CODE_MAP: dict[EInvoiceCarrierType, str] = {
    EInvoiceCarrierType.MOBILE_BARCODE: "3J0002",
    EInvoiceCarrierType.CDC_BARCODE: "CQ0001",
}


def _sub(parent: ET.Element, tag: str, text: str) -> ET.Element:
    elem = ET.SubElement(parent, tag)
    elem.text = strip_illegal_xml_chars(text)
    return elem


def _fmt_int_str(value: Decimal) -> str:
    return str(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _fmt_qty_price(value: Decimal) -> str:
    normalized = format(value.normalize(), "f")
    return normalized if "." not in normalized else normalized.rstrip("0").rstrip(".") or "0"


def _serialize_xml(root: ET.Element) -> str:
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


def compute_xml_sha256(xml_payload: str) -> str:
    """Compute SHA-256 hex digest of UTF-8 XML payload."""
    return hashlib.sha256(xml_payload.encode("utf-8")).hexdigest()


def _append_f0401_amount(root: ET.Element, doc: TwEInvoiceDocument, *, tax_rate: Decimal) -> None:
    amount_el = ET.SubElement(root, "Amount")
    is_b2c = doc.buyer_tax_id is None
    if doc.tax_type == EInvoiceTaxType.ZERO_RATED:
        sales_str = "0"
        free_str = "0"
        zero_str = _fmt_int_str(doc.total_amount if is_b2c else doc.sales_amount)
        tax_str = "0"
    elif doc.tax_type == EInvoiceTaxType.EXEMPT:
        sales_str = "0"
        free_str = _fmt_int_str(doc.total_amount if is_b2c else doc.sales_amount)
        zero_str = "0"
        tax_str = "0"
    elif is_b2c:
        # MOF MIG 4.0 F0401 B2C rule: Buyer/Identifier=0000000000 embeds tax in SalesAmount
        sales_str = _fmt_int_str(doc.total_amount)
        free_str = "0"
        zero_str = "0"
        tax_str = "0"
    else:
        sales_str = _fmt_int_str(doc.sales_amount)
        free_str = "0"
        zero_str = "0"
        tax_str = _fmt_int_str(doc.tax_amount)

    total_int = int(sales_str) + int(free_str) + int(zero_str) + int(tax_str)
    _sub(amount_el, "SalesAmount", sales_str)
    _sub(amount_el, "FreeTaxSalesAmount", free_str)
    _sub(amount_el, "ZeroTaxSalesAmount", zero_str)
    _sub(amount_el, "TaxType", _TAX_TYPE_CODE_MAP[doc.tax_type])
    _sub(
        amount_el,
        "TaxRate",
        "0" if doc.tax_type != EInvoiceTaxType.TAXABLE else _fmt_qty_price(tax_rate),
    )
    _sub(amount_el, "TaxAmount", tax_str)
    _sub(amount_el, "TotalAmount", str(total_int))


def build_f0401_xml(
    doc: TwEInvoiceDocument,
    *,
    seller_address: str = "",
    tax_rate: Decimal = Decimal("0.05"),
) -> str:
    """Render deterministic MOF MIG 4.0 F0401 XML for an issued invoice."""
    root = ET.Element("Invoice", {"xmlns": "urn:GEINV:eInvoiceMessage:F0401:4.0"})

    main = ET.SubElement(root, "Main")
    _sub(main, "InvoiceNumber", doc.gui_number)
    _sub(main, "InvoiceDate", doc.issued_date.strftime("%Y%m%d"))
    issued_tw = to_taiwan_datetime(doc.issued_at)
    _sub(main, "InvoiceTime", issued_tw.strftime("%H:%M:%S"))

    seller = ET.SubElement(main, "Seller")
    _sub(seller, "Identifier", doc.seller_tax_id)
    _sub(seller, "Name", doc.seller_name)
    if seller_address:
        _sub(seller, "Address", seller_address)

    buyer = ET.SubElement(main, "Buyer")
    _sub(buyer, "Identifier", doc.buyer_tax_id or "0000000000")
    _sub(buyer, "Name", doc.buyer_name)

    _sub(main, "InvoiceType", "07")
    donate_mark = "1" if doc.carrier_type == EInvoiceCarrierType.LOVE_CODE else "0"
    _sub(main, "DonateMark", donate_mark)
    if doc.carrier_type in _CARRIER_TYPE_CODE_MAP and doc.carrier_id:
        _sub(main, "CarrierType", _CARRIER_TYPE_CODE_MAP[doc.carrier_type])
        _sub(main, "CarrierId1", doc.carrier_id)
        _sub(main, "CarrierId2", doc.carrier_id)
    if doc.carrier_type == EInvoiceCarrierType.LOVE_CODE and doc.love_code:
        _sub(main, "NPOBAN", doc.love_code)
    _sub(main, "PrintMark", doc.print_mark)
    _sub(main, "RandomNumber", doc.random_number)

    details = ET.SubElement(root, "Details")
    for line in doc.lines:
        item = ET.SubElement(details, "ProductItem")
        _sub(item, "Description", line.description)
        _sub(item, "Quantity", _fmt_qty_price(line.qty))
        if line.unit:
            _sub(item, "Unit", line.unit)
        _sub(item, "UnitPrice", _fmt_qty_price(line.unit_price))
        _sub(item, "Amount", _fmt_qty_price(line.amount))
        _sub(item, "SequenceNumber", f"{line.line_no:03d}")

    _append_f0401_amount(root, doc, tax_rate=tax_rate)
    return _serialize_xml(root)


def build_f0501_xml(doc: TwEInvoiceDocument) -> str:
    """Render deterministic MOF MIG 4.0 F0501 XML for a voided invoice."""
    root = ET.Element("CancelInvoice", {"xmlns": "urn:GEINV:eInvoiceMessage:F0501:4.0"})
    voided_tw = to_taiwan_datetime(doc.voided_at or datetime.now(TAIWAN_TZ))
    _sub(root, "CancelInvoiceNumber", doc.gui_number)
    _sub(root, "InvoiceDate", doc.issued_date.strftime("%Y%m%d"))
    _sub(root, "BuyerId", doc.buyer_tax_id or "0000000000")
    _sub(root, "SellerId", doc.seller_tax_id)
    _sub(root, "CancelDate", voided_tw.strftime("%Y%m%d"))
    _sub(root, "CancelTime", voided_tw.strftime("%H:%M:%S"))
    _sub(root, "CancelReason", doc.void_reason or "Voided")
    return _serialize_xml(root)


def build_g0401_xml(
    doc: TwEInvoiceDocument,
    allowance: TwEInvoiceAllowance,
    *,
    original_line_nos: list[int] | None = None,
) -> str:
    """Render deterministic MOF MIG 4.0 G0401 XML for an issued allowance."""
    root = ET.Element("Allowance", {"xmlns": "urn:GEINV:eInvoiceMessage:G0401:4.0"})
    main = ET.SubElement(root, "Main")
    _sub(main, "AllowanceNumber", allowance.allowance_no)
    _sub(main, "AllowanceDate", allowance.allowance_date.strftime("%Y%m%d"))

    seller = ET.SubElement(main, "Seller")
    _sub(seller, "Identifier", doc.seller_tax_id)
    _sub(seller, "Name", doc.seller_name)

    buyer = ET.SubElement(main, "Buyer")
    _sub(buyer, "Identifier", doc.buyer_tax_id or "0000000000")
    _sub(buyer, "Name", doc.buyer_name)

    _sub(main, "AllowanceType", allowance.allowance_type)

    details = ET.SubElement(root, "Details")
    for idx, line in enumerate(allowance.lines):
        orig_seq = (
            original_line_nos[idx]
            if original_line_nos is not None and idx < len(original_line_nos)
            else line.line_no
        )
        item = ET.SubElement(details, "ProductItem")
        _sub(item, "OriginalInvoiceDate", doc.issued_date.strftime("%Y%m%d"))
        _sub(item, "OriginalInvoiceNumber", doc.gui_number)
        _sub(item, "OriginalSequenceNumber", f"{orig_seq:03d}")
        _sub(item, "OriginalDescription", line.description)
        _sub(item, "Quantity", _fmt_qty_price(line.qty))
        _sub(item, "UnitPrice", _fmt_qty_price(line.unit_price))
        _sub(item, "Amount", _fmt_int_str(line.amount))
        _sub(item, "Tax", _fmt_int_str(line.tax))
        _sub(item, "AllowanceSequenceNumber", f"{line.line_no:03d}")
        _sub(item, "TaxType", _TAX_TYPE_CODE_MAP[allowance.tax_type])

    amount_el = ET.SubElement(root, "Amount")
    _sub(amount_el, "TaxAmount", _fmt_int_str(allowance.tax_amount))
    _sub(amount_el, "TotalAmount", _fmt_int_str(allowance.sales_amount))
    return _serialize_xml(root)


def build_g0501_xml(doc: TwEInvoiceDocument, allowance: TwEInvoiceAllowance) -> str:
    """Render deterministic MOF MIG 4.0 G0501 XML for a voided allowance."""
    root = ET.Element("CancelAllowance", {"xmlns": "urn:GEINV:eInvoiceMessage:G0501:4.0"})
    voided_tw = to_taiwan_datetime(allowance.voided_at or datetime.now(TAIWAN_TZ))
    _sub(root, "CancelAllowanceNumber", allowance.allowance_no)
    _sub(root, "AllowanceDate", allowance.allowance_date.strftime("%Y%m%d"))
    _sub(root, "BuyerId", doc.buyer_tax_id or "0000000000")
    _sub(root, "SellerId", doc.seller_tax_id)
    _sub(root, "CancelDate", voided_tw.strftime("%Y%m%d"))
    _sub(root, "CancelTime", voided_tw.strftime("%H:%M:%S"))
    _sub(root, "CancelReason", allowance.void_reason or allowance.reason or "Voided")
    return _serialize_xml(root)
