"""发票解析与上传安全测试（D6-A §5）。

全部使用合成样本（Pillow / reportlab / 手写 zip），不包含任何真实发票或企业信息；
真实样本仅在文件存在时做结构性断言（kind/页数/preview），不打印、不断言其内容。
"""

from __future__ import annotations

import io
import logging
import struct
import zipfile
import zlib
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib import pdfencrypt
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.services import invoice_parse
from app.services.invoice_parse import (
    MAX_FILE_BYTES,
    MAX_RENDER_SIDE,
    InvoiceParseError,
    _ofd_render_scale,
    _pdf_render_scale,
    _validate_render_size_pt,
    detect_kind,
    parse_invoice_file,
)

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "scripts" / "samples"
NEWLINE = chr(10)
JPEG_MAGIC = bytes((0xFF, 0xD8, 0xFF))
OFD_NS = 'xmlns:ofd="http://www.ofdspec.org/2016"'

_REAL_PDFS = sorted(SAMPLES_DIR.glob("*.pdf"))
_REAL_OFDS = sorted(SAMPLES_DIR.glob("*.ofd"))


# ---------------------------------------------------------------------------
# 合成样本构造
# ---------------------------------------------------------------------------


def image_bytes(fmt: str, size=(320, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (30, 120, 200)).save(buffer, format=fmt)
    return buffer.getvalue()


def jpeg_bytes(size=(320, 200)) -> bytes:
    return image_bytes("JPEG", size)


def png_bytes(size=(320, 200)) -> bytes:
    return image_bytes("PNG", size)


def webp_bytes(size=(320, 200)) -> bytes:
    return image_bytes("WEBP", size)


def assert_jpeg(data: bytes, max_side: int = 1600) -> None:
    assert data.startswith(JPEG_MAGIC), "preview 必须是 JPEG"
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert image.mode == "RGB"
        assert max(image.size) <= max_side


def pdf_bytes(page_count: int = 1, encrypted: bool = False, page_size=A4) -> bytes:
    buffer = io.BytesIO()
    encrypt = None
    if encrypted:
        encrypt = pdfencrypt.StandardEncryption("user-pass", "owner-pass", canPrint=0)
    document = canvas.Canvas(buffer, pagesize=page_size, encrypt=encrypt)
    for index in range(page_count):
        document.drawString(72, 720, "Synthetic invoice page " + str(index + 1))
        document.drawString(72, 700, "Invoice No 00000000000000000000")
        document.showPage()
    document.save()
    return buffer.getvalue()


def fake_png_with_pixels(width: int, height: int) -> bytes:
    """用 1x1 PNG 改写 IHDR，制造超大像素图片头（不实际解码大图）。"""
    buffer = io.BytesIO()
    Image.new("RGB", (1, 1), (1, 2, 3)).save(buffer, format="PNG")
    data = bytearray(buffer.getvalue())
    ihdr = data.index(b"IHDR") + 4
    data[ihdr : ihdr + 8] = struct.pack(">II", width, height)
    crc = zlib.crc32(bytes(data[ihdr - 4 : ihdr + 13])) & 0xFFFFFFFF
    data[ihdr + 13 : ihdr + 17] = struct.pack(">I", crc)
    return bytes(data)


def _text_object(object_id: str, x: float, y: float, text: str, height: float = 5.0) -> str:
    return (
        f'<ofd:TextObject ID="{object_id}" Boundary="{x} {y} 80 {height}">'
        f"<ofd:TextCode>{text}</ofd:TextCode></ofd:TextObject>"
    )


def _content_xml(text_objects: str, page_size=(210, 140)) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page {OFD_NS}>
  <ofd:Area><ofd:PhysicalBox>0 0 {page_size[0]} {page_size[1]}</ofd:PhysicalBox></ofd:Area>
  <ofd:Template TemplateID="1"/>
  <ofd:Content><ofd:Layer>{text_objects}</ofd:Layer></ofd:Content>
</ofd:Page>"""


OFD_CUSTOM_TAG_XML = """<?xml version="1.0" encoding="UTF-8"?>
<root>
  <InvoiceNo><ObjectRef>100</ObjectRef></InvoiceNo>
  <Buyer><BuyerName><ObjectRef>101</ObjectRef></BuyerName></Buyer>
  <TaxInclusiveTotalAmount><ObjectRef>102</ObjectRef></TaxInclusiveTotalAmount>
</root>"""


def ofd_bytes(
    custom_tag_xml=None,
    page_xml: str | None = None,
    extra_entries=None,
    page_size=(210, 140),
) -> bytes:
    page_objects = "".join(
        [
            _text_object("100", 20, 30, "00000000000000000000"),
            _text_object("101", 20, 40, "Test Buyer Co"),
            _text_object("102", 150, 60, "100.00"),
        ]
    )
    template_objects = _text_object("200", 20, 20, "Invoice No:")
    document = f"""<?xml version="1.0" encoding="UTF-8"?>
<ofd:Document {OFD_NS}>
  <ofd:Pages><ofd:Page ID="1" BaseLoc="Pages/Page_0/Content.xml"/></ofd:Pages>
  <ofd:TemplatePage ID="1" BaseLoc="Tpls/Tpl_0/Content.xml"/>
</ofd:Document>"""
    ofd = f"""<?xml version="1.0" encoding="UTF-8"?>
<ofd:OFD {OFD_NS} DocType="OFD" Version="1.0">
  <ofd:DocBody><ofd:DocRoot>Doc_0</ofd:DocRoot></ofd:DocBody>
</ofd:OFD>"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("OFD.xml", ofd)
        archive.writestr("Doc_0/Document.xml", document)
        archive.writestr(
            "Doc_0/Pages/Page_0/Content.xml",
            page_xml or _content_xml(page_objects, page_size=page_size),
        )
        archive.writestr("Doc_0/Tpls/Tpl_0/Content.xml", _content_xml(template_objects))
        archive.writestr("Doc_0/Tags/CustomTag.xml", custom_tag_xml or OFD_CUSTOM_TAG_XML)
        for name, payload in extra_entries or []:
            archive.writestr(name, payload)
    return buffer.getvalue()


INVOICE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<Invoice>
  <Header><InvoiceNo>00000000000000000000</InvoiceNo></Header>
  <BuyerName>Test Buyer Co</BuyerName>
  <TaxInclusiveTotalAmount>100.00</TaxInclusiveTotalAmount>
</Invoice>"""

XXE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE Invoice [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<Invoice><InvoiceNo>&xxe;</InvoiceNo></Invoice>"""


def zip_with_entries(entries) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# magic bytes 检测
# ---------------------------------------------------------------------------


def test_detect_kind_by_magic_bytes():
    assert detect_kind(jpeg_bytes()) == "image"
    assert detect_kind(png_bytes()) == "image"
    assert detect_kind(webp_bytes()) == "image"
    assert detect_kind(pdf_bytes()) == "pdf"
    assert detect_kind(ofd_bytes()) == "ofd"
    assert detect_kind(INVOICE_XML) == "xml"


def test_detect_kind_tolerates_xml_bom_and_whitespace():
    data = bytes((0xEF, 0xBB, 0xBF)) + INVOICE_XML
    assert detect_kind(data) == "xml"


def test_detect_kind_rejects_empty_and_unknown():
    with pytest.raises(InvoiceParseError, match="为空"):
        detect_kind(b"")
    with pytest.raises(InvoiceParseError, match="不支持"):
        detect_kind(b"MZ" + bytes(64))


def test_detect_zip_without_ofd_xml_rejected():
    data = zip_with_entries([("hello.txt", b"hi")])
    with pytest.raises(InvoiceParseError, match="OFD"):
        detect_kind(data)


# ---------------------------------------------------------------------------
# 图片
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("factory", "expected_ext", "expected_mime"),
    [
        (jpeg_bytes, "jpg", "image/jpeg"),
        (png_bytes, "png", "image/png"),
        (webp_bytes, "webp", "image/webp"),
    ],
)
def test_parse_image_formats(factory, expected_ext, expected_mime):
    parsed = parse_invoice_file(factory(), filename="invoice.bin")
    assert parsed.kind == "image"
    assert parsed.page_count == 1
    assert len(parsed.images) == 1
    assert parsed.preview_jpeg == parsed.images[0]
    assert parsed.original_ext == expected_ext
    assert parsed.original_mime == expected_mime
    assert parsed.text_layer is None
    assert parsed.coord_text is None
    assert parsed.xml_bytes is None
    assert_jpeg(parsed.preview_jpeg)


