"""D13 FIX-3：铁路/航空电子客票识别测试（全部为虚构数据，不使用真实车票/身份证号）。

用 reportlab 生成带中文文字层的 PDF，走真实解析层；只 mock 视觉模型输出。
"""

from __future__ import annotations

import io

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from app.services.legal import LEGAL_VERSION
from app.services import invoice_recognize, llm

PASSWORD = "password123"
# 虚构合成税号，校验位按 GB 32100-2015 计算（不会被识别流程标「校验位不对」）
COMPANY_TAX_ID = "91310000MA1FL0QH89"
SELLER_TAX_ID = "91320500MA3R8ABC7N"
INVOICE_NUMBER = "12345678901234567890"
PASSENGER_NAME = "测试旅客"
PASSENGER_ID = "TEST-PASSENGER-ID-0001"

RAIL_LABEL = "电子发票（铁路电子客票）"
AIR_LABEL = "电子发票（航空运输电子客票行程单）"

try:  # reportlab 内置 CID 字体，不依赖系统字体；重复注册会告警，只注册一次
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
except Exception:  # pragma: no cover - reportlab 版本差异
    pass


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _uploads_tmp(monkeypatch, tmp_path):
    """识别接口会保存原文件，测试写到 tmp_path。"""
    monkeypatch.setattr(invoice_recognize, "UPLOADS_DIR", tmp_path / "uploads")


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("测试不应调用真实 LLM")

    monkeypatch.setattr(llm, "chat_json", forbidden)


