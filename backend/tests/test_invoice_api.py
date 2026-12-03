"""发票识别 + 台账 API 测试。

全部 mock 解析层（invoice_parse.parse_invoice_file）与 LLM（llm.chat_json），
不访问真实网络、不使用仓库里的真实发票样本。
"""

from __future__ import annotations

import io
from datetime import date as DateOnly
from decimal import Decimal
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlmodel import Session, select

from app.services.legal import LEGAL_VERSION
from app import db
from app.db import engine
from app.models import Company, InvoiceFile, LedgerEntry, Message, utcnow
from app.services import invoice_parse, invoice_recognize, llm
from app.services.tax_id import tax_id_check_digit

PASSWORD = "password123"
# 全部为虚构合成税号，但校验位按 GB 32100-2015 计算（见 test_tax_id.py），
# 识别流程的校验位检查不会把它们标成「请核对」。
COMPANY_TAX_ID = "91310000MA1FL0QH89"
OTHER_TAX_ID = "91320000MA2N7XYA3X"
SELLER_TAX_ID = "91320500MA3R8ABC7N"
# 合成发票号（20 位纯数字，不代表任何真实发票）
INVOICE_NUMBER = "12345678901234567890"


def _jpeg_bytes(color=(200, 30, 30)) -> bytes:
    """生成一张最小的真实 JPEG（识别层会对页面图做 PIL 压缩）。"""
    buffer = io.BytesIO()
    Image.new("RGB", (24, 24), color=color).save(buffer, format="JPEG")
    return buffer.getvalue()


# 合法 JPEG：mock 解析层返回的页面图 / 预览图必须是可解码图片
FAKE_IMAGE = _jpeg_bytes()
FAKE_PREVIEW = _jpeg_bytes((10, 120, 220))


# ---------------------------------------------------------------------------
# 基础工具 / fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def uploads_dir(monkeypatch, tmp_path):
    """上传目录改到 tmp_path，绝不写 backend/data/uploads。"""
    directory = tmp_path / "uploads"
    monkeypatch.setattr(invoice_recognize, "UPLOADS_DIR", directory)
    return directory


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """默认禁止真实 LLM 调用；需要时用例内再 monkeypatch 覆盖。"""

    async def forbidden(*args, **kwargs):
        raise AssertionError("测试不应调用真实 LLM，请 mock llm.chat_json")

    monkeypatch.setattr(llm, "chat_json", forbidden)


def build_company_payload(tax_id=COMPANY_TAX_ID, *, industry="批发零售"):
    payload = {
        "name": "上海测试贸易有限公司",
        "short_name": "测试贸易",
        "taxpayer_type": "small",
        "industry": industry,
        "region": "上海市",
    }
    if tax_id is not None:
        payload["tax_id"] = tax_id
    return payload


