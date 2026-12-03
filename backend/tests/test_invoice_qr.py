"""D32-1 发票二维码解析/解码测试。

全部使用虚构字符串与现场生成的二维码图片，不含任何真实发票、号码、税号或企业名称。
"""

from __future__ import annotations

import io
import time
from datetime import date, timedelta
from decimal import Decimal

import pytest
import qrcode
from PIL import Image, ImageFilter

from app.services.invoice_qr import (
    InvoiceQR,
    decode_invoice_qr,
    decode_invoice_qr_from_file,
    parse_invoice_qr,
)

# 虚构数据：16 位前缀 + 4 位序号 = 20 位；日期 2026-01-15；金额均为编造。
DIGITAL_NUMBER = "2600000000000000" + "0001"
DIGITAL_TEXT = (
    f"01,32,,{DIGITAL_NUMBER},100.00,20260115,01234567890123456789,ABC"
)
RAIL_NUMBER = "2600000000000000" + "0002"
RAIL_TEXT = f"01,51,,{RAIL_NUMBER},55.50,20260116,,XYZ"
OLD_CODE = "123456789012"
OLD_NUMBER = "12345678"
OLD_TEXT = f"01,04,{OLD_CODE},{OLD_NUMBER},88.50,20260115,12345678901234567890,XYZ"


def _qr_image(text: str, box_size: int = 10) -> Image.Image:
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=4,
    )
    qr.add_data(text)
    qr.make(fit=True)
    return qr.make_image(fill_color="black", back_color="white").convert("RGB")


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_digital_kind_32_uses_total_amount() -> None:
    qr = parse_invoice_qr(DIGITAL_TEXT)
    assert isinstance(qr, InvoiceQR)
    assert qr.kind_code == "32"
    assert qr.invoice_code == ""
    assert qr.invoice_number == DIGITAL_NUMBER
    assert qr.amount == Decimal("100.00")
    assert qr.amount_is_total is True
    assert qr.date == date(2026, 1, 15)
    assert qr.check_code == "01234567890123456789"


def test_parse_rail_kind_51_uses_total_amount() -> None:
    qr = parse_invoice_qr(RAIL_TEXT)
    assert qr is not None
    assert qr.kind_code == "51"
    assert qr.invoice_code == ""
    assert qr.invoice_number == RAIL_NUMBER
    assert qr.amount == Decimal("55.50")
    assert qr.amount_is_total is True
    assert qr.check_code == ""


@pytest.mark.parametrize("code", ["1234567890", "123456789012"])
def test_parse_old_invoice_uses_untaxed_amount(code: str) -> None:
    qr = parse_invoice_qr(f"01,04,{code},{OLD_NUMBER},88.50,20260115,CHECK,XYZ")
    assert qr is not None
    assert qr.kind_code == "04"
    assert qr.invoice_code == code
    assert qr.invoice_number == OLD_NUMBER
    assert qr.amount == Decimal("88.50")
    assert qr.amount_is_total is False


def test_parse_old_invoice_with_12_digit_code() -> None:
    qr = parse_invoice_qr(OLD_TEXT)
    assert qr is not None
    assert qr.invoice_code == OLD_CODE
    assert qr.invoice_number == OLD_NUMBER
    assert qr.amount_is_total is False


@pytest.mark.parametrize(
    "text",
    [
        "",
        " ",
        "01",
        "01,32",
        f"01,32,,{DIGITAL_NUMBER},100.00,20260115",  # 只有 6 段
        "https://example.com/invoice",
        "https://qr.alipay.com/0123456789",
        "134567890123456789",  # 付款码样式
        "random text that is not a QR payload",
        f"02,32,,{DIGITAL_NUMBER},100.00,20260115,CHECK,XYZ",  # 前缀错误
        f"01,3,,{DIGITAL_NUMBER},100.00,20260115,CHECK,XYZ",  # 种类不是两位
        f"01,32,,{'2' * 19},100.00,20260115,CHECK,XYZ",  # 数电号码 19 位
        f"01,32,,{OLD_NUMBER},100.00,20260115,CHECK,XYZ",  # 数电号码只有 8 位
        f"01,32,{OLD_CODE},{DIGITAL_NUMBER},100.00,20260115,CHECK,XYZ",
        f"01,04,{OLD_CODE},{DIGITAL_NUMBER},100.00,20260115,CHECK,XYZ",
    ],
)
def test_parse_rejects_non_invoice_or_bad_layout(text: str) -> None:
    assert parse_invoice_qr(text) is None


@pytest.mark.parametrize(
    "bad_date",
    [
        "20260230",  # 2 月没有 30 日
        "20261301",  # 13 月
        "2026011",   # 7 位
        "202601150", # 9 位
        "19991231",  # 2000 年以前
        "abcd0101",
    ],
)
def test_parse_rejects_bad_or_old_date(bad_date: str) -> None:
    text = f"01,32,,{DIGITAL_NUMBER},100.00,{bad_date},CHECK,XYZ"
    assert parse_invoice_qr(text) is None


def test_parse_rejects_future_date() -> None:
    future = (date.today() + timedelta(days=30)).strftime("%Y%m%d")
    text = f"01,32,,{DIGITAL_NUMBER},100.00,{future},CHECK,XYZ"
    assert parse_invoice_qr(text) is None