def test_image_compressed_to_long_side_1600():
    parsed = parse_invoice_file(png_bytes((2400, 1200)))
    with Image.open(io.BytesIO(parsed.preview_jpeg)) as image:
        assert image.size == (1600, 800)


def test_filename_is_not_trusted_for_type():
    parsed = parse_invoice_file(png_bytes(), filename="invoice.pdf.exe")
    assert parsed.kind == "image"
    assert parsed.original_ext == "png"


def test_pixel_bomb_image_rejected():
    data = fake_png_with_pixels(7000, 7000)  # 4900 万像素 > 4000 万上限
    assert detect_kind(data) == "image"
    with pytest.raises(InvoiceParseError, match="像素"):
        parse_invoice_file(data)


def test_corrupt_image_rejected():
    with pytest.raises(InvoiceParseError, match="无法识别的图片"):
        parse_invoice_file(JPEG_MAGIC + b"not-a-real-jpeg")


# ---------------------------------------------------------------------------
# 通用大小限制
# ---------------------------------------------------------------------------


def test_file_over_10mb_rejected():
    data = b"0" * (MAX_FILE_BYTES + 1)
    with pytest.raises(InvoiceParseError, match="10MB"):
        detect_kind(data)
    with pytest.raises(InvoiceParseError, match="10MB"):
        parse_invoice_file(data)