def register_user(
    client, username="user_a", *, tax_id=COMPANY_TAX_ID, with_company=True, industry="批发零售"
):
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    if not with_company:
        return {"headers": headers, "company_id": None, "tax_id": None}
    saved = client.put(
        "/api/company",
        json=build_company_payload(tax_id, industry=industry),
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    company = client.get("/api/me", headers=headers).json()["company"]
    return {"headers": headers, "company_id": company["id"], "tax_id": company["tax_id"]}


def make_parsed(**overrides):
    """按 invoice_parse.ParsedInvoice 契约构造测试替身。"""
    values = {
        "kind": "image",
        "images": [FAKE_IMAGE],
        "text_layer": None,
        "coord_text": None,
        "xml_bytes": None,
        "original_mime": "image/jpeg",
        "page_count": 1,
        "preview_jpeg": FAKE_PREVIEW,
        "original_ext": "jpg",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def mock_parse(monkeypatch, parsed):
    calls = []

    def fake_parse(data, filename=""):
        calls.append({"data": data, "filename": filename})
        if isinstance(parsed, Exception):
            raise parsed
        return parsed

    monkeypatch.setattr(invoice_parse, "parse_invoice_file", fake_parse)
    return calls


def mock_chat_json(monkeypatch, raw=None, error=None):
    calls = []

    async def fake_chat_json(messages, **kwargs):
        calls.append({"messages": messages, "kwargs": kwargs})
        if error is not None:
            raise error
        return raw

    monkeypatch.setattr(llm, "chat_json", fake_chat_json)
    return calls


def make_raw(**overrides):
    raw = {
        "invoice_number": INVOICE_NUMBER,
        "invoice_type": "数电发票（普通发票）",
        "date": "2026年10月17日",
        "seller_name": "苏州测试服务有限公司",
        "seller_tax_id": SELLER_TAX_ID.lower(),
        "buyer_name": "上海测试贸易有限公司",
        "buyer_tax_id": COMPANY_TAX_ID,
        "items": [
            {"name": "服务费", "amount": "2,141.51", "tax_rate": "6%", "tax_amount": 128.49}
        ],
        "amount": "¥2,141.51",
        "tax_amount": "128.49",
        "total": "2,270.00",
        "total_in_words": "贰仟贰佰柒拾元整",
        "category": "业务招待",
    }
    raw.update(overrides)
    return raw


def post_recognize(client, headers, *, data=FAKE_IMAGE, filename="invoice.jpg"):
    return client.post(
        "/api/invoices/recognize",
        files={"file": (filename, data, "application/octet-stream")},
        headers=headers,
    )


def ledger_payload(**overrides):
    payload = {
        "direction": "expense",
        "date": "2026-10-17",
        "counterparty_name": "苏州测试服务有限公司",
        "counterparty_tax_id": SELLER_TAX_ID,
        "item_summary": "办公用品",
        "amount": 100,
        "tax_rate": 0.13,
        "tax_amount": 13,
        "total": 113,
        "category": "办公用品",
        "invoice_number": None,
        "file_id": None,
        "note": "",
        "source": "manual",
    }
    payload.update(overrides)
    return payload


def insert_ledger_entry(company_id, **overrides):
    now = utcnow()
    values = {
        "company_id": company_id,
        "direction": "expense",
        "date": DateOnly(2026, 10, 17),
        "counterparty_name": "苏州测试服务有限公司",
        "counterparty_tax_id": SELLER_TAX_ID,
        "item_summary": "服务费",
        "amount": Decimal("2141.51"),
        "tax_rate": Decimal("0.06"),
        "tax_amount": Decimal("128.49"),
        "total": Decimal("2270.00"),
        "category": "业务招待",
        "invoice_number": INVOICE_NUMBER,
        "file_id": None,
        "note": "",
        "source": "manual",
        "created_at": now,
        "updated_at": now,
    }
    values.update(overrides)
    entry = LedgerEntry(**values)
    with Session(engine) as session:
        session.add(entry)
        session.commit()
        session.refresh(entry)
        return int(entry.id)


def table_columns(target_engine, table: str) -> set[str]:
    with target_engine.connect() as connection:
        rows = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
    return {row[1] for row in rows}


# ---------------------------------------------------------------------------
# Company.tax_id（API 层校验 + /me 返回）
# ---------------------------------------------------------------------------


def test_company_tax_id_roundtrip_and_clear(client):
    setup = register_user(client, "company_tax", tax_id=None)
    headers = setup["headers"]

    saved = client.put(
        "/api/company",
        json=build_company_payload(f" {COMPANY_TAX_ID.lower()} "),
        headers=headers,
    )
    assert saved.status_code == 200
    assert saved.json()["tax_id"] == COMPANY_TAX_ID
    me = client.get("/api/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["company"]["tax_id"] == COMPANY_TAX_ID

    # 允许清空
    cleared = client.put("/api/company", json=build_company_payload(None), headers=headers)
    assert cleared.status_code == 200
    assert cleared.json()["tax_id"] is None


def test_company_tax_id_invalid_rejected_with_chinese_message(client):
    setup = register_user(client, "company_bad_tax", tax_id=None)
    response = client.put(
        "/api/company",
        json=build_company_payload("12345"),
        headers=setup["headers"],
    )
    assert response.status_code == 422
    assert "统一社会信用代码" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 归一化纯函数
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026年10月17日", "2026-10-17"),
        ("2026/10/17", "2026-10-17"),
        ("2026.10.17", "2026-10-17"),
        ("2026-10-17", "2026-10-17"),
        ("20261017", "2026-10-17"),
        ("不是日期", None),
        ("2026-13-01", None),
    ],
)
def test_normalize_date(value, expected):
    assert invoice_recognize.normalize_date(value) == expected


@pytest.mark.parametrize(
    ("value", "expected_rate", "expected_exempt"),
    [
        (6, 0.06, False),
        ("6", 0.06, False),
        ("6%", 0.06, False),
        ("0.06", 0.06, False),
        ("13%", 0.13, False),
        ("免税", 0.0, True),
        ("不征税", 0.0, True),
    ],
)
def test_normalize_tax_rate(value, expected_rate, expected_exempt):
    rate, exempt = invoice_recognize.normalize_tax_rate(value)
    assert rate == pytest.approx(expected_rate)
    assert exempt is expected_exempt


def test_normalize_tax_id_strips_and_uppercases():
    assert invoice_recognize.normalize_tax_id(f" {COMPANY_TAX_ID.lower()} ") == COMPANY_TAX_ID


def test_normalize_fields_amounts_items_and_category_fallback():
    fields = invoice_recognize.normalize_fields(make_raw(category="不存在的分类"))
    assert fields["date"] == "2026-10-17"
    assert fields["seller_tax_id"] == SELLER_TAX_ID
    assert fields["buyer_tax_id"] == COMPANY_TAX_ID
    assert fields["amount"] == pytest.approx(2141.51)
    assert fields["tax_amount"] == pytest.approx(128.49)
    assert fields["total"] == pytest.approx(2270.00)
    assert fields["category"] == "其他"
    assert fields["items"][0]["tax_rate"] == pytest.approx(0.06)
    assert fields["items"][0]["amount"] == pytest.approx(2141.51)


# ---------------------------------------------------------------------------
# 识别 API
# ---------------------------------------------------------------------------


def test_recognize_happy_path_fields_status_direction(client, monkeypatch):
    setup = register_user(client, "inv_happy")
    mock_parse(monkeypatch, make_parsed())
    llm_calls = mock_chat_json(monkeypatch, make_raw())

    response = post_recognize(client, setup["headers"])

    assert response.status_code == 200, response.text
    body = response.json()
    fields = body["fields"]
    assert fields["invoice_number"] == INVOICE_NUMBER
    assert fields["date"] == "2026-10-17"
    assert fields["invoice_type"] == "数电发票（普通发票）"
    assert fields["seller_tax_id"] == SELLER_TAX_ID
    assert fields["buyer_tax_id"] == COMPANY_TAX_ID
    assert fields["amount"] == pytest.approx(2141.51)
    assert fields["tax_amount"] == pytest.approx(128.49)
    assert fields["total"] == pytest.approx(2270.0)
    assert fields["category"] == "业务招待"
    assert body["direction"] == "expense"
    assert body["duplicate"] is None
    assert set(body["field_status"]) >= set(invoice_recognize.FIELD_NAMES)
    assert all(item["status"] == "ok" for item in body["field_status"].values())
    assert body["file_id"]
    assert body["preview_url"] == f"/api/invoices/{body['file_id']}/preview"

    # 图片走视觉消息：包含 image_url content block
    user_content = llm_calls[0]["messages"][1]["content"]
    assert any(part.get("type") == "image_url" for part in user_content)
    # 响应绝不包含内部存储路径
    assert "stored_path" not in response.text
    assert "uploads" not in response.text

    # 保存了 InvoiceFile，但没有写台账
    with Session(engine) as session:
        assert session.get(InvoiceFile, body["file_id"]) is not None
        assert session.exec(select(LedgerEntry)).all() == []


def test_recognize_income_direction_when_seller_is_company(client, monkeypatch):
    setup = register_user(client, "inv_income")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        make_raw(
            buyer_name="别的公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_name="上海测试贸易有限公司",
            seller_tax_id=COMPANY_TAX_ID,
            category="采购成本",
        ),
    )

    body = post_recognize(client, setup["headers"]).json()

    assert body["direction"] == "income"
    # D27：收入方向默认取企业行业收入列表第一项（测试企业=批发零售→商品销售收入），
    # 忽略发票模型/关键词给出的支出分类
    assert body["fields"]["category"] == "商品销售收入"
    assert body["field_status"]["seller_tax_id"]["status"] == "ok"


def test_recognize_income_default_follows_company_industry(client, monkeypatch):
    """D27：信息技术→软件服务；未填写行业→兜底第一项主营业务收入。"""
    it_setup = register_user(client, "inv_income_it", industry="信息技术")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        make_raw(
            buyer_name="别的公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_tax_id=COMPANY_TAX_ID,
            category="业务招待",
        ),
    )
    body = post_recognize(client, it_setup["headers"]).json()
    assert body["direction"] == "income"
    assert body["fields"]["category"] == "软件服务"

    unknown_setup = register_user(client, "inv_income_unknown", industry="")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        make_raw(
            buyer_name="别的公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_tax_id=COMPANY_TAX_ID,
            category="采购成本",
        ),
    )
    body = post_recognize(client, unknown_setup["headers"]).json()
    assert body["direction"] == "income"
    assert body["fields"]["category"] == "主营业务收入"


def test_recognize_neither_party_warns(client, monkeypatch):
    setup = register_user(client, "inv_neither")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        make_raw(
            buyer_name="别的购买方有限公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_name="别的销售方有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    body = post_recognize(client, setup["headers"]).json()

    assert body["direction"] is None
    assert any("都不是本企业" in warning for warning in body["warnings"])


def test_recognize_without_company_tax_id_warns_to_add_it(client, monkeypatch):
    setup = register_user(client, "inv_no_tax", tax_id=None)
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        make_raw(buyer_name="别的购买方有限公司", seller_name="别的销售方有限公司"),
    )

    body = post_recognize(client, setup["headers"]).json()

    assert body["direction"] is None
    assert any("统一社会信用代码" in warning for warning in body["warnings"])