def register_company(client, username: str, *, taxpayer_type: str = "general") -> dict:
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json={
            "name": "上海测试贸易有限公司",
            "short_name": "测试贸易",
            "taxpayer_type": taxpayer_type,
            "industry": "批发零售",
            "region": "上海市",
            "tax_id": COMPANY_TAX_ID,
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def mock_model(monkeypatch, raw: dict):
    calls = []

    async def fake_chat_json(messages, **kwargs):
        calls.append({"messages": messages, "kwargs": kwargs})
        return raw

    monkeypatch.setattr(llm, "chat_json", fake_chat_json)
    return calls


def make_pdf(lines: list[str]) -> bytes:
    buffer = io.BytesIO()
    document = canvas.Canvas(buffer, pagesize=A4)
    document.setFont("STSong-Light", 12)
    y = 760
    for line in lines:
        document.drawString(72, y, line)
        y -= 24
    document.save()
    return buffer.getvalue()


def post_recognize(client, headers, data: bytes, filename: str):
    return client.post(
        "/api/invoices/recognize",
        files={"file": (filename, data, "application/pdf")},
        headers=headers,
    )


def base_model_fields(**overrides) -> dict:
    raw = {
        "invoice_number": INVOICE_NUMBER,
        "invoice_type": "数电发票（普通发票）",
        "date": "2026-10-17",
        "seller_name": "",
        "seller_tax_id": "",
        "buyer_name": "上海测试贸易有限公司",
        "buyer_tax_id": COMPANY_TAX_ID,
        "items": [
            {"name": "运输服务", "amount": "18.87", "tax_rate": "6%", "tax_amount": "1.13"}
        ],
        "amount": "18.87",
        "tax_amount": "1.13",
        "total": "20.00",
        "total_in_words": "",
        "category": "差旅交通",
    }
    raw.update(overrides)
    return raw


# ---------------------------------------------------------------------------
# FIX-1 / FIX-3：铁路电子客票
# ---------------------------------------------------------------------------


def test_rail_ticket_ignores_model_tax_and_uses_9_percent(client, monkeypatch):
    headers = register_company(client, "ticket_rail")
    pdf = make_pdf(
        [
            RAIL_LABEL,
            f"发票号码 {INVOICE_NUMBER}",
            "开票日期 2026年10月17日",
            "购买方名称 上海测试贸易有限公司",
            f"购买方统一社会信用代码 {COMPANY_TAX_ID}",
            "票价 ¥20.00",
            "甲站—乙站",
            f"旅客姓名 {PASSENGER_NAME}",
            f"旅客身份证件号码 {PASSENGER_ID}",
        ]
    )
    mock_model(monkeypatch, base_model_fields(invoice_type=RAIL_LABEL))

    response = post_recognize(client, headers, pdf, "rail_ticket.pdf")

    assert response.status_code == 200, response.text
    body = response.json()
    fields = body["fields"]

    # 确定性 9% 拆分，忽略模型编造的 6% / 1.13 / 18.87
    assert fields["total"] == pytest.approx(20.00)
    assert fields["tax_amount"] == pytest.approx(1.65)
    assert fields["amount"] == pytest.approx(18.35)
    assert fields["tax_rate"] == pytest.approx(0.09)
    assert fields["items"][0]["tax_rate"] == pytest.approx(0.09)
    assert fields["items"][0]["tax_amount"] == pytest.approx(1.65)
    # 销售方固定标签 + 空税号，且不标请核对
    assert fields["seller_name"] == "铁路运输企业（12306）"
    assert fields["seller_tax_id"] == ""
    assert fields["category"] == "差旅交通"
    # 商品名带路线
    assert "铁路旅客运输服务" in fields["items"][0]["name"]
    assert "甲站" in fields["items"][0]["name"] and "乙站" in fields["items"][0]["name"]

    status = body["field_status"]
    assert status["seller_name"]["status"] == "ok"
    assert status["seller_tax_id"]["status"] == "ok"
    assert status["total_in_words"]["status"] == "ok"
    assert status["tax_amount"]["status"] == "ok"

    assert any("铁路电子客票票面不列税额" in warning for warning in body["warnings"])
    tids = {tip["doc_id"] for tip in body["risk_tips"]}
    assert "vat-passenger-transport" in tids
    passenger_tip = next(
        tip for tip in body["risk_tips"] if tip["doc_id"] == "vat-passenger-transport"
    )
    assert passenger_tip["title"]
    assert "本单位员工因公出差" in passenger_tip["tip"]

    # 绝不把旅客姓名/证件号带出到响应（含 fields / warnings / risk_tips）
    assert PASSENGER_NAME not in response.text
    assert PASSENGER_ID not in response.text


# ---------------------------------------------------------------------------
# FIX-1 / FIX-3：航空运输电子客票行程单
# ---------------------------------------------------------------------------


def test_air_itinerary_keeps_printed_rate_and_tax(client, monkeypatch):
    headers = register_company(client, "ticket_air")
    pdf = make_pdf(
        [
            AIR_LABEL,
            f"发票号码 {INVOICE_NUMBER}",
            "开票日期 2026年10月17日",
            "购买方名称 上海测试贸易有限公司",
            f"购买方统一社会信用代码 {COMPANY_TAX_ID}",
            "销售方名称 测试航空公司有限公司",
            f"销售方纳税人识别号 {SELLER_TAX_ID}",
            "票价 700.00",
            "增值税税率 9%",
            "增值税税额 63.00",
            "民航发展基金 50.00",
            "价税合计 763.00",
        ]
    )
    # 模型故意给 6%，应以票面 9% / 63.00 为准
    mock_model(
        monkeypatch,
        base_model_fields(
            invoice_type=AIR_LABEL,
            seller_name="测试航空公司有限公司",
            seller_tax_id=SELLER_TAX_ID,
            amount="700.00",
            tax_amount="63.00",
            total="763.00",
            items=[
                {
                    "name": "机票",
                    "amount": "700.00",
                    "tax_rate": "6%",
                    "tax_amount": "63.00",
                }
            ],
        ),
    )

    response = post_recognize(client, headers, pdf, "air_itinerary.pdf")

    assert response.status_code == 200, response.text
    fields = response.json()["fields"]
    assert fields["tax_amount"] == pytest.approx(63.00)
    assert fields["amount"] == pytest.approx(700.00)
    assert fields["total"] == pytest.approx(763.00)
    assert fields["tax_rate"] == pytest.approx(0.09)
    assert fields["items"][0]["tax_rate"] == pytest.approx(0.09)
    assert fields["items"][0]["tax_amount"] == pytest.approx(63.00)
    assert fields["category"] == "差旅交通"
    # 民航发展基金不进入不含税金额/税额
    assert fields["amount"] == pytest.approx(700.00)
    assert fields["tax_amount"] == pytest.approx(63.00)
    assert 50.0 not in (fields["amount"], fields["tax_amount"])


def test_air_itinerary_missing_rate_and_tax_is_marked_check(client, monkeypatch):
    headers = register_company(client, "ticket_air_missing")
    pdf = make_pdf(
        [
            AIR_LABEL,
            f"发票号码 {INVOICE_NUMBER}",
            "开票日期 2026年10月17日",
            "购买方名称 上海测试贸易有限公司",
            f"购买方统一社会信用代码 {COMPANY_TAX_ID}",
            "票价 700.00",
            "民航发展基金 50.00",
        ]
    )
    mock_model(
        monkeypatch,
        base_model_fields(
            invoice_type=AIR_LABEL,
            amount="700.00",
            total="700.00",
            tax_amount=None,
            items=[{"name": "机票", "amount": "700.00", "tax_rate": None, "tax_amount": None}],
        ),
    )

    response = post_recognize(client, headers, pdf, "air_itinerary_missing.pdf")

    assert response.status_code == 200, response.text
    status = response.json()["field_status"]
    assert status["tax_amount"]["status"] == "check"
    assert status["tax_rate"]["status"] == "check"


# ---------------------------------------------------------------------------
# FIX-1：普通 PDF 文字层无税率时，模型给出的税率要标核对
# ---------------------------------------------------------------------------


def test_pdf_without_rate_text_marks_model_tax_as_check(client, monkeypatch):
    headers = register_company(client, "ticket_guard")
    pdf = make_pdf(
        [
            "数电发票（普通发票）",
            f"发票号码 {INVOICE_NUMBER}",
            "开票日期 2026年10月17日",
            "购买方名称 上海测试贸易有限公司",
            f"购买方统一社会信用代码 {COMPANY_TAX_ID}",
            "销售方名称 苏州测试服务有限公司",
            f"销售方纳税人识别号 {SELLER_TAX_ID}",
            "服务费 2141.51",
            "价税合计 2270.00",
        ]
    )
    mock_model(
        monkeypatch,
        base_model_fields(
            seller_name="苏州测试服务有限公司",
            seller_tax_id=SELLER_TAX_ID,
            items=[{"name": "服务费", "amount": "2141.51", "tax_rate": "6%", "tax_amount": "128.49"}],
            amount="2141.51",
            tax_amount="128.49",
            total="2270.00",
            total_in_words="贰仟贰佰柒拾元整",
            category="办公用品",
        ),
    )

    response = post_recognize(client, headers, pdf, "normal_invoice.pdf")

    assert response.status_code == 200, response.text
    status = response.json()["field_status"]
    assert status["tax_amount"]["status"] == "check"
    assert "票面未显示税率" in status["tax_amount"]["reason"]
    assert status["tax_rate"]["status"] == "check"