def test_empty_file_rejected():
    with pytest.raises(InvoiceParseError, match="为空"):
        parse_invoice_file(b"")


def test_renamed_executable_rejected():
    with pytest.raises(InvoiceParseError, match="不支持"):
        parse_invoice_file(b"MZ" + bytes(64), filename="invoice.pdf")


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


def test_pdf_parse_ok():
    parsed = parse_invoice_file(pdf_bytes(1))
    assert parsed.kind == "pdf"
    assert parsed.page_count == 1
    assert len(parsed.images) == 1
    assert parsed.text_layer is not None  # 合成 PDF 含文字层
    assert parsed.original_ext == "pdf"
    assert parsed.original_mime == "application/pdf"
    assert_jpeg(parsed.preview_jpeg)


def test_pdf_five_pages_allowed():
    parsed = parse_invoice_file(pdf_bytes(5))
    assert parsed.page_count == 5
    assert len(parsed.images) == 5
    assert_jpeg(parsed.preview_jpeg)


def test_pdf_six_pages_rejected():
    with pytest.raises(InvoiceParseError, match="5 页"):
        parse_invoice_file(pdf_bytes(6))


def test_encrypted_pdf_rejected():
    with pytest.raises(InvoiceParseError, match="加密"):
        parse_invoice_file(pdf_bytes(1, encrypted=True))


# ---------------------------------------------------------------------------
# D6-fix1 FIX-1：PDF 渲染尺寸防护（防超大位图耗尽内存）
# ---------------------------------------------------------------------------


def test_pdf_oversized_5000pt_page_rejected_without_rendering(monkeypatch):
    """1.3KB 的 5000×5000pt 异常 PDF：在渲染前就按页面尺寸拒绝，不产生位图。"""
    render_calls = []

    def forbidden_render(self, *args, **kwargs):
        render_calls.append(True)
        raise AssertionError("超大页面不应进入渲染")

    monkeypatch.setattr(pdfium.PdfPage, "render", forbidden_render)
    data = pdf_bytes(1, page_size=(5000, 5000))
    with pytest.raises(InvoiceParseError, match="页面尺寸异常"):
        parse_invoice_file(data)
    assert render_calls == []  # 尺寸校验先于位图渲染


def test_pdf_a4_page_still_renders():
    parsed = parse_invoice_file(pdf_bytes(1))
    assert parsed.kind == "pdf"
    assert parsed.page_count == 1
    assert_jpeg(parsed.preview_jpeg)
    # A4 (595×842pt) 在 2400px 长边上限内，仍用 200DPI：短边约 1131px
    scale = _pdf_render_scale(595.28, 841.89)
    assert scale == pytest.approx(200 / 72)
    assert 841.89 * scale <= MAX_RENDER_SIDE