def test_recognize_entertainment_category_adds_policy_risk_tips(client, monkeypatch):
    setup = register_user(client, "inv_risk")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, make_raw(category="业务招待"))

    body = post_recognize(client, setup["headers"]).json()

    tids = {tip["doc_id"] for tip in body["risk_tips"]}
    assert tids == {"eit-expense-deduction", "vat-input-nondeductible"}
    assert all(tip["title"] for tip in body["risk_tips"])
    assert all(tip["tip"] for tip in body["risk_tips"])


def test_recognize_duplicate_invoice_warns(client, monkeypatch):
    setup = register_user(client, "inv_duplicate")
    existing_id = insert_ledger_entry(setup["company_id"])
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, make_raw())

    body = post_recognize(client, setup["headers"]).json()

    assert body["duplicate"] is not None
    assert body["duplicate"]["id"] == existing_id
    assert any("已入账" in warning for warning in body["warnings"])


def test_recognize_amount_mismatch_marks_checks(client, monkeypatch):
    setup = register_user(client, "inv_amount_bad")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, make_raw(total="9,999.00"))

    status = post_recognize(client, setup["headers"]).json()["field_status"]

    for name in ("amount", "tax_amount", "total"):
        assert status[name]["status"] == "check"
        assert "价税合计" in status[name]["reason"]


def test_recognize_item_sum_mismatch_marks_checks(client, monkeypatch):
    setup = register_user(client, "inv_items_bad")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        make_raw(items=[{"name": "服务费", "amount": 100, "tax_rate": "6%", "tax_amount": 128.49}]),
    )

    status = post_recognize(client, setup["headers"]).json()["field_status"]

    assert status["items"]["status"] == "check"
    assert "明细" in status["items"]["reason"]
    assert status["amount"]["status"] == "check"


def test_recognize_bad_tax_id_and_invoice_number_marks_checks(client, monkeypatch):
    setup = register_user(client, "inv_bad_ids")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        make_raw(invoice_number="123", seller_tax_id="ABC", buyer_tax_id="XYZ"),
    )

    status = post_recognize(client, setup["headers"]).json()["field_status"]

    assert status["invoice_number"]["status"] == "check"
    assert "20 位" in status["invoice_number"]["reason"]
    assert status["seller_tax_id"]["status"] == "check"
    assert status["buyer_tax_id"]["status"] == "check"
    assert "18 位" in status["seller_tax_id"]["reason"]


def test_recognize_text_layer_verbatim_hit_ok(client, monkeypatch):
    setup = register_user(client, "inv_text_ok")
    text_layer = f"发票号码 {INVOICE_NUMBER} 购买方 {COMPANY_TAX_ID} 销售方 {SELLER_TAX_ID} 价税合计 2270.00"
    mock_parse(monkeypatch, make_parsed(kind="pdf", text_layer=text_layer))
    mock_chat_json(monkeypatch, make_raw())

    status = post_recognize(client, setup["headers"]).json()["field_status"]

    for name in ("invoice_number", "buyer_tax_id", "seller_tax_id", "total"):
        assert status[name]["status"] == "ok"


def test_recognize_text_layer_mismatch_marks_checks(client, monkeypatch):
    setup = register_user(client, "inv_text_bad")
    mock_parse(monkeypatch, make_parsed(kind="pdf", text_layer="完全无关的发票文字"))
    mock_chat_json(monkeypatch, make_raw())

    status = post_recognize(client, setup["headers"]).json()["field_status"]

    for name in ("invoice_number", "buyer_tax_id", "seller_tax_id", "total"):
        assert status[name]["status"] == "check"
        assert "文字层" in status[name]["reason"]


XML_INVOICE = """<?xml version="1.0" encoding="UTF-8"?>
<EInvoice>
  <InvoiceNumber>{number}</InvoiceNumber>
  <InvoiceType>数电发票（普通发票）</InvoiceType>
  <IssueDate>2026-10-17</IssueDate>
  <BuyerName>上海测试贸易有限公司</BuyerName>
  <BuyerTaxID>{buyer}</BuyerTaxID>
  <SellerName>苏州测试服务有限公司</SellerName>
  <SellerTaxID>{seller}</SellerTaxID>
  <Amount>2141.51</Amount>
  <TaxAmount>128.49</TaxAmount>
  <Total>2270.00</Total>
  <TotalInWords>贰仟贰佰柒拾元整</TotalInWords>
  <Item>
    <ItemName>服务费</ItemName>
    <Amount>2141.51</Amount>
    <TaxRate>0.06</TaxRate>
    <TaxAmount>128.49</TaxAmount>
  </Item>
</EInvoice>"""


def _xml_bytes() -> bytes:
    return XML_INVOICE.format(
        number=INVOICE_NUMBER, buyer=COMPANY_TAX_ID, seller=SELLER_TAX_ID
    ).encode("utf-8")


def test_recognize_xml_parses_structured_fields_without_llm(client, monkeypatch):
    setup = register_user(client, "inv_xml")
    mock_parse(
        monkeypatch,
        make_parsed(
            kind="xml",
            images=[],
            xml_bytes=_xml_bytes(),
            preview_jpeg=b"xml-preview",
            original_ext="xml",
        ),
    )

    body = post_recognize(client, setup["headers"], filename="invoice.xml").json()

    assert body["fields"]["invoice_number"] == INVOICE_NUMBER
    assert body["fields"]["date"] == "2026-10-17"
    assert body["fields"]["buyer_tax_id"] == COMPANY_TAX_ID
    assert body["fields"]["seller_tax_id"] == SELLER_TAX_ID
    assert body["fields"]["total"] == pytest.approx(2270.0)
    assert body["fields"]["total_in_words"] == "贰仟贰佰柒拾元整"
    assert body["fields"]["items"][0]["name"] == "服务费"
    assert body["direction"] == "expense"


def test_recognize_xml_with_xxe_is_rejected(client, monkeypatch):
    setup = register_user(client, "inv_xxe")
    xxe = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<EInvoice><InvoiceNumber>&xxe;</InvoiceNumber></EInvoice>"
    )
    mock_parse(monkeypatch, make_parsed(kind="xml", images=[], xml_bytes=xxe))

    response = post_recognize(client, setup["headers"], filename="invoice.xml")

    assert response.status_code == 400
    assert "detail" in response.json()


def test_recognize_ofd_coord_text_fallback(client, monkeypatch):
    setup = register_user(client, "inv_coord")
    mock_parse(
        monkeypatch,
        make_parsed(
            kind="ofd",
            images=[],
            coord_text="[x=10,y=20] 购买方：上海测试贸易有限公司\n[x=200,y=20] 销售方：苏州测试服务有限公司",
        ),
    )
    llm_calls = mock_chat_json(monkeypatch, make_raw())

    response = post_recognize(client, setup["headers"], filename="invoice.ofd")

    assert response.status_code == 200
    user_content = llm_calls[0]["messages"][1]["content"]
    assert isinstance(user_content, str)
    assert "坐标" in user_content
    assert "上海测试贸易有限公司" in user_content