def test_parse_allows_tomorrow_date() -> None:
    tomorrow = (date.today() + timedelta(days=1)).strftime("%Y%m%d")
    text = f"01,32,,{DIGITAL_NUMBER},100.00,{tomorrow},CHECK,XYZ"
    qr = parse_invoice_qr(text)
    assert qr is not None
    assert qr.date == date.today() + timedelta(days=1)


@pytest.mark.parametrize("amount_text", ["abc", "", "-1.00", "1.234", "NaN", "1e3"])
def test_parse_unparseable_amount_keeps_qr_but_amount_none(amount_text: str) -> None:
    text = f"01,32,,{DIGITAL_NUMBER},{amount_text},20260115,CHECK,XYZ"
    qr = parse_invoice_qr(text)
    assert qr is not None
    assert qr.amount is None


def test_parse_strips_bom_whitespace_and_trailing_empty_fields() -> None:
    qr = parse_invoice_qr("\ufeff  " + DIGITAL_TEXT + "\n,,\t")
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER
    assert qr.check_code == "01234567890123456789"


def test_parse_accepts_seven_fields_with_empty_check_code() -> None:
    text = f"01,32,,{DIGITAL_NUMBER},100.00,20260115,"
    qr = parse_invoice_qr(text)
    assert qr is not None
    assert qr.check_code == ""


def test_parse_non_string_returns_none() -> None:
    assert parse_invoice_qr(None) is None  # type: ignore[arg-type]


def test_repr_does_not_leak_number_amount_or_check_code() -> None:
    qr = parse_invoice_qr(DIGITAL_TEXT)
    assert qr is not None
    rendered = repr(qr)
    assert DIGITAL_NUMBER not in rendered
    assert "100.00" not in rendered
    assert "01234567890123456789" not in rendered
    assert "amount=" not in rendered
    assert "invoice_number=" not in rendered
    assert "check_code=" not in rendered


# ---------------------------------------------------------------------------
# 解码
# ---------------------------------------------------------------------------


def test_decode_clean_qr() -> None:
    qr = decode_invoice_qr(_qr_image(DIGITAL_TEXT))
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER


def test_decode_qr_pasted_on_invoice_canvas_top_left() -> None:
    canvas = Image.new("RGB", (1400, 2000), "white")
    canvas.paste(_qr_image(DIGITAL_TEXT), (40, 40))
    qr = decode_invoice_qr(canvas)
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER


def test_decode_rotated_90_degrees() -> None:
    rotated = _qr_image(DIGITAL_TEXT).rotate(90, expand=True)
    qr = decode_invoice_qr(rotated)
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER


def test_decode_scaled_down_to_about_600_px() -> None:
    image = _qr_image(DIGITAL_TEXT, box_size=20)
    assert max(image.size) > 600
    scaled = image.resize((600, 600), Image.Resampling.LANCZOS)
    qr = decode_invoice_qr(scaled)
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER


def test_decode_slightly_blurred() -> None:
    blurred = _qr_image(DIGITAL_TEXT).filter(ImageFilter.GaussianBlur(1))
    qr = decode_invoice_qr(blurred)
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER


def test_decode_blank_image_returns_none() -> None:
    assert decode_invoice_qr(Image.new("RGB", (500, 400), "white")) is None


def test_decode_url_qr_returns_none() -> None:
    assert decode_invoice_qr(_qr_image("https://example.com/fictional")) is None


def test_decode_4000x4000_blank_within_budget() -> None:
    started = time.perf_counter()
    result = decode_invoice_qr(Image.new("RGB", (4000, 4000), "white"))
    elapsed = time.perf_counter() - started
    assert result is None
    assert elapsed < 1.5


# ---------------------------------------------------------------------------
# 文件入口
# ---------------------------------------------------------------------------


def test_file_helper_decodes_png_bytes() -> None:
    buffer = io.BytesIO()
    _qr_image(DIGITAL_TEXT).save(buffer, format="PNG")
    qr = decode_invoice_qr_from_file(buffer.getvalue(), "fictional-invoice.png")
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER


def test_file_helper_decodes_one_page_pdf() -> None:
    page = Image.new("RGB", (1400, 2000), "white")
    page.paste(_qr_image(DIGITAL_TEXT), (40, 40))
    buffer = io.BytesIO()
    page.save(buffer, format="PDF", resolution=150.0)

    qr = decode_invoice_qr_from_file(buffer.getvalue(), "fictional-invoice.pdf")
    assert qr is not None
    assert qr.invoice_number == DIGITAL_NUMBER


@pytest.mark.parametrize(
    ("data", "filename"),
    [
        (b"PK\x03\x04fictional-ofd-zip", "fictional-invoice.ofd"),
        (b"<?xml version='1.0'?><invoice/>", "fictional-invoice.xml"),
        (b"", "fictional-invoice.ofd"),
    ],
)
def test_file_helper_unsupported_formats_return_none(data: bytes, filename: str) -> None:
    assert decode_invoice_qr_from_file(data, filename) is None


@pytest.mark.parametrize(
    ("data", "filename"),
    [
        (b"this is not an image", "fictional-invoice.jpg"),
        (b"\x00\x01\x02\x03", "fictional-invoice.png"),
        (b"not a pdf", "fictional-invoice.pdf"),
        (b"this is not an image", ""),
    ],
)
def test_file_helper_garbage_returns_none(data: bytes, filename: str) -> None:
    assert decode_invoice_qr_from_file(data, filename) is None