def test_pdf_a2_page_renders_with_long_side_capped():
    parsed = parse_invoice_file(pdf_bytes(1, page_size=(1191, 1684)))
    assert parsed.kind == "pdf"
    assert parsed.page_count == 1
    assert_jpeg(parsed.preview_jpeg)
    scale = _pdf_render_scale(1191, 1684)
    assert scale == pytest.approx(MAX_RENDER_SIDE / 1684)
    assert 1684 * scale <= MAX_RENDER_SIDE + 0.01  # 位图长边被 2400px 封顶


@pytest.mark.parametrize(
    "size",
    [
        (0, 100),
        (100, 0),
        (-1, 100),
        (100, -1),
        (float("nan"), 100),
        (float("inf"), 100),
        (100, float("-inf")),
        (1192, 1684),  # 短边超过 A2
        (1684, 1192),  # 横放时短边超限
        (1191, 1685),  # 长边超过 A2
        (5000, 5000),
    ],
)
def test_validate_render_size_pt_rejects_abnormal(size):
    with pytest.raises(InvoiceParseError, match="页面尺寸异常"):
        _validate_render_size_pt(*size)


def test_validate_render_size_pt_accepts_a4_and_a2_any_orientation():
    for width, height in ((595.28, 841.89), (1191, 1684), (1684, 1191)):
        _validate_render_size_pt(width, height)  # 不抛异常即通过


def test_validate_render_size_pt_rejects_non_numeric():
    with pytest.raises(InvoiceParseError, match="页面尺寸异常"):
        _validate_render_size_pt("abc", 100)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# OFD（zip）
# ---------------------------------------------------------------------------


def test_ofd_parse_text_and_coordinates():
    parsed = parse_invoice_file(ofd_bytes())
    assert parsed.kind == "ofd"
    assert parsed.page_count == 1
    # OFD 走文字+坐标回退路线：不下发页面图给视觉模型，由识别层使用 coord_text
    assert parsed.images == []
    assert parsed.preview_jpeg
    assert parsed.xml_bytes is None
    assert parsed.original_ext == "ofd"
    assert parsed.original_mime == "application/ofd"
    assert_jpeg(parsed.preview_jpeg)

    assert parsed.text_layer is not None
    assert "00000000000000000000" in parsed.text_layer  # 页码值进入文字层（供核对）
    assert "Invoice No:" in parsed.text_layer  # 模板层文字也被收集
    assert parsed.coord_text is not None
    assert "[x=20,y=30]" in parsed.coord_text
    assert "发票号码" in parsed.coord_text  # CustomTag ID→字段名映射生效


def test_ofd_without_text_pages_rejected():
    """页面和模板都没有文字对象时无法生成预览，应给出中文错误而不是空结果。"""
    empty_page = (
        "<ofd:Page " + OFD_NS + ">"
        "<ofd:Area><ofd:PhysicalBox>0 0 210 140</ofd:PhysicalBox></ofd:Area>"
        "<ofd:Content><ofd:Layer></ofd:Layer></ofd:Content></ofd:Page>"
    )
    document = (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
        "<ofd:Document " + OFD_NS + ">"
        '<ofd:Pages><ofd:Page ID="1" BaseLoc="Pages/Page_0/Content.xml"/></ofd:Pages>'
        "</ofd:Document>"
    )
    ofd = (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
        "<ofd:OFD " + OFD_NS + ' DocType="OFD" Version="1.0">'
        "<ofd:DocBody><ofd:DocRoot>Doc_0</ofd:DocRoot></ofd:DocBody></ofd:OFD>"
    )
    data = zip_with_entries(
        [
            ("OFD.xml", ofd),
            ("Doc_0/Document.xml", document),
            ("Doc_0/Pages/Page_0/Content.xml", empty_page),
        ]
    )
    with pytest.raises(InvoiceParseError, match="未能从 OFD"):
        parse_invoice_file(data)