def test_recognize_parse_error_passthrough(client, monkeypatch):
    setup = register_user(client, "inv_parse_error")
    mock_parse(monkeypatch, invoice_parse.InvoiceParseError("文件大小不能超过 10MB"))

    response = post_recognize(client, setup["headers"])

    assert response.status_code == 400
    assert response.json()["detail"] == "文件大小不能超过 10MB"


def test_recognize_llm_error_returns_503_and_saves_nothing(client, monkeypatch, uploads_dir):
    setup = register_user(client, "inv_llm_error")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, error=llm.LLMError("AI 暂时繁忙，请稍后重试"))

    response = post_recognize(client, setup["headers"])

    assert response.status_code == 503
    assert response.json()["detail"] == "AI 暂时繁忙，请稍后重试"
    assert not uploads_dir.exists() or not any(uploads_dir.rglob("*"))


def test_recognize_rejects_oversize_file_before_parsing(client, monkeypatch):
    setup = register_user(client, "inv_oversize")
    parse_calls = mock_parse(monkeypatch, make_parsed())

    response = post_recognize(
        client,
        setup["headers"],
        data=b"x" * (invoice_recognize.MAX_UPLOAD_BYTES + 1),
    )

    assert response.status_code == 413
    assert "10MB" in response.json()["detail"]
    assert parse_calls == []


def test_recognize_rejects_empty_file(client):
    setup = register_user(client, "inv_empty")

    response = post_recognize(client, setup["headers"], data=b"")

    assert response.status_code == 422
    assert "上传文件为空" in response.json()["detail"]


def test_recognize_requires_login_and_company(client):
    response = client.post(
        "/api/invoices/recognize",
        files={"file": ("invoice.jpg", b"x", "application/octet-stream")},
    )
    assert response.status_code == 401

    no_company = register_user(client, "inv_no_company", with_company=False)
    response = post_recognize(client, no_company["headers"])
    assert response.status_code == 400
    assert "企业资料" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 预览接口（鉴权 + 公司隔离）
# ---------------------------------------------------------------------------


