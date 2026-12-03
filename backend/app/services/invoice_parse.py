"""发票文件解析与上传安全校验（D6-A）。

支持 JPG/PNG/WEBP、PDF、OFD、数电票 XML，统一输出：
- images：页面 JPEG（长边 ≤1600），供视觉模型识别；
- text_layer：PDF/OFD 文字层，仅用于精确核对（发票号码/税号/金额是否逐字出现）；
- coord_text：OFD 的带坐标文本（如 [x=20,y=35] 购买方名称：…），用于区分左右购买方/销售方；
- xml_bytes：数电票 XML 原始内容（识别层可直接解析字段，无需模型）；
- preview_jpeg：第一页 JPEG 预览（所有成功解析的格式都必须可用）。

上传安全（D6 §1）：
- 文件 ≤10MB，按 magic bytes 判断类型（不信任扩展名）；
- PDF ≤5 页，加密 PDF 拒绝；渲染前校验页面尺寸（>A2 或非正尺寸拒绝），
  且 PDF/OFD 位图长边始终 ≤ MAX_RENDER_SIDE=2400px（防超大页面位图耗尽内存 D6-fix1 FIX-1）；
- OFD 是 zip：条目 ≤500、解压总大小 ≤50MB、拒绝 .. 与绝对路径；
- 所有 XML 用 defusedxml 解析，阻断 XXE / 实体扩张；
- 图片像素上限 4000 万，解码失败返回友好中文错误。

OFD 渲染说明：D6 要求「优先 easyofd 渲染」，但 easyofd 的依赖包含 PyMuPDF（AGPL），
与 D6 §1「Do not use PyMuPDF (AGPL licence)」冲突，故不引入 easyofd，
统一走 OFD 文字 + 坐标回退路线（TextObject/Boundary + CustomTag 字段映射）并绘制预览图。

本模块不访问网络、不调用模型、不落盘，日志不记录发票内容（避免企业信息进日志）。
"""

from __future__ import annotations

import io
import logging
import math
import re
import shutil
import subprocess
import warnings
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from xml.etree.ElementTree import ParseError

import pypdfium2 as pdfium
from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pypdf import PdfReader

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 限制与常量（D6 §1 上传安全）
# ---------------------------------------------------------------------------

MAX_FILE_BYTES = 10 * 1024 * 1024  # 10MB
MAX_PDF_PAGES = 5
MAX_IMAGE_PIXELS = 40_000_000  # 4000 万像素
MAX_IMAGE_SIDE = 1600  # 长边上限（与 llm.image_part 一致）
JPEG_QUALITY = 85
PDF_RENDER_DPI = 200
MAX_OFD_ENTRIES = 500
MAX_OFD_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # 50MB
MAX_OFD_PAGES = 20
MAX_PREVIEW_LINES = 40
# 渲染/绘制位图的长边上限（D6-fix1 FIX-1）：即使页面尺寸异常大，位图长边也不超过 2400px
MAX_RENDER_SIDE = 2400
# 常规发票页面上限：A2（横竖不限）。超出视为异常文件，拒绝渲染，避免超大位图耗尽内存。
A2_PAGE_LIMIT_PT = (1191.0, 1684.0)
A2_PAGE_LIMIT_MM = (420.0, 594.0)
_PAGE_SIZE_ERROR_MESSAGE = "页面尺寸异常，不是常规发票"

# Pillow 的解压炸弹保护（模块级设置，全局生效）
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

_NEWLINE = chr(10)
_JPEG_MAGIC = bytes((0xFF, 0xD8, 0xFF))
_PNG_MAGIC = bytes((0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A))
_ZIP_MAGICS = (b"PK",)
_BOUNDARY_PATTERN = re.compile(r"[-+]?[0-9]+(?:[.][0-9]+)?")

_IMAGE_EXTS = {"jpeg": "jpg", "png": "png", "webp": "webp"}
_IMAGE_MIMES = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}

# CustomTag 标签名 → 中文发票字段名（ID → 字段名映射的来源）
_CUSTOM_TAG_LABELS = {
    "InvoiceNo": "发票号码",
    "IssueDate": "开票日期",
    "BuyerName": "购买方名称",
    "BuyerTaxID": "购买方纳税人识别号",
    "SellerName": "销售方名称",
    "SellerTaxID": "销售方纳税人识别号",
    "TaxExclusiveTotalAmount": "不含税金额合计",
    "TaxTotalAmount": "税额合计",
    "TaxInclusiveTotalAmount": "价税合计",
    "InvoiceClerk": "开票人",
    "Payee": "收款人",
    "Reviewer": "复核人",
    "Drawer": "开票人",
    "Item": "项目名称",
    "TaxScheme": "税率",
    "Amount": "金额",
    "TaxAmount": "税额",
    "SpecialTaxScheme": "特殊税率",
    "Quantity": "数量",
    "UnitPrice": "单价",
    "Unit": "单位",
    "Remark": "备注",
}