def test_ofd_entry_count_limit_rejected():
    entries = [("OFD.xml", b"<ofd:OFD/>")]
    for index in range(500):
        entries.append((f"f{index}.bin", b"x"))
    with pytest.raises(InvoiceParseError, match="条目"):
        parse_invoice_file(zip_with_entries(entries))


def test_ofd_uncompressed_size_limit_rejected():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("OFD.xml", b"<ofd:OFD/>")
        info = zipfile.ZipInfo("big.bin")
        info.compress_type = zipfile.ZIP_DEFLATED
        with archive.open(info, "w") as handle:
            for _ in range(51):
                handle.write(bytes(1024 * 1024))
    data = buffer.getvalue()
    assert len(data) < MAX_FILE_BYTES  # 压缩后很小，但解压后超过 50MB
    with pytest.raises(InvoiceParseError, match="50MB"):
        parse_invoice_file(data)


def test_ofd_rejects_relative_traversal_path():
    data = ofd_bytes(extra_entries=[("../evil.xml", b"<x/>")])
    with pytest.raises(InvoiceParseError, match="非法路径"):
        parse_invoice_file(data)


def test_ofd_rejects_absolute_path():
    data = ofd_bytes(extra_entries=[("/etc/passwd", b"x")])
    with pytest.raises(InvoiceParseError, match="非法路径"):
        parse_invoice_file(data)


def test_ofd_oversized_page_size_rejected():
    with pytest.raises(InvoiceParseError, match="页面尺寸异常"):
        parse_invoice_file(ofd_bytes(page_size=(5000, 5000)))


@pytest.mark.parametrize("page_size", [(0, 140), (210, 0), (-210, 140), (210, -140)])
def test_ofd_non_positive_page_size_rejected(page_size):
    with pytest.raises(InvoiceParseError, match="页面尺寸异常"):
        parse_invoice_file(ofd_bytes(page_size=page_size))


def test_ofd_a2_page_renders_with_canvas_cap():
    parsed = parse_invoice_file(ofd_bytes(page_size=(420, 594)))
    assert parsed.kind == "ofd"
    assert_jpeg(parsed.preview_jpeg)
    scale = _ofd_render_scale(420, 594)
    assert scale == pytest.approx(MAX_RENDER_SIDE / 594)
    assert 594 * scale <= MAX_RENDER_SIDE + 0.01  # 中间画布长边被 2400px 封顶


def test_ofd_xxe_in_custom_tag_rejected():
    malicious = b"""<?xml version="1.0"?>
<!DOCTYPE root [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<root><InvoiceNo><ObjectRef>&xxe;</ObjectRef></InvoiceNo></root>"""
    data = ofd_bytes(custom_tag_xml=malicious)
    with pytest.raises(InvoiceParseError, match="不安全"):
        parse_invoice_file(data)


# ---------------------------------------------------------------------------
# XML（数电票）
# ---------------------------------------------------------------------------


def test_xml_invoice_parse():
    parsed = parse_invoice_file(INVOICE_XML)
    assert parsed.kind == "xml"
    assert parsed.xml_bytes == INVOICE_XML
    assert parsed.images == []
    assert parsed.page_count == 1
    assert parsed.text_layer is None
    assert parsed.coord_text is None
    assert parsed.original_mime == "application/xml"
    assert parsed.original_ext == "xml"
    assert_jpeg(parsed.preview_jpeg)


def test_xml_xxe_rejected():
    with pytest.raises(InvoiceParseError, match="不安全"):
        parse_invoice_file(XXE_XML)


def test_xml_non_invoice_rejected():
    with pytest.raises(InvoiceParseError, match="不是可识别"):
        parse_invoice_file(b"<root><item>1</item></root>")


# ---------------------------------------------------------------------------
# 预览图始终可用
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "factory",
    [jpeg_bytes, png_bytes, webp_bytes, pdf_bytes, ofd_bytes, lambda: INVOICE_XML],
)
def test_every_successful_parse_has_jpeg_preview(factory):
    parsed = parse_invoice_file(factory())
    assert_jpeg(parsed.preview_jpeg)
    assert parsed.preview_jpeg