def _recognize_once(client, headers, monkeypatch, *, preview=FAKE_PREVIEW):
    mock_parse(monkeypatch, make_parsed(preview_jpeg=preview))
    mock_chat_json(monkeypatch, make_raw())
    response = post_recognize(client, headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_preview_returns_jpeg(client, monkeypatch):
    setup = register_user(client, "inv_preview")
    body = _recognize_once(client, setup["headers"], monkeypatch)

    response = client.get(body["preview_url"], headers=setup["headers"])

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.content == FAKE_PREVIEW


def test_preview_is_isolated_by_company_and_requires_login(client, monkeypatch):
    owner = register_user(client, "inv_preview_owner")
    stranger = register_user(client, "inv_preview_stranger")
    body = _recognize_once(client, owner["headers"], monkeypatch)

    assert (
        client.get(body["preview_url"], headers=stranger["headers"]).status_code == 404
    )
    assert client.get(body["preview_url"]).status_code == 401
    assert (
        client.get("/api/invoices/not-a-real-file/preview", headers=owner["headers"]).status_code
        == 404
    )



# ---------------------------------------------------------------------------
# 台账 API
# ---------------------------------------------------------------------------


def test_ledger_manual_create_list_totals_and_filters(client):
    setup = register_user(client, "ledger_list")
    headers = setup["headers"]

    expense = client.post("/api/ledger", json=ledger_payload(), headers=headers)
    assert expense.status_code == 200, expense.text
    income = client.post(
        "/api/ledger",
        json=ledger_payload(
            direction="income",
            date="2026-10-20",
            category="产品收入",
            counterparty_name="某客户",
            amount=200,
            tax_rate=0,
            tax_amount=0,
            total=200,
        ),
        headers=headers,
    )
    assert income.status_code == 200
    previous_month = client.post(
        "/api/ledger",
        json=ledger_payload(date="2026-09-30", amount=50, tax_amount=0, total=50),
        headers=headers,
    )
    assert previous_month.status_code == 200

    body = client.get("/api/ledger?month=2026-10", headers=headers).json()
    assert body["month"] == "2026-10"
    # 日期倒序
    assert [item["direction"] for item in body["items"]] == ["income", "expense"]
    assert body["totals"]["income"] == pytest.approx(200.0)
    assert body["totals"]["expense"] == pytest.approx(113.0)
    # FIX-2：结余 = 收入 - 支出，2 位小数
    assert body["totals"]["balance"] == pytest.approx(87.0)
    assert body["totals"]["count"] == 2

    filtered = client.get(
        "/api/ledger?month=2026-10&direction=expense", headers=headers
    ).json()
    assert [item["direction"] for item in filtered["items"]] == ["expense"]
    # D18-fix1：合计反映全部筛选（含方向）——只看支出时收入合计为 0，结余为负支出
    assert filtered["totals"]["income"] == pytest.approx(0.0)
    assert filtered["totals"]["expense"] == pytest.approx(113.0)
    assert filtered["totals"]["balance"] == pytest.approx(-113.0)
    assert filtered["totals"]["count"] == 1

    everything = client.get("/api/ledger", headers=headers).json()
    assert len(everything["items"]) == 3


def test_ledger_totals_include_negative_balance(client):
    """FIX-2：一条 2270.00 支出 -> totals.balance == -2270.00（前端据此显示 -¥2,270.00）。"""
    setup = register_user(client, "ledger_balance")
    insert_ledger_entry(setup["company_id"])  # 2270.00 支出

    body = client.get("/api/ledger?month=2026-10", headers=setup["headers"]).json()

    assert len(body["items"]) == 1
    assert body["totals"]["income"] == pytest.approx(0.0)
    assert body["totals"]["expense"] == pytest.approx(2270.0)
    assert body["totals"]["balance"] == pytest.approx(-2270.0)
    assert body["totals"]["count"] == 1


def test_ledger_duplicate_409_then_override_overwrites(client):
    setup = register_user(client, "ledger_dup")
    headers = setup["headers"]
    payload = ledger_payload(invoice_number=INVOICE_NUMBER, category="业务招待")

    first = client.post("/api/ledger", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    duplicate = client.post("/api/ledger", json=payload, headers=headers)
    assert duplicate.status_code == 409
    assert "已入账" in duplicate.json()["detail"]

    overridden = client.post(
        "/api/ledger",
        json={
            **payload,
            "amount": 900,
            "tax_amount": 99,
            "total": 999,
            "override_duplicate": True,
        },
        headers=headers,
    )
    assert overridden.status_code == 200, overridden.text
    assert overridden.json()["id"] == first.json()["id"]
    assert overridden.json()["total"] == pytest.approx(999.0)
    assert len(client.get("/api/ledger", headers=headers).json()["items"]) == 1


def test_ledger_confirm_recognized_invoice_links_file(client, monkeypatch):
    setup = register_user(client, "ledger_confirm")
    body = _recognize_once(client, setup["headers"], monkeypatch)
    fields = body["fields"]

    payload = ledger_payload(
        direction=body["direction"],
        date=fields["date"],
        counterparty_name=fields["seller_name"],
        counterparty_tax_id=fields["seller_tax_id"],
        item_summary="服务费",
        amount=fields["amount"],
        tax_rate=fields["items"][0]["tax_rate"],
        tax_amount=fields["tax_amount"],
        total=fields["total"],
        category=fields["category"],
        invoice_number=fields["invoice_number"],
        file_id=body["file_id"],
        source="invoice",
    )
    created = client.post("/api/ledger", json=payload, headers=setup["headers"])

    assert created.status_code == 200, created.text
    assert created.json()["file_id"] == body["file_id"]
    assert created.json()["source"] == "invoice"
    assert created.json()["invoice_number"] == INVOICE_NUMBER


def test_ledger_update_and_delete(client):
    setup = register_user(client, "ledger_update")
    headers = setup["headers"]
    created = client.post("/api/ledger", json=ledger_payload(), headers=headers).json()

    updated = client.put(
        f"/api/ledger/{created['id']}",
        json=ledger_payload(
            category="差旅交通", amount=400, tax_amount=100, total=500
        ),
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["category"] == "差旅交通"
    assert updated.json()["total"] == pytest.approx(500.0)

    deleted = client.delete(f"/api/ledger/{created['id']}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}
    assert client.get("/api/ledger", headers=headers).json()["items"] == []
    assert client.delete(f"/api/ledger/{created['id']}", headers=headers).status_code == 404


def test_ledger_is_isolated_by_company(client):
    owner = register_user(client, "ledger_owner")
    stranger = register_user(client, "ledger_stranger")
    created = client.post(
        "/api/ledger", json=ledger_payload(), headers=owner["headers"]
    ).json()

    assert client.get("/api/ledger", headers=stranger["headers"]).json()["items"] == []
    assert (
        client.put(
            f"/api/ledger/{created['id']}",
            json=ledger_payload(),
            headers=stranger["headers"],
        ).status_code
        == 404
    )
    assert (
        client.delete(f"/api/ledger/{created['id']}", headers=stranger["headers"]).status_code
        == 404
    )


def test_ledger_validation_errors_are_chinese(client):
    setup = register_user(client, "ledger_validation")
    headers = setup["headers"]

    bad_month = client.get("/api/ledger?month=2026-13", headers=headers)
    assert bad_month.status_code == 422
    assert "月份" in bad_month.json()["detail"]

    bad_direction = client.get("/api/ledger?direction=foo", headers=headers)
    assert bad_direction.status_code == 422
    assert "detail" in bad_direction.json()

    bad_category = client.post(
        "/api/ledger", json=ledger_payload(category="乱写的分类"), headers=headers
    )
    assert bad_category.status_code == 422
    assert "分类" in bad_category.json()["detail"]

    bad_date = client.post(
        "/api/ledger", json=ledger_payload(date="2026/10/17"), headers=headers
    )
    assert bad_date.status_code == 422
    assert "日期" in bad_date.json()["detail"]

    negative = client.post(
        "/api/ledger", json=ledger_payload(amount=-1), headers=headers
    )
    assert negative.status_code == 422
    assert "金额不能为负" in negative.json()["detail"]

    bad_tax_id = client.post(
        "/api/ledger", json=ledger_payload(counterparty_tax_id="abc"), headers=headers
    )
    assert bad_tax_id.status_code == 422
    assert "税号" in bad_tax_id.json()["detail"]

    missing_file = client.post(
        "/api/ledger", json=ledger_payload(file_id="not-a-real-file"), headers=headers
    )
    assert missing_file.status_code == 404
    assert "发票文件" in missing_file.json()["detail"]


def test_ledger_requires_login_and_company(client):
    assert client.post("/api/ledger", json=ledger_payload()).status_code == 401
    assert client.get("/api/ledger").status_code == 401

    no_company = register_user(client, "ledger_no_company", with_company=False)
    response = client.post(
        "/api/ledger", json=ledger_payload(), headers=no_company["headers"]
    )
    assert response.status_code == 400
    assert "企业资料" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 迁移：db._MIGRATIONS 通用化后 message.basis 继续有效 + company.tax_id 新增
# ---------------------------------------------------------------------------

_OLD_MESSAGE_DDL = """
CREATE TABLE message (
    id INTEGER NOT NULL,
    conversation_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL,
    content TEXT,
    citations TEXT,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(conversation_id) REFERENCES conversation (id)
)
"""

_OLD_COMPANY_DDL = """
CREATE TABLE company (
    id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    name VARCHAR(100) NOT NULL,
    short_name VARCHAR(50) NOT NULL,
    taxpayer_type VARCHAR(16) NOT NULL,
    industry VARCHAR(50),
    region VARCHAR(50),
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id)
)
"""


def test_init_db_migrates_company_tax_id_and_keeps_message_basis(monkeypatch, tmp_path):
    target_engine = db.create_db_engine(
        f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    )
    with target_engine.begin() as connection:
        connection.exec_driver_sql(_OLD_MESSAGE_DDL)
        connection.exec_driver_sql(
            "INSERT INTO message (id, conversation_id, role, content, citations, created_at) "
            "VALUES (1, 1, 'user', '小规模纳税人税率是多少？', '[]', "
            "'2026-01-01 00:00:00.000000')"
        )
        connection.exec_driver_sql(_OLD_COMPANY_DDL)
        connection.exec_driver_sql(
            "INSERT INTO company (id, user_id, name, short_name, taxpayer_type, industry, "
            "region, created_at, updated_at) VALUES (1, 1, '旧公司', '旧公司', 'small', "
            "'批发零售', '上海市', '2026-01-01 00:00:00.000000', "
            "'2026-01-01 00:00:00.000000')"
        )

    monkeypatch.setattr(db, "engine", target_engine)
    assert "tax_id" not in table_columns(target_engine, "company")
    assert "basis" not in table_columns(target_engine, "message")

    db.init_db()
    db.init_db()  # 幂等

    assert "tax_id" in table_columns(target_engine, "company")
    assert "basis" in table_columns(target_engine, "message")
    with Session(target_engine) as session:
        message = session.get(Message, 1)
        assert message is not None and message.basis == "policy"
        company = session.get(Company, 1)
        assert company is not None and company.tax_id is None



# ---------------------------------------------------------------------------
# D6-B 修复：模型分类不可信时的确定性兜底（业务招待/餐饮风险提示）
# ---------------------------------------------------------------------------


def _golf_items():
    return [{"name": "击球服务费", "amount": 2141.51, "tax_rate": "6%", "tax_amount": 128.49}]


def _category_body(client, headers, monkeypatch, raw) -> dict:
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, raw)
    response = post_recognize(client, headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_category_fallback_to_entertainment_from_item_name(client, monkeypatch):
    """模型给「其他」+ 明细含击球服务费 -> 业务招待 + 两条风险提示。"""
    setup = register_user(client, "inv_cat_other")
    body = _category_body(
        client,
        setup["headers"],
        monkeypatch,
        make_raw(category="其他", items=_golf_items()),
    )

    assert body["fields"]["category"] == "业务招待"
    assert body["field_status"]["category"]["status"] == "ok"
    doc_ids = {tip["doc_id"] for tip in body["risk_tips"]}
    assert doc_ids == {"eit-expense-deduction", "vat-input-nondeductible"}
    assert all(tip["title"] for tip in body["risk_tips"])


@pytest.mark.parametrize("model_category", ["MISSING", "乱写的分类"])
def test_category_fallback_when_model_category_missing_or_invalid(
    client, monkeypatch, model_category
):
    """模型没给分类 / 给了非法分类 -> 同样按明细兜底成业务招待。"""
    setup = register_user(client, "inv_cat_missing")
    raw = make_raw(category="其他", items=_golf_items())
    if model_category == "MISSING":
        raw.pop("category")
    else:
        raw["category"] = model_category

    body = _category_body(client, setup["headers"], monkeypatch, raw)

    assert body["fields"]["category"] == "业务招待"
    assert {tip["doc_id"] for tip in body["risk_tips"]} == {
        "eit-expense-deduction",
        "vat-input-nondeductible",
    }


def test_category_fallback_uses_seller_name(client, monkeypatch):
    """明细没有关键词时，销售方名称含「高尔夫」也应兜底为业务招待。"""
    setup = register_user(client, "inv_cat_seller")
    body = _category_body(
        client,
        setup["headers"],
        monkeypatch,
        make_raw(
            category="其他",
            seller_name="测试高尔夫俱乐部有限公司",
            items=[{"name": "服务费", "amount": 2141.51, "tax_rate": "6%", "tax_amount": 128.49}],
        ),
    )

    assert body["fields"]["category"] == "业务招待"
    assert len(body["risk_tips"]) == 2


def test_category_keeps_valid_non_other_model_category(client, monkeypatch):
    """模型给出有效非「其他」分类（餐饮）时保留，不被击球关键词覆盖。"""
    setup = register_user(client, "inv_cat_keep")
    body = _category_body(
        client,
        setup["headers"],
        monkeypatch,
        make_raw(category="餐饮", items=_golf_items()),
    )

    assert body["fields"]["category"] == "餐饮"
    assert {tip["doc_id"] for tip in body["risk_tips"]} == {
        "eit-expense-deduction",
        "vat-input-nondeductible",
    }


def test_category_fallback_office_supplies_has_no_risk_tips(client, monkeypatch):
    """其他关键词兜底：办公用品 -> 办公用品，且不产生业务招待风险提示。"""
    setup = register_user(client, "inv_cat_office")
    body = _category_body(
        client,
        setup["headers"],
        monkeypatch,
        make_raw(
            category="其他",
            items=[
                {"name": "办公用品采购", "amount": 2141.51, "tax_rate": "6%", "tax_amount": 128.49}
            ],
        ),
    )

    assert body["fields"]["category"] == "办公用品"
    assert body["risk_tips"] == []



# ---------------------------------------------------------------------------
# D25/D28：卖方/买方名称 ↔ 税号双向校验
# ---------------------------------------------------------------------------

# 另一个校验位正确的虚构税号（与 OTHER/SELLER 都不同）
THIRD_TAX_ID = "91330000MA2ABC123" + tax_id_check_digit("91330000MA2ABC123")


def _checksum_mutated(tax_id: str) -> str:
    """把 18 位税号最后一位换成另一个字母表字符（格式合法、校验位必错）。"""
    return tax_id[:-1] + ("A" if tax_id[-1] != "A" else "B")


def _recognize_body(client, monkeypatch, setup, raw):
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, raw)
    response = post_recognize(client, setup["headers"])
    assert response.status_code == 200, response.text
    return response.json()


def _add_party_history(
    client, headers, name, tax_id, *, date="2026-10-01", source="manual", invoice_number=None
):
    response = client.post(
        "/api/ledger",
        json=ledger_payload(
            direction="expense",
            date=date,
            counterparty_name=name,
            counterparty_tax_id=tax_id,
            category="办公用品",
            source=source,
            invoice_number=invoice_number,
        ),
        headers=headers,
    )
    assert response.status_code == 200, response.text


def test_party_matching_company_name_with_misread_tax_id_auto_direction(client, monkeypatch):
    setup = register_user(client, "party_self_name")
    bad_tax_id = _checksum_mutated(COMPANY_TAX_ID)
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="上海测试贸易有限公司",
            buyer_tax_id=bad_tax_id,
            seller_name="苏州测试服务有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    assert body["direction"] == "expense"  # 买方名称是本企业 -> 自动支出
    assert body["fields"]["buyer_tax_id"] == bad_tax_id  # 不静默改字段
    status = body["field_status"]["buyer_tax_id"]
    assert status["status"] == "check"
    assert status["suggestion"] == COMPANY_TAX_ID
    assert "名称是本企业" in status["reason"]
    assert "已建议改为企业资料中的税号" in status["reason"]
    # D28 §7.3：自动方向后不再出现自相矛盾的旧警告
    assert not any("都不是本企业" in warning for warning in body["warnings"])
    assert not any("无法判断收支方向" in warning for warning in body["warnings"])


def test_party_matching_seller_name_with_misread_tax_id_auto_income(client, monkeypatch):
    """D28 §7.10：卖方名称命中本企业、税号误识别 -> 自动收入（收入默认分类）。"""
    setup = register_user(client, "party_self_seller")
    bad_tax_id = _checksum_mutated(COMPANY_TAX_ID)
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="别的购买方有限公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_name="上海测试贸易有限公司",
            seller_tax_id=bad_tax_id,
            category="采购成本",
        ),
    )

    assert body["direction"] == "income"
    # D27：批发零售行业收入默认第一项
    assert body["fields"]["category"] == "商品销售收入"
    assert body["fields"]["seller_tax_id"] == bad_tax_id
    status = body["field_status"]["seller_tax_id"]
    assert status["suggestion"] == COMPANY_TAX_ID
    assert "名称是本企业" in status["reason"]


# ---------------------------------------------------------------------------
# D31-B：报销明细建议（仅启用且支出方向；不额外调用模型）
# ---------------------------------------------------------------------------


def enable_reimbursement_detail(company_id, *, group="管理费用", enabled=True):
    with Session(engine) as session:
        company = session.get(Company, company_id)
        assert company is not None
        company.reimbursement_detail_enabled = enabled
        company.default_expense_group = group
        session.add(company)
        session.commit()


def _detail_raw(**overrides):
    raw = make_raw(
        items=[
            {
                "name": "住宿服务",
                "amount": "2,141.51",
                "tax_rate": "6%",
                "tax_amount": 128.49,
            }
        ],
        seller_name="苏州酒店管理有限公司",
    )
    raw.update(overrides)
    return raw


def test_recognize_expense_detail_disabled_unchanged(client, monkeypatch):
    setup = register_user(client, "detail_disabled")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, _detail_raw())

    body = post_recognize(client, setup["headers"]).json()
    # 未启用：与今天完全一致，不新增字段/状态
    assert "expense_detail" not in body["fields"]
    assert "expense_detail" not in body["field_status"]


