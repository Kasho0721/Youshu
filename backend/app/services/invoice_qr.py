"""发票二维码解析与解码（D32-1）。

只做两件事：
- ``parse_invoice_qr``：把二维码文本解析成 ``InvoiceQR``；不是发票二维码一律返回 ``None``；
- ``decode_invoice_qr`` / ``decode_invoice_qr_from_file``：从图片/PDF 中找出发票二维码。

安全与隐私：
- 二维码文本、发票号码、金额、校验码都不写日志、不放进 ``repr``；
- 所有入口都不抛异常，识别失败只返回 ``None``；
- 不访问网络、不落盘。
"""

from __future__ import annotations

import io
import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import numpy as np
import pypdfium2 as pdfium
import zxingcpp
from PIL import Image, ImageFilter, ImageOps

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

_MIN_DATE = date(2000, 1, 1)

_PREFIX = "01"
_KIND_RE = re.compile(r"^[0-9]{2}$")
_OLD_INVOICE_CODE_RE = re.compile(r"^(?:[0-9]{10}|[0-9]{12})$")
_DIGITAL_INVOICE_NUMBER_RE = re.compile(r"^[0-9]{20}$")
_OLD_INVOICE_NUMBER_RE = re.compile(r"^[0-9]{8}$")
_DATE_RE = re.compile(r"^[0-9]{8}$")
# 只接受普通十进制写法（最多两位小数、非负）；不认科学计数法/NaN/Infinity。
_AMOUNT_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]{1,2})?|\.[0-9]{1,2})$")


@dataclass(frozen=True)
class InvoiceQR:
    """一张发票二维码里的结构化信息。"""

    kind_code: str          # 种类代码，如 "01" / "04" / "10" / "31" / "32" / "51" / "61"
    invoice_code: str       # 数电票为空字符串
    invoice_number: str     # 数电票 20 位；旧票 8 位
    amount: Decimal | None
    amount_is_total: bool   # True → 价税合计；False → 不含税金额
    date: date | None
    check_code: str         # 可能为空字符串

    def __repr__(self) -> str:
        # 发票号码、金额、校验码均可能识别企业信息，严禁出现在 repr / 日志中。
        return f"InvoiceQR(kind_code={self.kind_code!r}, date={self.date!r})"


def _parse_amount(raw: str) -> Decimal | None:
    """金额解析失败返回 None（二维码本身仍有效）。"""
    if not raw or not _AMOUNT_RE.fullmatch(raw):
        return None
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount


def _parse_date(raw: str) -> date | None:
    if not _DATE_RE.fullmatch(raw):
        return None
    try:
        parsed = datetime.strptime(raw, "%Y%m%d").date()
    except ValueError:
        return None
    if parsed < _MIN_DATE or parsed > date.today() + timedelta(days=1):
        return None
    return parsed


def parse_invoice_qr(text: str) -> InvoiceQR | None:
    """解析发票二维码文本；任何不符合发票布局的内容都返回 None。"""
    try:
        if not isinstance(text, str):
            return None

        cleaned = text.strip().lstrip("\ufeff").strip()
        if not cleaned:
            return None

        fields = [part.strip() for part in cleaned.split(",")]
        # 布局：01,种类,发票代码,发票号码,金额,开票日期,校验码,随机/CRC
        if len(fields) < 7 or fields[0] != _PREFIX:
            return None

        kind_code = fields[1]
        if not _KIND_RE.fullmatch(kind_code):
            return None

        invoice_code = fields[2]
        invoice_number = fields[3]
        if invoice_code == "":
            # 数电票：发票代码为空，号码 20 位。
            if not _DIGITAL_INVOICE_NUMBER_RE.fullmatch(invoice_number):
                return None
            amount_is_total = True
        else:
            # 旧版发票：发票代码 10/12 位，号码 8 位。
            if not _OLD_INVOICE_CODE_RE.fullmatch(invoice_code):
                return None
            if not _OLD_INVOICE_NUMBER_RE.fullmatch(invoice_number):
                return None
            amount_is_total = False

        # 金额语义（verified on sample invoices by the project owner, 2026-11）：
        # - 数电票（代码空 + 20 位号码；含 31/32/51 铁路电子客票、61 航空电子客票
        #   等所有此布局的票种）：金额为价税合计/含税票价；
        # - 旧版发票（10/12 位代码 + 8 位号码）：金额为不含税金额。
        parsed_date = _parse_date(fields[5])
        if parsed_date is None:
            return None

        amount = _parse_amount(fields[4])
        check_code = fields[6]

        return InvoiceQR(
            kind_code=kind_code,
            invoice_code=invoice_code,
            invoice_number=invoice_number,
            amount=amount,
            amount_is_total=amount_is_total,
            date=parsed_date,
            check_code=check_code,
        )
    except Exception:  # noqa: BLE001 - 解析入口绝不能把异常抛给调用方
        return None


# ---------------------------------------------------------------------------
# 解码
# ---------------------------------------------------------------------------