# ---------------------------------------------------------------------------
# 真实样本（存在才跑；只做结构断言，不打印/不断言内容）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _REAL_PDFS, reason="未提供真实 PDF 样本")
def test_real_pdf_sample_structure():
    path = _REAL_PDFS[0]
    parsed = parse_invoice_file(path.read_bytes(), filename=path.name)
    assert parsed.kind == "pdf"
    assert parsed.page_count >= 1
    assert parsed.images
    assert_jpeg(parsed.preview_jpeg)
    assert parsed.text_layer  # 数电票 PDF 应有文字层用于核对


@pytest.mark.skipif(not _REAL_OFDS, reason="未提供真实 OFD 样本")
def test_real_ofd_sample_structure():
    path = _REAL_OFDS[0]
    parsed = parse_invoice_file(path.read_bytes(), filename=path.name)
    assert parsed.kind == "ofd"
    assert parsed.page_count >= 1
    assert parsed.images == []  # 文字+坐标回退路线
    assert_jpeg(parsed.preview_jpeg)
    assert parsed.text_layer
    assert parsed.coord_text and "[x=" in parsed.coord_text


# ---------------------------------------------------------------------------
# D11-fix2 FIX-1：OFD/XML 预览中文字体（Noto CJK / TTC 简体字面 / fc-match / warning）
# ---------------------------------------------------------------------------