def test_recognize_expense_detail_suggestion_conflict_note(client, monkeypatch):
    setup = register_user(client, "detail_enabled")
    enable_reimbursement_detail(setup["company_id"], group="管理费用")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(monkeypatch, _detail_raw(category="业务招待"))

    body = post_recognize(client, setup["headers"]).json()
    assert body["fields"]["expense_detail"] == "管理费用/差旅费/住宿费"
    # 明细映射优先：业务招待 -> 差旅交通，并给出请核对说明
    assert body["fields"]["category"] == "差旅交通"
    detail_status = body["field_status"]["expense_detail"]
    assert detail_status["status"] == "check"
    assert detail_status["suggestion"] == "管理费用/差旅费/住宿费"
    assert "按报销明细归为 差旅交通" in detail_status["reason"]
    assert "原建议 业务招待" in detail_status["reason"]


def test_recognize_expense_detail_keyword_rules(client, monkeypatch):
    setup = register_user(client, "detail_keywords")
    enable_reimbursement_detail(setup["company_id"], group="管理费用")
    mock_parse(monkeypatch, make_parsed())

    cases = [
        ("网约车费", "管理费用/差旅费/交通费", "差旅交通"),
        ("话费充值", "管理费用/通讯费", "通讯网络"),
        ("宽带费", "管理费用/网络费", "通讯网络"),
        ("云服务费", "管理费用/技术服务费", "软件/信息服务采购"),
        ("办公用品", "管理费用/办公费", "办公用品"),
        ("客户礼品", "管理费用/招待费", "业务招待"),
    ]
    for index, (item_name, expected_detail, expected_category) in enumerate(cases):
        raw = _detail_raw(
            invoice_number="1234567890123456" + str(index).zfill(4),
            items=[
                {
                    "name": item_name,
                    "amount": "2,141.51",
                    "tax_rate": "6%",
                    "tax_amount": 128.49,
                }
            ],
            seller_name="苏州测试服务有限公司",
            category=expected_category,
        )
        mock_chat_json(monkeypatch, raw)
        body = post_recognize(client, setup["headers"]).json()
        assert body["fields"]["expense_detail"] == expected_detail, item_name
        assert body["fields"]["category"] == expected_category, item_name
        assert body["field_status"]["expense_detail"]["status"] == "ok", item_name