# 预览绘制用的中文字体候选：macOS 优先，其次 Linux 服务器 Noto CJK，最后 wqy。
# DejaVuSans 没有中文字形，只在完全找不到 CJK 字体时作为非中文兜底（并打 warning）。
_FONT_CANDIDATES = (
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    # Linux 服务器（阿里云 / Debian / Ubuntu）Noto CJK 常见安装路径
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    # 无中文字形，仅最后兜底（会打 warning）
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


class InvoiceParseError(Exception):
    """发票解析错误，message 为可直接展示给用户的中文提示。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass
class ParsedInvoice:
    """解析结果（D6-B 识别层按此集成）。"""

    kind: str  # image | pdf | ofd | xml
    images: list[bytes]  # 页面 JPEG（长边 ≤1600），供视觉模型识别
    text_layer: str | None  # PDF/OFD 文字层，用于精确核对
    coord_text: str | None  # OFD 带坐标文本（[x=20,y=35] 字段名：值）
    xml_bytes: bytes | None  # 数电票 XML 原始内容
    original_mime: str
    page_count: int
    preview_jpeg: bytes  # 第一页预览（成功解析时一定可用）
    original_ext: str


@dataclass
class _OfdText:
    """OFD 页面上的一个文本对象。"""

    x: float
    y: float
    width: float
    height: float
    text: str
    label: str | None = None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _local_name(tag: object) -> str:
    """取 XML 标签的本地名（去掉 {namespace} 前缀）。"""
    text = str(tag)
    return text.rsplit("}", 1)[-1]


def _attribute(element: object, name: str) -> str | None:
    """按本地名读取 XML 属性（忽略命名空间前缀）。"""
    attrib = getattr(element, "attrib", {})
    for key, value in attrib.items():
        if _local_name(key) == name:
            return value
    return None


def _format_coord(value: float) -> str:
    """坐标格式化：20.0 -> 20，10.30 -> 10.3。"""
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _to_jpeg(image: Image.Image) -> bytes:
    """统一转 RGB、长边 ≤1600、JPEG q85。"""
    try:
        if image.mode != "RGB":
            image = image.convert("RGB")
        if max(image.size) > MAX_IMAGE_SIDE:
            image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    except (OSError, ValueError) as exc:
        raise InvoiceParseError("图片处理失败，请确认文件完整后重试") from exc
    return buffer.getvalue()


def _normalize_image(image: Image.Image) -> bytes:
    """图片统一处理：EXIF 方向校正 → RGB → 长边 ≤1600 → JPEG q85。"""
    try:
        fixed = ImageOps.exif_transpose(image).convert("RGB")
    except (OSError, ValueError) as exc:
        raise InvoiceParseError("无法识别的图片，请上传 JPG/PNG/WEBP 格式的发票图片") from exc
    return _to_jpeg(fixed)


def _image_format(data: bytes) -> str | None:
    """按 magic bytes 判断图片格式：jpeg / png / webp。"""
    if data.startswith(_JPEG_MAGIC):
        return "jpeg"
    if data.startswith(_PNG_MAGIC):
        return "png"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def _parse_xml_bytes(data: bytes):
    """用 defusedxml 安全解析 XML（阻断 XXE / 实体扩张）。"""
    try:
        return DefusedET.fromstring(data)
    except DefusedXmlException as exc:
        raise InvoiceParseError("文件包含不安全的 XML 实体或 DTD，已拒绝解析") from exc
    except ParseError as exc:
        raise InvoiceParseError("XML 内容格式不正确，无法解析") from exc


def _parse_xml_entry(archive: zipfile.ZipFile, name: str):
    """读取并安全解析 zip 内的 XML 条目。"""
    try:
        data = archive.read(name)
    except KeyError as exc:
        raise InvoiceParseError("OFD 文件缺少必要内容，无法解析") from exc
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise InvoiceParseError("OFD 文件内容损坏，无法解析") from exc
    return _parse_xml_bytes(data)


# TTC 可能包含多个字面（Noto CJK 有 SC/TC/JP/KR 等），需要按字面名找简体中文，
# 不能假定 index 0 就是简体。最多扫描 32 个字面（Noto Sans CJK 的上限）。
_TTC_MAX_INDEX = 32
_NON_CJK_MARKERS = ("dejavu",)
_SC_FACE_PATTERN = re.compile(r"(^|[^a-z])sc([^a-z]|$)")
_GB_FACE_PATTERN = re.compile(r"(^|[^a-z])gb([^a-z]|$)")
_TTC_SC_INDEX_CACHE: dict[str, int] = {}
_FC_MATCH_CACHE: str | None = None
_FC_MATCH_CHECKED = False
_NO_CJK_FONT_WARNED = False


def _is_non_cjk_font_candidate(path: str) -> bool:
    """DejaVu 等无中文字形的字体不能当作中文字体加载成功。"""
    lowered = path.lower()
    return any(marker in lowered for marker in _NON_CJK_MARKERS)


def _font_face_is_simplified_chinese(name: str) -> bool:
    """判断字面名是否简体中文（SC / Simplified / 简体 / GB）。"""
    lowered = name.lower()
    return (
        bool(_SC_FACE_PATTERN.search(lowered))
        or bool(_GB_FACE_PATTERN.search(lowered))
        or "simplified" in lowered
        or "简体" in name
    )


def _choose_ttc_index(font_path: Path) -> tuple[int, str] | None:
    """在 TTC 内查找简体中文字面；没有 SC 字面时退回第一个可加载字面。"""
    first_available: tuple[int, str] | None = None
    for index in range(_TTC_MAX_INDEX):
        try:
            face = ImageFont.truetype(str(font_path), 12, index=index)
        except (OSError, ValueError):
            continue
        try:
            family, style = face.getname()
        except (OSError, ValueError):
            family, style = str(index), ""
        face_name = f"{family} {style}".strip()
        if first_available is None:
            first_available = (index, face_name)
        if _font_face_is_simplified_chinese(face_name):
            return index, face_name
    if first_available is not None:
        logger.warning(
            "字体 %s 未找到简体中文字面，使用第一个可用字面 %s（index=%s）",
            font_path,
            first_available[1],
            first_available[0],
        )
    return first_available


def _ttc_sc_index(font_path: Path) -> int | None:
    """TTC 简体字面索引（按路径缓存）。"""
    key = str(font_path)
    if key in _TTC_SC_INDEX_CACHE:
        return _TTC_SC_INDEX_CACHE[key]
    selected = _choose_ttc_index(font_path)
    if selected is None:
        return None
    _TTC_SC_INDEX_CACHE[key] = selected[0]
    return selected[0]


def _load_font_candidate(font_path: Path, size: int) -> ImageFont.FreeTypeFont | None:
    try:
        if font_path.suffix.lower() == ".ttc":
            index = _ttc_sc_index(font_path)
            if index is None:
                return None
            return ImageFont.truetype(str(font_path), size, index=index)
        return ImageFont.truetype(str(font_path), size)
    except (OSError, ValueError):
        logger.warning("字体加载失败：%s", font_path)
        return None


def _fc_match_font_path() -> str | None:
    """用 fc-match 查询系统中文字体；只调用一次并缓存结果。"""
    global _FC_MATCH_CACHE, _FC_MATCH_CHECKED
    if _FC_MATCH_CHECKED:
        return _FC_MATCH_CACHE
    _FC_MATCH_CHECKED = True
    executable = shutil.which("fc-match")
    if not executable:
        return None
    try:
        completed = subprocess.run(
            [executable, "-f", "%{file}", ":lang=zh-cn"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = (completed.stdout or "").strip().splitlines()
    if not output:
        return None
    candidate = output[0].strip()
    if candidate and Path(candidate).is_file():
        _FC_MATCH_CACHE = candidate
        return candidate
    return None


def _warn_no_cjk_font_once() -> None:
    """没有中文字体时只记录一条 warning，避免静默画方框。"""
    global _NO_CJK_FONT_WARNED
    if _NO_CJK_FONT_WARNED:
        return
    _NO_CJK_FONT_WARNED = True
    logger.warning("未找到中文字体，OFD/XML 预览将无法显示中文")


def _startup_font_check() -> None:
    """启动时检查是否存在中文字体；没有则记录一条 warning。"""
    has_candidate = any(
        Path(candidate).is_file() and not _is_non_cjk_font_candidate(candidate)
        for candidate in _FONT_CANDIDATES
    )
    if has_candidate or _fc_match_font_path() is not None:
        return
    _warn_no_cjk_font_once()


@lru_cache(maxsize=16)
def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """加载中文字体；找不到 CJK 时 warning 后使用非中文兜底。"""
    for candidate in _FONT_CANDIDATES:
        path = Path(candidate)
        if not path.is_file() or _is_non_cjk_font_candidate(candidate):
            continue
        font = _load_font_candidate(path, size)
        if font is not None:
            return font

    matched = _fc_match_font_path()
    if matched:
        font = _load_font_candidate(Path(matched), size)
        if font is not None:
            return font

    _warn_no_cjk_font_once()
    for candidate in _FONT_CANDIDATES:
        path = Path(candidate)
        if not path.is_file() or not _is_non_cjk_font_candidate(candidate):
            continue
        font = _load_font_candidate(path, size)
        if font is not None:
            return font
    return ImageFont.load_default()


_startup_font_check()


def _draw_text_lines(lines: list[str]) -> bytes:
    """把文本行画成一张白底 JPEG（用于 XML / OFD 无法直接渲染时的预览）。"""
    width = 1000
    margin = 24
    line_height = 28
    visible = lines[:MAX_PREVIEW_LINES] or ["电子发票"]
    height = min(MAX_IMAGE_SIDE, margin * 2 + line_height * len(visible))
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    font = _load_font(18)
    y = margin
    for line in visible:
        draw.text((margin, y), line[:80], fill=(25, 25, 25), font=font)
        y += line_height
    return _to_jpeg(image)


# ---------------------------------------------------------------------------
# 各格式解析
# ---------------------------------------------------------------------------


def _parse_image(data: bytes, image_format: str) -> ParsedInvoice:
    try:
        with warnings.catch_warnings():
            # 像素上限由下方手动检查，避免 Pillow 的 DecompressionBombWarning 出现在日志/测试告警里
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError as exc:
        raise InvoiceParseError("图片像素过大（超过 4000 万像素），请压缩后重试") from exc
    except (Image.UnidentifiedImageError, OSError, ValueError) as exc:
        raise InvoiceParseError("无法识别的图片，请上传 JPG/PNG/WEBP 格式的发票图片") from exc

    with image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise InvoiceParseError("图片像素过大（超过 4000 万像素），请压缩后重试")
        jpeg = _normalize_image(image)

    return ParsedInvoice(
        kind="image",
        images=[jpeg],
        text_layer=None,
        coord_text=None,
        xml_bytes=None,
        original_mime=_IMAGE_MIMES[image_format],
        page_count=1,
        preview_jpeg=jpeg,
        original_ext=_IMAGE_EXTS[image_format],
    )


def _pdf_text_layer(reader: PdfReader) -> str | None:
    parts: list[str] = []
    for page in reader.pages:
        try:
            text = (page.extract_text() or "").strip()
        except Exception:  # noqa: BLE001 - 单页提取失败不影响整份文件
            text = ""
        if text:
            parts.append(text)
    return _NEWLINE.join(parts) if parts else None


def _render_pdf_pages(data: bytes, page_count: int) -> list[bytes]:
    """渲染 PDF 页面为 JPEG。

    安全策略（D6-fix1 FIX-1）：渲染前先用 page.get_size() 读取点尺寸并校验，
    拒绝非正/超过 A2 的异常页面；渲染 scale 同时受 200DPI 与 MAX_RENDER_SIDE(2400px)
    长边约束，保证任何页面都不会生成超大位图（修复前 5000×5000pt 页面会渲染成 193MP）。
    """
    try:
        document = pdfium.PdfDocument(data)
    except Exception as exc:  # noqa: BLE001 - pypdfium2 的异常类型较多
        raise InvoiceParseError("PDF 页面渲染失败，请确认文件完整") from exc
    images: list[bytes] = []
    try:
        page_indexes = range(min(len(document), page_count))
        pages = []
        scales: list[float] = []
        # 第一轮：只读取并校验尺寸，任何异常页面在渲染前就拒绝（零位图内存）
        for index in page_indexes:
            try:
                page = document[index]
                width_pt, height_pt = page.get_size()
            except InvoiceParseError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise InvoiceParseError("PDF 页面渲染失败，请确认文件完整") from exc
            scales.append(_pdf_render_scale(width_pt, height_pt))
            pages.append(page)
        # 第二轮：按封顶后的 scale 渲染，位图长边 ≤ MAX_RENDER_SIDE
        for page, scale in zip(pages, scales):
            try:
                bitmap = page.render(scale=scale)
                image = bitmap.to_pil()
            except Exception as exc:  # noqa: BLE001
                raise InvoiceParseError("PDF 页面渲染失败，请确认文件完整") from exc
            images.append(_to_jpeg(image))
    finally:
        try:
            document.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响已渲染结果
            pass
    if not images:
        raise InvoiceParseError("PDF 页面渲染失败，请确认文件完整")
    return images


def _parse_pdf(data: bytes) -> ParsedInvoice:
    try:
        reader = PdfReader(io.BytesIO(data))
        encrypted = reader.is_encrypted
    except Exception as exc:  # noqa: BLE001
        raise InvoiceParseError("PDF 文件损坏，无法读取") from exc
    if encrypted:
        raise InvoiceParseError("该 PDF 已加密，无法解析，请上传未加密的发票文件")
    try:
        page_count = len(reader.pages)
    except Exception as exc:  # noqa: BLE001
        raise InvoiceParseError("PDF 文件损坏，无法读取") from exc
    if page_count < 1:
        raise InvoiceParseError("PDF 中没有可用的页面")
    if page_count > MAX_PDF_PAGES:
        raise InvoiceParseError(f"PDF 最多支持 {MAX_PDF_PAGES} 页，请上传页数更少的发票文件")

    text_layer = _pdf_text_layer(reader)
    images = _render_pdf_pages(data, page_count)
    return ParsedInvoice(
        kind="pdf",
        images=images,
        text_layer=text_layer,
        coord_text=None,
        xml_bytes=None,
        original_mime="application/pdf",
        page_count=page_count,
        preview_jpeg=images[0],
        original_ext="pdf",
    )


# ---------------------------------------------------------------------------
# OFD（zip）解析：文字 + 坐标回退路线
# ---------------------------------------------------------------------------


def _read_zip_entries(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    return archive.infolist()


def _validate_ofd_entries(infos: list[zipfile.ZipInfo]) -> None:
    """OFD zip 安全检查：条目数、解压总大小、非法路径。"""
    if len(infos) > MAX_OFD_ENTRIES:
        raise InvoiceParseError(f"OFD 文件包含超过 {MAX_OFD_ENTRIES} 个条目，已拒绝解析")
    total_size = 0
    for info in infos:
        name = info.filename.replace(chr(92), "/")
        parts = name.split("/")
        if name.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", name):
            raise InvoiceParseError("OFD 文件包含非法路径，已拒绝解析")
        total_size += info.file_size
        if total_size > MAX_OFD_UNCOMPRESSED_BYTES:
            raise InvoiceParseError("OFD 解压后体积超过 50MB 限制，已拒绝解析")


def _zip_has_entry(data: bytes, entry: str) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return entry in archive.namelist()
    except zipfile.BadZipFile as exc:
        raise InvoiceParseError("压缩文件损坏，无法解析") from exc


def _numbers(text: str | None) -> list[float]:
    if not text:
        return []
    try:
        return [float(value) for value in _BOUNDARY_PATTERN.findall(text)]
    except ValueError:
        return []


def _parse_boundary(value: str | None) -> tuple[float, float, float, float] | None:
    numbers = _numbers(value)
    if len(numbers) < 4:
        return None
    return (numbers[0], numbers[1], numbers[2], numbers[3])


def _validate_page_size(width: float, height: float, short_limit: float, long_limit: float) -> None:
    """校验页面尺寸：必须为正的有限数，且横竖任一方向都不超过给定上限（A2）。

    上限按「短边 ≤ short_limit 且 长边 ≤ long_limit」判断，因此横竖方向都适用。
    异常时统一抛中文 InvoiceParseError("页面尺寸异常，不是常规发票")。
    """
    try:
        width_value = float(width)
        height_value = float(height)
    except (TypeError, ValueError) as exc:
        raise InvoiceParseError(_PAGE_SIZE_ERROR_MESSAGE) from exc
    if not (math.isfinite(width_value) and math.isfinite(height_value)):
        raise InvoiceParseError(_PAGE_SIZE_ERROR_MESSAGE)
    if width_value <= 0 or height_value <= 0:
        raise InvoiceParseError(_PAGE_SIZE_ERROR_MESSAGE)
    short_side, long_side = sorted((width_value, height_value))
    if short_side > short_limit or long_side > long_limit:
        raise InvoiceParseError(_PAGE_SIZE_ERROR_MESSAGE)


def _validate_render_size_pt(width_pt: float, height_pt: float) -> None:
    """PDF 页面尺寸校验（单位 pt，A2 = 1191 × 1684 pt，横竖不限）。"""
    _validate_page_size(width_pt, height_pt, A2_PAGE_LIMIT_PT[0], A2_PAGE_LIMIT_PT[1])


def _validate_render_size_mm(width_mm: float, height_mm: float) -> None:
    """OFD 页面尺寸校验（单位 mm，A2 约 420 × 594 mm，横竖不限）。"""
    _validate_page_size(width_mm, height_mm, A2_PAGE_LIMIT_MM[0], A2_PAGE_LIMIT_MM[1])


def _pdf_render_scale(width_pt: float, height_pt: float) -> float:
    """PDF 渲染缩放：先校验尺寸，再同时受 200DPI 与 MAX_RENDER_SIDE 长边约束。"""
    _validate_render_size_pt(width_pt, height_pt)
    longest = max(float(width_pt), float(height_pt))
    return min(PDF_RENDER_DPI / 72, MAX_RENDER_SIDE / longest)


def _ofd_render_scale(width_mm: float, height_mm: float) -> float:
    """OFD 绘制缩放：先校验尺寸，再受 MAX_RENDER_SIDE 长边约束（另保留 10x 上限）。"""
    _validate_render_size_mm(width_mm, height_mm)
    longest = max(float(width_mm), float(height_mm))
    return min(MAX_RENDER_SIDE / longest, 10.0)


def _page_size_mm(page_root) -> tuple[float, float] | None:
    """从 Page/Area/PhysicalBox 读取原始页面尺寸（毫米）。

    返回 None 表示文件中没有可解析的 PhysicalBox（调用方安全回退到 A4）；
    有 PhysicalBox 但数值异常时返回原始值，由调用方的尺寸校验拒绝。
    """
    for element in page_root.iter():
        if _local_name(element.tag) != "PhysicalBox":
            continue
        numbers = _numbers(element.text)
        if len(numbers) >= 4:
            return (numbers[2], numbers[3])
        return None
    return None


def _extract_text_objects(root, labels: dict[str, str]) -> list[_OfdText]:
    """提取 Content.xml 中所有 TextObject 的文本与坐标。"""
    objects: list[_OfdText] = []
    for element in root.iter():
        if _local_name(element.tag) != "TextObject":
            continue
        pieces = [
            code.text or ""
            for code in element.iter()
            if _local_name(code.tag) == "TextCode"
        ]
        text = "".join(pieces).strip()
        if not text:
            continue
        boundary = _parse_boundary(_attribute(element, "Boundary"))
        if boundary is None:
            continue
        element_id = _attribute(element, "ID") or ""
        objects.append(
            _OfdText(
                x=boundary[0],
                y=boundary[1],
                width=boundary[2],
                height=boundary[3],
                text=text,
                label=labels.get(element_id),
            )
        )
    return objects


def _walk_custom_tags(element, stack: list[str], labels: dict[str, str]) -> None:
    """把 CustomTag.xml 中的 ObjectRef(ID) 映射到中文发票字段名。"""
    name = _local_name(element.tag)
    if name in ("ObjectRef", "ObjectRefs"):
        target = (element.text or "").strip()
        if not target:
            return
        for parent in reversed(stack):
            if parent in _CUSTOM_TAG_LABELS:
                labels[target] = _CUSTOM_TAG_LABELS[parent]
                break
        return
    for child in element:
        _walk_custom_tags(child, stack + [name], labels)


def _read_custom_tag_labels(archive: zipfile.ZipFile, names: list[str], doc_roots: list[str]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for doc_root in doc_roots:
        prefix = doc_root + "/Tags/"
        candidates = [name for name in names if name.startswith(prefix) and name.endswith("CustomTag.xml")]
        for candidate in candidates:
            root = _parse_xml_entry(archive, candidate)
            _walk_custom_tags(root, [], labels)
    return labels


def _natural_key(name: str) -> list[object]:
    return [int(part) if part.isdigit() else part for part in re.split("([0-9]+)", name)]


def _join_doc_path(doc_root: str, base_loc: str) -> str:
    location = base_loc.replace(chr(92), "/").lstrip("/")
    if location.startswith(doc_root + "/"):
        return location
    return doc_root + "/" + location


def _normalize_doc_root(value: str) -> str:
    """兼容 DocRoot 写 "Doc_0" 或 "Doc_0/Document.xml" 两种形式。"""
    location = value.strip().replace(chr(92), "/").strip("/")
    if location.endswith("Document.xml"):
        location = location[: -len("Document.xml")].rstrip("/")
    return location or "Doc_0"


def _ofd_page_contents(archive: zipfile.ZipFile, names: list[str], doc_root: str) -> list[tuple[str, dict[str, str]]]:
    """返回页面内容路径列表及模板 ID→路径映射（来自 Document.xml，缺失时按目录结构回退）。"""
    page_locs: list[str] = []
    template_locs: dict[str, str] = {}
    document_path = doc_root + "/Document.xml"
    if document_path in names:
        document = _parse_xml_entry(archive, document_path)
        for element in document.iter():
            tag = _local_name(element.tag)
            base_loc = _attribute(element, "BaseLoc")
            if not base_loc:
                continue
            if tag == "Page":
                page_locs.append(base_loc)
            elif tag == "TemplatePage":
                template_locs[_attribute(element, "ID") or ""] = base_loc
    if not page_locs:
        pattern = re.compile("^" + re.escape(doc_root) + "/Pages/[^/]+/Content[.]xml$")
        page_locs = [name[len(doc_root) + 1 :] for name in names if pattern.match(name)]
        page_locs.sort(key=_natural_key)
    return [(loc, template_locs) for loc in page_locs]


def _ofd_page_objects(
    archive: zipfile.ZipFile,
    names: list[str],
    doc_root: str,
    page_loc: str,
    template_locs: dict[str, str],
    labels: dict[str, str],
) -> tuple[list[_OfdText], tuple[float, float]] | None:
    content_path = _join_doc_path(doc_root, page_loc)
    if content_path not in names:
        return None
    page_root = _parse_xml_entry(archive, content_path)
    raw_size = _page_size_mm(page_root)
    page_size = raw_size if raw_size is not None else (210.0, 297.0)  # 无 PhysicalBox 时安全回退 A4
    _validate_render_size_mm(page_size[0], page_size[1])
    page_objects = _extract_text_objects(page_root, labels)

    # 解析页面引用的模板层（模板承载发票固定版式文字，页面层承载填入值）
    template_paths: list[str] = []
    for element in page_root.iter():
        if _local_name(element.tag) != "Template":
            continue
        template_id = _attribute(element, "TemplateID") or _attribute(element, "ID") or ""
        base_loc = _attribute(element, "BaseLoc")
        if base_loc:
            template_paths.append(_join_doc_path(doc_root, base_loc))
        elif template_id and template_id in template_locs:
            template_paths.append(_join_doc_path(doc_root, template_locs[template_id]))
    if not template_paths and len(template_locs) == 1:
        template_paths.append(_join_doc_path(doc_root, next(iter(template_locs.values()))))

    template_objects: list[_OfdText] = []
    for template_path in template_paths:
        if template_path not in names:
            continue
        template_objects.extend(_extract_text_objects(_parse_xml_entry(archive, template_path), labels))

    all_objects = template_objects + page_objects
    if not all_objects:
        return None
    return (all_objects, page_size)


def _draw_ofd_page(objects: list[_OfdText], page_size: tuple[float, float]) -> bytes:
    """把带坐标的文本按页面比例画成预览图（无水印、白底）。

    D6-fix1 FIX-1：中间画布长边同样受 MAX_RENDER_SIDE(2400px) 限制，
    绘制后再由 _to_jpeg 压到长边 ≤1600，避免异常 OFD 页面尺寸造成大画布内存峰值。
    """
    width_mm, height_mm = page_size
    scale = _ofd_render_scale(width_mm, height_mm)
    canvas_width = max(64, int(round(width_mm * scale)))
    canvas_height = max(64, int(round(height_mm * scale)))
    image = Image.new("RGB", (canvas_width, canvas_height), "white")
    draw = ImageDraw.Draw(image)
    ordered = sorted(objects, key=lambda item: (round(item.y, 2), round(item.x, 2)))
    for item in ordered:
        size_px = int(round(item.height * scale * 0.8)) or 12
        font = _load_font(max(9, min(30, size_px)))
        position = (int(round(item.x * scale)), int(round(item.y * scale)))
        try:
            draw.text(position, item.text, fill=(25, 25, 25), font=font)
        except (OSError, ValueError, UnicodeError):
            continue
    return _to_jpeg(image)


def _parse_ofd(data: bytes) -> ParsedInvoice:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise InvoiceParseError("OFD 文件损坏，无法解析") from exc

    with archive:
        infos = _read_zip_entries(archive)
        _validate_ofd_entries(infos)
        names = [info.filename for info in infos]
        if "OFD.xml" not in names:
            raise InvoiceParseError("不是有效的 OFD 文件（缺少 OFD.xml）")

        ofd_root = _parse_xml_entry(archive, "OFD.xml")
        doc_roots: list[str] = []
        for element in ofd_root.iter():
            if _local_name(element.tag) != "DocRoot":
                continue
            normalized = _normalize_doc_root((element.text or "").strip())
            if normalized and normalized not in doc_roots:
                doc_roots.append(normalized)
        if not doc_roots:
            doc_roots = ["Doc_0"]
        labels = _read_custom_tag_labels(archive, names, doc_roots)

        pages: list[tuple[list[_OfdText], tuple[float, float]]] = []
        for doc_root in doc_roots:
            for page_loc, template_locs in _ofd_page_contents(archive, names, doc_root):
                page = _ofd_page_objects(archive, names, doc_root, page_loc, template_locs, labels)
                if page is not None:
                    pages.append(page)
                if len(pages) >= MAX_OFD_PAGES:
                    break
        if not pages:
            raise InvoiceParseError("未能从 OFD 中提取到发票文本内容，请上传清晰的 OFD 发票")

        previews: list[bytes] = []
        text_lines: list[str] = []
        coord_lines: list[str] = []
        for page_index, (objects, page_size) in enumerate(pages, 1):
            previews.append(_draw_ofd_page(objects, page_size))
            coord_lines.append(f"[第 {page_index} 页]")
            for item in sorted(objects, key=lambda value: (round(value.y, 2), round(value.x, 2))):
                prefix = f"[x={_format_coord(item.x)},y={_format_coord(item.y)}]"
                if item.label:
                    coord_lines.append(f"{prefix} {item.label}：{item.text}")
                    text_lines.append(f"{item.label}：{item.text}")
                else:
                    coord_lines.append(f"{prefix} {item.text}")
                    text_lines.append(item.text)

    text_layer = _NEWLINE.join(text_lines).strip() or None
    coord_text = _NEWLINE.join(coord_lines).strip() or None
    # easyofd 因依赖 AGPL 的 PyMuPDF 未采用：OFD 统一走「文字 + 坐标」回退路线，
    # images 为空（由识别层使用 coord_text 判断左右购买方/销售方），preview_jpeg 仍始终可用。
    return ParsedInvoice(
        kind="ofd",
        images=[],
        text_layer=text_layer,
        coord_text=coord_text,
        xml_bytes=None,
        original_mime="application/ofd",
        page_count=len(pages),
        preview_jpeg=previews[0],
        original_ext="ofd",
    )


# ---------------------------------------------------------------------------
# 数电票 XML
# ---------------------------------------------------------------------------


def _parse_xml_invoice(data: bytes) -> ParsedInvoice:
    root = _parse_xml_bytes(data)
    name = _local_name(root.tag)
    normalized = name.lower()
    invoice_markers = ("invoice", "fapiao", "einvoice")
    if not any(marker in normalized for marker in invoice_markers) and normalized not in {"kp", "fp"} and "发票" not in name:
        raise InvoiceParseError("XML 文件不是可识别的发票文件")

    lines: list[str] = []
    for element in root.iter():
        text = (element.text or "").strip()
        if not text:
            continue
        lines.append(f"{_local_name(element.tag)}：{text}")
        if len(lines) >= MAX_PREVIEW_LINES:
            break
    if not lines:
        lines = ["电子发票 XML"]

    return ParsedInvoice(
        kind="xml",
        images=[],
        text_layer=None,
        coord_text=None,
        xml_bytes=data,
        original_mime="application/xml",
        page_count=1,
        preview_jpeg=_draw_text_lines(lines),
        original_ext="xml",
    )


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def detect_kind(data: bytes) -> str:
    """按 magic bytes 判断文件类型：image / pdf / ofd / xml。"""
    if not isinstance(data, (bytes, bytearray)):
        raise InvoiceParseError("文件读取失败，请重新上传")
    raw = bytes(data)
    if not raw:
        raise InvoiceParseError("文件内容为空，请重新上传")
    if len(raw) > MAX_FILE_BYTES:
        raise InvoiceParseError("文件超过 10MB 限制，请压缩后重试")

    if raw.startswith(b"%PDF-"):
        return "pdf"
    if _image_format(raw) is not None:
        return "image"
    if raw.startswith(b"PK"):
        if _zip_has_entry(raw, "OFD.xml"):
            return "ofd"
        raise InvoiceParseError("不是有效的 OFD 文件（缺少 OFD.xml）")

    stripped = raw
    if stripped.startswith(bytes((0xEF, 0xBB, 0xBF))):
        stripped = stripped[3:]
    stripped = stripped.lstrip()
    if stripped.startswith(b"<?xml") or stripped.startswith(b"<"):
        return "xml"

    raise InvoiceParseError("不支持的文件格式，仅支持 JPG/PNG/WEBP/PDF/OFD/XML 格式的发票文件")


def parse_invoice_file(data: bytes, *, filename: str = "") -> ParsedInvoice:
    """解析发票文件（JPG/PNG/WEBP/PDF/OFD/XML），任何安全问题抛 InvoiceParseError。

    filename 仅保留在签名中供调用方对齐，不参与类型判断（扩展名不可信）。
    """
    if not isinstance(data, (bytes, bytearray)):
        raise InvoiceParseError("文件读取失败，请重新上传")
    raw = bytes(data)
    if not raw:
        raise InvoiceParseError("文件内容为空，请重新上传")
    if len(raw) > MAX_FILE_BYTES:
        raise InvoiceParseError("文件超过 10MB 限制，请压缩后重试")

    kind = detect_kind(raw)
    if kind == "image":
        image_format = _image_format(raw) or "jpeg"
        parsed = _parse_image(raw, image_format)
    elif kind == "pdf":
        parsed = _parse_pdf(raw)
    elif kind == "ofd":
        parsed = _parse_ofd(raw)
    else:
        parsed = _parse_xml_invoice(raw)

    logger.info(
        "发票文件解析完成 kind=%s size=%d pages=%d has_text=%s",
        parsed.kind,
        len(raw),
        parsed.page_count,
        parsed.text_layer is not None or parsed.xml_bytes is not None,
    )
    return parsed