_LOCAL_CJK_TTC_CANDIDATES = (
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


def _local_cjk_ttc() -> Path | None:
    for candidate in _LOCAL_CJK_TTC_CANDIDATES:
        path = Path(candidate)
        if path.is_file():
            return path
    return None


def _reset_font_state(monkeypatch, candidates) -> None:
    monkeypatch.setattr(invoice_parse, "_FONT_CANDIDATES", tuple(candidates))
    monkeypatch.setattr(invoice_parse, "_NO_CJK_FONT_WARNED", False)
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CACHE", None)
    # 单元测试不真的调用 fc-match；需要测试 fc-match 的用例自行覆盖
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CHECKED", True)
    invoice_parse._TTC_SC_INDEX_CACHE.clear()
    invoice_parse._load_font.cache_clear()


def test_font_candidate_order_and_dejavu_marking():
    candidates = list(invoice_parse._FONT_CANDIDATES)
    assert candidates.index("/System/Library/Fonts/Hiragino Sans GB.ttc") < candidates.index(
        "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc"
    )
    for noto_path in (
        "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    ):
        assert noto_path in candidates
        assert candidates.index(noto_path) < candidates.index(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        )
    assert invoice_parse._is_non_cjk_font_candidate(
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    )
    assert not invoice_parse._is_non_cjk_font_candidate(
        "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc"
    )


@pytest.mark.parametrize(
    ("face_name", "expected"),
    [
        ("Noto Sans CJK SC", True),
        ("Noto Sans Mono CJK SC", True),
        ("Heiti SC", True),
        ("Hiragino Sans GB W3", True),
        ("Simplified Chinese", True),
        ("简体中文", True),
        ("Noto Sans CJK JP", False),
        ("Noto Sans CJK KR", False),
        ("Heiti TC", False),
    ],
)
def test_simplified_chinese_face_detection(face_name, expected):
    assert invoice_parse._font_face_is_simplified_chinese(face_name) is expected


def test_load_font_prefers_cjk_candidate_and_detects_ttc_sc_face(monkeypatch):
    cjk_font = _local_cjk_ttc()
    if cjk_font is None:
        pytest.skip("本机没有可用的 CJK TTC 字体")

    _reset_font_state(monkeypatch, ("/nonexistent/not-a-font.ttf", str(cjk_font)))
    calls: list[Path] = []
    original = invoice_parse._choose_ttc_index

    def spy(path: Path):
        calls.append(Path(path))
        return original(path)

    monkeypatch.setattr(invoice_parse, "_choose_ttc_index", spy)

    font = invoice_parse._load_font(24)

    assert isinstance(font, ImageFont.FreeTypeFont)
    assert calls and calls[0] == cjk_font
    chosen_index = invoice_parse._TTC_SC_INDEX_CACHE[str(cjk_font)]
    assert chosen_index >= 0
    if cjk_font.name == "STHeiti Light.ttc":
        # STHeiti index 0 = Heiti TC，index 1 = Heiti SC：必须探测到简体字面
        assert chosen_index == 1


@pytest.mark.skipif(
    _local_cjk_ttc() is None, reason="本机没有可用的 CJK TTC 字体"
)
def test_cjk_glyphs_render_distinctly(monkeypatch):
    cjk_font = _local_cjk_ttc()
    assert cjk_font is not None
    _reset_font_state(monkeypatch, (str(cjk_font),))
    font = invoice_parse._load_font(32)
    if not isinstance(font, ImageFont.FreeTypeFont):
        pytest.skip("未加载到 FreeType CJK 字体")

    def render(char: str) -> bytes:
        image = Image.new("L", (56, 56), 255)
        ImageDraw.Draw(image).text((6, 6), char, fill=0, font=font)
        return image.tobytes()

    assert render("购") != render("买")
    assert render("购") == render("购")


def test_fc_match_fallback_is_cached(monkeypatch):
    cjk_font = _local_cjk_ttc()
    if cjk_font is None:
        pytest.skip("本机没有可用的 CJK TTC 字体")

    calls: list[list[str]] = []

    class _Completed:
        stdout = str(cjk_font) + "\n"

    def fake_run(command, **kwargs):
        calls.append(list(command))
        return _Completed()

    monkeypatch.setattr(invoice_parse.shutil, "which", lambda name: "/usr/bin/fc-match")
    monkeypatch.setattr(invoice_parse.subprocess, "run", fake_run)
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CACHE", None)
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CHECKED", False)

    first = invoice_parse._fc_match_font_path()
    second = invoice_parse._fc_match_font_path()

    assert first == second == str(cjk_font)
    assert len(calls) == 1  # 只调用一次并缓存
    assert calls[0][:2] == ["/usr/bin/fc-match", "-f"]


def test_fc_match_missing_executable_is_cached(monkeypatch):
    monkeypatch.setattr(invoice_parse.shutil, "which", lambda name: None)
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CACHE", None)
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CHECKED", False)
    assert invoice_parse._fc_match_font_path() is None
    # 再调用一次也返回 None（命中已检查缓存，不再找 fc-match）
    assert invoice_parse._fc_match_font_path() is None
    assert invoice_parse._FC_MATCH_CHECKED is True


def test_missing_cjk_font_warns_once_and_falls_back(monkeypatch, caplog):
    _reset_font_state(monkeypatch, ("/nonexistent/a.ttf", "/nonexistent/b.ttc"))
    logger_name = "app.services.invoice_parse"
    with caplog.at_level(logging.WARNING, logger=logger_name):
        font = invoice_parse._load_font(18)
        invoice_parse._warn_no_cjk_font_once()
        invoice_parse._warn_no_cjk_font_once()

    messages = [record.message for record in caplog.records]
    assert sum("未找到中文字体" in message for message in messages) == 1
    assert font is not None


def test_dejavu_is_not_treated_as_cjk(monkeypatch, caplog):
    dejavu = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not dejavu.is_file():
        pytest.skip("本机没有 DejaVuSans 字体")
    _reset_font_state(monkeypatch, (str(dejavu),))
    with caplog.at_level(logging.WARNING, logger="app.services.invoice_parse"):
        font = invoice_parse._load_font(18)
    assert font is not None
    assert any("未找到中文字体" in record.message for record in caplog.records)


def test_startup_font_check_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(invoice_parse, "_FONT_CANDIDATES", ("/nonexistent/a.ttf",))
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CACHE", None)
    monkeypatch.setattr(invoice_parse, "_FC_MATCH_CHECKED", True)
    monkeypatch.setattr(invoice_parse, "_NO_CJK_FONT_WARNED", False)
    with caplog.at_level(logging.WARNING, logger="app.services.invoice_parse"):
        invoice_parse._startup_font_check()
        invoice_parse._startup_font_check()
    assert (
        sum("未找到中文字体" in record.message for record in caplog.records) == 1
    )


@pytest.fixture(autouse=True)
def _clear_font_cache_after_test():
    """字体缓存是模块级 lru_cache；测试 monkeypatch 候选后避免污染后续用例。"""
    yield
    invoice_parse._TTC_SC_INDEX_CACHE.clear()
    invoice_parse._load_font.cache_clear()