def test_recognize_expense_detail_meal_reminder(client, monkeypatch):
    setup = register_user(client, "detail_meal")
    enable_reimbursement_detail(setup["company_id"], group="管理费用")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        _detail_raw(
            items=[
                {
                    "name": "餐饮服务",
                    "amount": "2,141.51",
                    "tax_rate": "6%",
                    "tax_amount": 128.49,
                }
            ],
            seller_name="苏州测试餐饮有限公司",
            category="餐饮",
        ),
    )

    body = post_recognize(client, setup["headers"]).json()
    assert body["fields"]["expense_detail"] == "管理费用/差旅费/餐饮费"
    assert body["fields"]["category"] == "餐饮"
    detail_status = body["field_status"]["expense_detail"]
    assert detail_status["status"] == "check"
    assert "请确认是出差餐费还是业务招待" in detail_status["reason"]


def test_recognize_expense_detail_no_match_is_empty(client, monkeypatch):
    setup = register_user(client, "detail_none")
    enable_reimbursement_detail(setup["company_id"], group="管理费用")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        _detail_raw(items=[{"name": "服务费"}], seller_name="苏州测试服务有限公司"),
    )

    body = post_recognize(client, setup["headers"]).json()
    assert body["fields"]["expense_detail"] == ""
    detail_status = body["field_status"]["expense_detail"]
    assert detail_status["status"] == "ok"
    assert detail_status["suggestion"] == ""


def test_recognize_expense_detail_skipped_for_income(client, monkeypatch):
    setup = register_user(client, "detail_income")
    enable_reimbursement_detail(setup["company_id"], group="管理费用")
    mock_parse(monkeypatch, make_parsed())
    mock_chat_json(
        monkeypatch,
        _detail_raw(
            buyer_name="别的购买方有限公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_name="上海测试贸易有限公司",
            seller_tax_id=COMPANY_TAX_ID,
        ),
    )

    body = post_recognize(client, setup["headers"]).json()
    assert body["direction"] == "income"
    assert "expense_detail" not in body["fields"]
    assert "expense_detail" not in body["field_status"]


def test_expense_detail_ticket_and_group_rules():
    company_sales = SimpleNamespace(
        reimbursement_detail_enabled=True, default_expense_group="销售费用"
    )
    rail = invoice_recognize.suggest_expense_detail(
        {"items": [], "seller_name": ""},
        company_sales,
        ticket_type=invoice_recognize.TICKET_RAIL,
    )
    air = invoice_recognize.suggest_expense_detail(
        {"items": [], "seller_name": ""},
        company_sales,
        ticket_type=invoice_recognize.TICKET_AIR,
    )
    assert rail["detail"] == "销售费用/差旅费/车船费"
    assert rail["category"] == "差旅交通"
    assert air["detail"] == "销售费用/差旅费/机票费"
    assert air["category"] == "差旅交通"

    # 非法默认大类回退管理费用
    company_unknown = SimpleNamespace(
        reimbursement_detail_enabled=True, default_expense_group="未知大类"
    )
    hotel = invoice_recognize.suggest_expense_detail(
        {"items": [{"name": "住宿服务"}], "seller_name": "某酒店"},
        company_unknown,
    )
    assert hotel["detail"] == "管理费用/差旅费/住宿费"


def test_party_matching_company_tax_id_with_different_name_suggests_name(client, monkeypatch):
    setup = register_user(client, "party_self_tax")
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="别的购买方有限公司",
            buyer_tax_id=COMPANY_TAX_ID,
            seller_name="别的销售方有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    assert body["direction"] == "expense"
    status = body["field_status"]["buyer_name"]
    assert status["status"] == "check"
    assert status["suggestion"] == "上海测试贸易有限公司"
    assert status["reason"] == "名称与本企业资料不一致"
    assert body["fields"]["buyer_name"] == "别的购买方有限公司"  # 不静默改名称


def test_party_matching_company_name_normalizes_suffix_space_and_fullwidth(client, monkeypatch):
    """D28 §7.10：名称比较忽略有限公司后缀 / 空白 / 全角空格 / 标点。"""
    setup = register_user(client, "party_name_normalize")
    bad_tax_id = _checksum_mutated(COMPANY_TAX_ID)
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="上海　测试·贸易",  # 全角空格 + 间隔号，且省略「有限公司」
            buyer_tax_id=bad_tax_id,
            seller_name="苏州测试服务有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    assert body["direction"] == "expense"
    status = body["field_status"]["buyer_tax_id"]
    assert status["suggestion"] == COMPANY_TAX_ID