_MAX_DECODE_SIDE = 4000  # 解码前长边上限，避免超大图耗尽内存
_SCALED_SIDE = 2000      # 第二轮回退的缩放长边
_DECODE_BUDGET_S = 1.5   # 单张图的总时间预算
_BINARIZE_THRESHOLD = 140
_ROTATIONS = (90, 180, 270)


def _candidate_images(gray: Image.Image) -> Iterator[Image.Image]:
    """按任务规定的顺序产出待解码图（灰度原图 → 2000px → 锐化 → 二值化 → 旋转）。"""
    yield gray

    scaled = gray.copy()
    scaled.thumbnail((_SCALED_SIDE, _SCALED_SIDE), Image.Resampling.LANCZOS)
    yield scaled

    yield gray.filter(ImageFilter.SHARPEN)

    yield gray.point(lambda value: 255 if value >= _BINARIZE_THRESHOLD else 0)

    for angle in _ROTATIONS:
        yield gray.rotate(angle, expand=True)


def _first_parsable_qr(image: Image.Image) -> InvoiceQR | None:
    results = zxingcpp.read_barcodes(
        np.asarray(image),
        formats=zxingcpp.BarcodeFormat.QRCode,
    )
    for result in results:
        text = getattr(result, "text", None)
        if not text:
            continue
        parsed = parse_invoice_qr(text)
        if parsed is not None:
            return parsed
    return None


def decode_invoice_qr(image: Image.Image) -> InvoiceQR | None:
    """从 PIL 图片中解码发票二维码；未找到或异常一律返回 None。"""
    try:
        if not isinstance(image, Image.Image) or image.width <= 0 or image.height <= 0:
            return None

        deadline = time.monotonic() + _DECODE_BUDGET_S

        work = image.copy()
        if max(work.size) > _MAX_DECODE_SIDE:
            work.thumbnail(
                (_MAX_DECODE_SIDE, _MAX_DECODE_SIDE),
                Image.Resampling.LANCZOS,
            )
        gray = work.convert("L")

        for candidate in _candidate_images(gray):
            if time.monotonic() > deadline:
                break
            try:
                parsed = _first_parsable_qr(candidate)
            except Exception:  # noqa: BLE001 - 单次尝试失败继续下一种预处理
                continue
            if parsed is not None:
                return parsed
        return None
    except Exception:  # noqa: BLE001 - 解码入口绝不能把异常抛给调用方
        return None


# ---------------------------------------------------------------------------
# 文件入口
# ---------------------------------------------------------------------------

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
_UNSUPPORTED_EXTS = {".ofd", ".xml"}
_SUPPORTED_IMAGE_FORMATS = {"JPEG", "MPO", "PNG", "WEBP"}


def _extension(filename: str) -> str:
    if not isinstance(filename, str):
        return ""
    dot = filename.rfind(".")
    return filename[dot:].lower() if dot >= 0 else ""


def _is_webp(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _file_kind(data: bytes, filename: str) -> str:
    ext = _extension(filename)
    if ext in _UNSUPPORTED_EXTS:
        # OFD 是 zip、XML 是文本，都不走图片/PDF 解码。
        return "other"
    if data.startswith(b"%PDF-"):
        return "pdf"
    if (
        data.startswith(b"\xff\xd8\xff")  # JPEG
        or data.startswith(b"\x89PNG\r\n\x1a\n")  # PNG
        or _is_webp(data)
    ):
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in _IMAGE_EXTS:
        return "image"
    return "other"


def _decode_image_bytes(data: bytes) -> InvoiceQR | None:
    with Image.open(io.BytesIO(data)) as image:
        if image.format not in _SUPPORTED_IMAGE_FORMATS:
            return None
        image.load()
        oriented = ImageOps.exif_transpose(image)
        return decode_invoice_qr(oriented)


def _decode_pdf_bytes(data: bytes) -> InvoiceQR | None:
    with pdfium.PdfDocument(data) as pdf:
        if len(pdf) < 1:
            return None
        page = pdf[0]
        try:
            # 先 2 倍渲染；没解出来再用 3 倍重试（只处理第一页）。
            for scale in (2, 3):
                bitmap = page.render(scale=scale)
                try:
                    result = decode_invoice_qr(bitmap.to_pil())
                finally:
                    bitmap.close()
                if result is not None:
                    return result
        finally:
            page.close()
    return None


def decode_invoice_qr_from_file(data: bytes, filename: str) -> InvoiceQR | None:
    """从上传文件字节中解码发票二维码；图片/PDF 以外返回 None，绝不抛异常。"""
    started = time.monotonic()
    result: InvoiceQR | None = None
    try:
        if isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
            kind = _file_kind(raw, filename)
            if kind == "image":
                result = _decode_image_bytes(raw)
            elif kind == "pdf":
                result = _decode_pdf_bytes(raw)
    except Exception:  # noqa: BLE001 - 文件入口绝不能把异常抛给调用方
        result = None
    finally:
        # 只记录是否找到与耗时，不记录二维码文本/号码/金额/校验码。
        logger.debug(
            "invoice QR file decode: qr=%s elapsed_ms=%.1f",
            "found" if result is not None else "none",
            (time.monotonic() - started) * 1000,
        )
    return result