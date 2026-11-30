"""MOF 81-byte fixed-width ASCII VAT declaration media file (BLTXT) generator (ADR-019).

Layout specification (Ministry of Finance Electronic VAT Media Filing):
- [01..02]  2B : Format Code (21..29, 31..36)
- [03..11]  9B : Declarant Tax Registration No (稅籍編號)
- [12..18]  7B : Sequential Record Number (0000001..9999999)
- [19..23]  5B : Actual Voucher ROC Year-Month (YYYMM, e.g. 11401 for Jan 2025)
- [24..31]  8B : Buyer Tax ID (8 digits, or 8 spaces for B2C / voided output GUI)
- [32..39]  8B : Seller Tax ID (8 digits or 8 spaces)
- [40..49] 10B : GUI Track (2B) + 8-digit Number (8B), or Other Cert No padded 10B
- [50..61] 12B : Sales Amount in integer TWD (12 zero-padded digits)
- [62..62]  1B : Tax Type Code ('1' taxable, '2' zero-rated, '3' exempt, 'F' voided output GUI)
- [63..72] 10B : Tax Amount in integer TWD (10 zero-padded digits)
- [73..73]  1B : Input Deduction Code ('1'..'4' for active input; ' ' otherwise)
- [74..78]  5B : Reserved spaces (5B)
- [79..79]  1B : Special Tax / Customs Indicator (1B space default)
- [80..80]  1B : Summary Consolidation Flag (1B space default)
- [81..81]  1B : Miscellaneous Reserve Indicator (1B space default)
Total per record = strictly 81 ASCII bytes (+ CRLF).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.plugins.tw_tax.models import (
    TaxDirection,
    TaxType,
    TaxVoucherStatus,
    TwTaxVoucher,
)

MEDIA_RECORD_BYTE_LENGTH = 81

_TAX_TYPE_CODE: dict[TaxType, str] = {
    TaxType.TAXABLE: "1",
    TaxType.ZERO_RATED: "2",
    TaxType.EXEMPT: "3",
    TaxType.SPECIAL: "1",
}


def _ascii_fixed(value: str | None, width: int, *, pad_char: str = " ") -> str:
    raw = value or ""
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in raw):
        raise ValueError(
            f"MOF 401 media field contains non-printable or non-ASCII characters: {raw!r}"
        )
    if len(raw) >= width:
        return raw[:width]
    return raw.ljust(width, pad_char)


def _format_voucher_roc_ym(voucher_date: date) -> str:
    roc_year = voucher_date.year - 1911
    if roc_year <= 0 or roc_year > 999:
        raise ValueError(
            f"Voucher date {voucher_date} is outside 3-digit ROC year range (1912..2910)"
        )
    return f"{roc_year:03d}{voucher_date.month:02d}"


def _format_int_field(amount: Decimal, width: int) -> str:
    val = int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if val < 0:
        raise ValueError(f"Media file amount cannot be negative: {val}")
    rendered = f"{val:0{width}d}"
    if len(rendered) > width:
        raise ValueError(f"Amount {val} exceeds {width}-digit field limit")
    return rendered


def format_media_record(
    voucher: TwTaxVoucher,
    *,
    seq_no: int,
    declarant_tax_reg_no: str,
    declarant_ban: str,
) -> str:
    """Format one tax voucher row into a strictly 81-byte ASCII MOF BLTXT record."""
    fmt_code = _ascii_fixed(voucher.format_code, 2)
    tax_reg = _ascii_fixed(declarant_tax_reg_no, 9, pad_char="0")
    if seq_no <= 0 or seq_no > 9_999_999:
        raise ValueError(f"seq_no {seq_no} out of 7-digit range")
    seq_field = f"{seq_no:07d}"
    roc_ym = _format_voucher_roc_ym(voucher.voucher_date)

    is_void = voucher.status == TaxVoucherStatus.VOIDED
    if voucher.direction == TaxDirection.OUTPUT:
        buyer_ban = " " * 8 if is_void else _ascii_fixed(voucher.counterparty_tax_id, 8)
        seller_ban = _ascii_fixed(declarant_ban, 8)
    else:
        buyer_ban = _ascii_fixed(declarant_ban, 8)
        seller_ban = _ascii_fixed(voucher.counterparty_tax_id, 8)

    if voucher.gui_number:
        doc_no_field = _ascii_fixed(voucher.gui_number.upper(), 10)
    elif voucher.other_cert_no:
        doc_no_field = _ascii_fixed(voucher.other_cert_no.upper(), 10)
    else:
        doc_no_field = " " * 10

    if is_void:
        sales_field = _format_int_field(Decimal("0"), 12)
        tax_code = "F"
        tax_field = _format_int_field(Decimal("0"), 10)
        deduct_field = " "
    else:
        sales_field = _format_int_field(voucher.sales_amount, 12)
        tax_code = _TAX_TYPE_CODE[voucher.tax_type]
        tax_field = _format_int_field(voucher.tax_amount, 10)
        deduct_field = (
            _ascii_fixed(voucher.deduction_code, 1)
            if voucher.direction == TaxDirection.INPUT
            else " "
        )

    reserved_tail = " " * 8  # bytes 74-78 (5) + 79 (1) + 80 (1) + 81 (1)
    record = (
        f"{fmt_code}"
        f"{tax_reg}"
        f"{seq_field}"
        f"{roc_ym}"
        f"{buyer_ban}"
        f"{seller_ban}"
        f"{doc_no_field}"
        f"{sales_field}"
        f"{tax_code}"
        f"{tax_field}"
        f"{deduct_field}"
        f"{reserved_tail}"
    )
    encoded = record.encode("ascii")
    if len(encoded) != MEDIA_RECORD_BYTE_LENGTH:
        raise AssertionError(
            f"MOF 401 record length invariant violated: expected {MEDIA_RECORD_BYTE_LENGTH}, "
            f"got {len(encoded)}"
        )
    return record


def build_401_media_txt(
    vouchers: Sequence[TwTaxVoucher],
    *,
    declarant_tax_reg_no: str,
    declarant_ban: str,
) -> str:
    """Build deterministic CRLF-delimited 81-byte ASCII MOF 401 media filing TXT payload."""
    records: list[str] = []
    seq = 1
    for v in vouchers:
        # Per MOF BLTXT spec, only voided OUTPUT GUI invoices emit 'F' records;
        # voided input bills, voided allowances, and voided non-GUI drafts are omitted.
        if v.status == TaxVoucherStatus.VOIDED and not (
            v.direction == TaxDirection.OUTPUT and not v.is_allowance and bool(v.gui_number)
        ):
            continue
        records.append(
            format_media_record(
                v,
                seq_no=seq,
                declarant_tax_reg_no=declarant_tax_reg_no,
                declarant_ban=declarant_ban,
            )
        )
        seq += 1
    return "\r\n".join(records) + ("\r\n" if records else "")