def test_party_matching_both_sides_company_keeps_warning_without_auto_direction(client, monkeypatch):
    setup = register_user(client, "party_both")
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="上海测试贸易有限公司",
            buyer_tax_id=COMPANY_TAX_ID,
            seller_name="上海测试贸易有限公司",
            seller_tax_id=COMPANY_TAX_ID,
        ),
    )

    assert body["direction"] is None
    assert any("购买方和销售方都是本企业" in warning for warning in body["warnings"])
    assert not any("都不是本企业" in warning for warning in body["warnings"])


def test_party_matching_both_sides_by_name_only_keeps_warning(client, monkeypatch):
    """名称两边都是本企业（税号都误识别）也算双方都是本企业，不自动选方向。"""
    setup = register_user(client, "party_both_name")
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="上海测试贸易",
            buyer_tax_id=_checksum_mutated(COMPANY_TAX_ID),
            seller_name="上海测试贸易",
            seller_tax_id=_checksum_mutated(COMPANY_TAX_ID),
        ),
    )

    assert body["direction"] is None
    assert any("购买方和销售方都是本企业" in warning for warning in body["warnings"])


def test_party_matching_history_known_tax_id_suggests_name(client, monkeypatch):
    setup = register_user(client, "party_hist_tax")
    _add_party_history(client, setup["headers"], "历史供应商有限公司", OTHER_TAX_ID)
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="新名称有限公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_name="别的销售方有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    status = body["field_status"]["buyer_name"]
    assert status["suggestion"] == "历史供应商有限公司"
    assert "该税号以前对应「历史供应商有限公司」" in status["reason"]
    assert "请核对名称" in status["reason"]


def test_party_matching_history_known_name_suggests_tax_id(client, monkeypatch):
    setup = register_user(client, "party_hist_name")
    _add_party_history(client, setup["headers"], "历史客户有限公司", OTHER_TAX_ID)
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="历史客户有限公司",
            buyer_tax_id=THIRD_TAX_ID,
            seller_name="别的销售方有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    status = body["field_status"]["buyer_tax_id"]
    assert status["suggestion"] == OTHER_TAX_ID
    assert f"该名称以前使用税号 {OTHER_TAX_ID}" in status["reason"]


def test_party_matching_history_name_with_two_tax_ids_no_suggestion(client, monkeypatch):
    setup = register_user(client, "party_hist_multi")
    _add_party_history(client, setup["headers"], "多税号客户有限公司", OTHER_TAX_ID)
    _add_party_history(
        client,
        setup["headers"],
        "多税号客户有限公司",
        SELLER_TAX_ID,
        date="2026-09-01",
    )
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="多税号客户有限公司",
            buyer_tax_id=THIRD_TAX_ID,
            seller_name="别的销售方有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    assert "suggestion" not in body["field_status"]["buyer_tax_id"]
    assert body["field_status"]["buyer_tax_id"]["status"] == "ok"


def test_party_matching_same_normalized_value_is_not_suggested(client, monkeypatch):
    """D28 §7.4：识别值与历史值规范化后相同就不再给同值建议。"""
    setup = register_user(client, "party_same_value")
    _add_party_history(client, setup["headers"], "历史客户有限公司", OTHER_TAX_ID)
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="历史 客户·有限公司",  # 规范化后与历史名称相同
            buyer_tax_id=OTHER_TAX_ID,  # 与历史税号相同
            seller_name="别的销售方有限公司",
            seller_tax_id=SELLER_TAX_ID,
        ),
    )

    assert "suggestion" not in body["field_status"]["buyer_name"]
    assert "suggestion" not in body["field_status"]["buyer_tax_id"]


def test_recognize_tax_id_checksum_note(client, monkeypatch):
    setup = register_user(client, "party_checksum")
    bad_seller_tax_id = _checksum_mutated(SELLER_TAX_ID)
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(
            buyer_name="别的购买方有限公司",
            buyer_tax_id=OTHER_TAX_ID,
            seller_name="苏州测试服务有限公司",
            seller_tax_id=bad_seller_tax_id,
        ),
    )
    status = body["field_status"]["seller_tax_id"]
    assert status["status"] == "check"
    assert "校验位" in status["reason"]
    assert "可能有一位识别错了" in status["reason"]


@pytest.mark.parametrize(
    ("invoice_number", "invoice_type", "expected"),
    [
        ("12345678901234567890", "数电发票（普通发票）", None),
        # D28 §7.2：没有「数电」字样但确属数电票的标签，20 位必须接受
        ("12345678901234567890", "电子发票（普通发票）", None),
        ("12345678", "增值税普通发票", None),
        ("12345678", "电子发票（普通发票）", None),
        ("12345678", "数电发票（普通发票）", "20 位"),
        ("12345678", "", "20 位"),  # 未知类型优先 20 位
        ("1234567890123456789", "数电发票（普通发票）", "20 位"),
        ("1234567890123456789", "增值税普通发票", "8 位"),
        ("1234567890123456789X", "数电发票（普通发票）", "非数字"),
        # 全角数字不算 ASCII 数字（与前端徽标一致）
        ("１２３４５６７８９０１２３４５６７８９０", "数电发票（普通发票）", "非数字"),
    ],
)
def test_invoice_number_rule_table(invoice_number, invoice_type, expected):
    reason = invoice_recognize.invoice_number_reason(invoice_number, invoice_type)
    if expected is None:
        assert reason is None
    else:
        assert reason is not None and expected in reason


def test_legacy_8_digit_invoice_number_is_not_flagged(client, monkeypatch):
    setup = register_user(client, "party_legacy_number")
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(invoice_type="增值税普通发票", invoice_number="12345678"),
    )
    assert body["field_status"]["invoice_number"]["status"] == "ok"


def test_ambiguous_invoice_type_accepts_20_digits(client, monkeypatch):
    """D28 §7.2：「电子发票（普通发票）」标签 + 20 位数电号码不误报 8 位。"""
    setup = register_user(client, "party_ambiguous_type")
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(invoice_type="电子发票（普通发票）", invoice_number=INVOICE_NUMBER),
    )
    assert body["field_status"]["invoice_number"]["status"] == "ok"


def test_fullwidth_digit_invoice_number_is_flagged_ascii_only(client, monkeypatch):
    setup = register_user(client, "party_fullwidth_number")
    body = _recognize_body(
        client,
        monkeypatch,
        setup,
        make_raw(invoice_number="１２３４５６７８９０１２３４５６７８９０"),
    )
    status = body["field_status"]["invoice_number"]
    assert status["status"] == "check"
    assert "非数字" in status["reason"]


def test_manual_ledger_entry_with_bad_checksum_is_accepted(client):
    """D25 §1：校验位只是识别提示，不拦手动记账 / 入账。"""
    setup = register_user(client, "ledger_bad_checksum", tax_id=None)
    response = client.post(
        "/api/ledger",
        json=ledger_payload(
            counterparty_tax_id=_checksum_mutated(OTHER_TAX_ID),
            source="manual",
            invoice_number="12345678",
        ),
        headers=setup["headers"],
    )
    assert response.status_code == 200, response.text

