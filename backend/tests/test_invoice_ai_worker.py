"""D32-2b 后台 AI 补全 worker 测试。

全部使用虚构二维码/发票数据；LLM 一律 mock，不访问网络。
"""

from __future__ import annotations

import asyncio
import io
import logging

import pytest
import qrcode
from PIL import Image
from sqlmodel import Session

from app.config import settings
from app.db import engine
from app.models import LedgerEntry, utcnow
from app.services import invoice_ai_worker, invoice_recognize, llm
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"
COMPANY_TAX_ID = "91310000MA1FL0QH89"
SELLER_TAX_ID = "91320500MA3R8ABC7N"
BUYER_TAX_ID = "91320500MA3R8ABC7N"

DIGITAL_NUMBER = "26000000000000000001"
AI_NUMBER = "26000000000000000002"
OLD_CODE = "123456789012"
OLD_NUMBER = "12345678"
OLD_AI_NUMBER = "87654321"

DIGITAL_QR = (
    f"01,32,,{DIGITAL_NUMBER},100.00,20260115,01234567890123456789,ABC"
)
OLD_QR = f"01,04,{OLD_CODE},{OLD_NUMBER},88.50,20260115,12345678901234567890,XYZ"


def qr_png(text: str, *, box_size: int = 10) -> bytes:
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=4,
    )
    qr.add_data(text)
    qr.make(fit=True)
    code = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    canvas = Image.new("RGB", (code.width + 160, code.height + 160), "white")
    canvas.paste(code, (80, 80))
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()


def white_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def uploads_dir(monkeypatch, tmp_path):
    directory = tmp_path / "uploads"
    monkeypatch.setattr(invoice_recognize, "UPLOADS_DIR", directory)
    return directory


def register_user(client, username: str = "worker_user") -> dict[str, str]:
    response = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "password": PASSWORD,
            "agree": True,
            "terms_version": LEGAL_VERSION,
        },
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json={
            "name": "上海测试贸易有限公司",
            "short_name": "测试贸易",
            "taxpayer_type": "small",
            "industry": "批发零售",
            "region": "上海市",
            "tax_id": COMPANY_TAX_ID,
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def upload(client, headers, *, data: bytes, filename: str = "invoice.png") -> dict:
    response = client.post(
        "/api/invoices/upload",
        files={"file": (filename, data, "image/png")},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["entry"]


def ai_raw(**overrides) -> dict:
    raw = {
        "invoice_number": AI_NUMBER,
        "invoice_type": "数电发票（普通发票）",
        "date": "2026-02-20",
        "seller_name": "苏州测试服务有限公司",
        "seller_tax_id": SELLER_TAX_ID,
        "buyer_name": "上海测试贸易有限公司",
        "buyer_tax_id": COMPANY_TAX_ID,
        "items": [
            {"name": "咨询服务费", "amount": "100.00", "tax_rate": "6%", "tax_amount": "6.00"}
        ],
        "amount": "100.00",
        "tax_amount": "6.00",
        "total": "106.00",
        "total_in_words": "壹佰零陆元整",
        "category": "咨询服务",
    }
    raw.update(overrides)
    return raw


def mock_ai(monkeypatch, raw: dict | None = None, *, error: Exception | None = None):
    async def fake_chat_json(messages, **kwargs):
        if error is not None:
            raise error
        return raw

    monkeypatch.setattr(llm, "chat_json", fake_chat_json)
    return fake_chat_json


def run_once(limit: int = 20) -> int:
    return asyncio.run(invoice_ai_worker.process_pending_once(limit))


def stored_entry(entry_id: int) -> LedgerEntry | None:
    with Session(engine) as session:
        return session.get(LedgerEntry, entry_id)


# ---------------------------------------------------------------------------
# 二维码字段锁定 + 金额拆分
# ---------------------------------------------------------------------------


def test_digital_qr_keeps_number_date_total_and_applies_ai_fields(client, monkeypatch):
    headers = register_user(client, "worker_digital")
    entry = upload(client, headers, data=qr_png(DIGITAL_QR))
    mock_ai(monkeypatch, ai_raw())

    processed = run_once()

    assert processed == 1
    saved = stored_entry(entry["id"])
    assert saved is not None
    # 二维码字段一个都不改
    assert saved.invoice_number == DIGITAL_NUMBER
    assert saved.date.isoformat() == "2026-01-15"
    assert float(saved.total) == pytest.approx(100.00)
    # 税额/税率/金额由 AI 补全，且维持 金额 + 税额 = 价税合计
    assert float(saved.tax_amount) == pytest.approx(6.00)
    assert float(saved.tax_rate) == pytest.approx(0.06)
    assert float(saved.amount) == pytest.approx(94.00)
    assert float(saved.amount) + float(saved.tax_amount) == pytest.approx(float(saved.total))
    # 对方单位/分类/摘要/科目
    assert saved.direction == "expense"
    assert saved.counterparty_name == "苏州测试服务有限公司"
    assert saved.counterparty_tax_id == SELLER_TAX_ID
    assert saved.item_summary == "咨询服务费"
    assert saved.category == "咨询服务"
    assert saved.subject == "管理费用"
    assert saved.needs_review is True
    assert saved.ai_status == "done"
    assert saved.review_notes.startswith("二维码已读取：发票号码、开票日期、价税合计/金额")
    assert "AI 识别的价税合计与二维码不一致，已以二维码为准，请核对税额" in saved.review_notes


def test_same_qr_number_is_not_reported_as_self_duplicate(client, monkeypatch):
    headers = register_user(client, "worker_self_duplicate")
    entry = upload(client, headers, data=qr_png(DIGITAL_QR))
    mock_ai(
        monkeypatch,
        ai_raw(
            invoice_number=DIGITAL_NUMBER,
            date="2026-01-15",
            amount="100.00",
            tax_amount="0.00",
            total="100.00",
            items=[
                {
                    "name": "咨询服务费",
                    "amount": "100.00",
                    "tax_rate": "0%",
                    "tax_amount": "0.00",
                }
            ],
        ),
    )

    assert run_once() == 1

    saved = stored_entry(entry["id"])
    assert saved is not None
    # 识别流程查到的「重复」就是这条账目自己，不能写进待核对说明
    assert "这张发票已入账" not in saved.review_notes
    assert saved.ai_status == "done"
    assert saved.ai_attempts == 0


def test_old_style_qr_keeps_amount_and_recomputes_total(client, monkeypatch):
    headers = register_user(client, "worker_old")
    entry = upload(client, headers, data=qr_png(OLD_QR))
    mock_ai(
        monkeypatch,
        ai_raw(
            invoice_number=OLD_AI_NUMBER,
            invoice_type="增值税普通发票",
            date="2026-03-01",
            items=[
                {
                    "name": "办公用品",
                    "amount": "80.00",
                    "tax_rate": "10%",
                    "tax_amount": "8.00",
                }
            ],
            amount="80.00",
            tax_amount="8.00",
            total="88.00",
            category="办公用品",
        ),
    )

    assert run_once() == 1

    saved = stored_entry(entry["id"])
    assert saved is not None
    assert saved.invoice_number == OLD_NUMBER
    assert saved.date.isoformat() == "2026-01-15"
    # 二维码的「金额」固定，价税合计 = 金额 + AI 税额
    assert float(saved.amount) == pytest.approx(88.50)
    assert float(saved.tax_amount) == pytest.approx(8.00)
    assert float(saved.total) == pytest.approx(96.50)
    assert float(saved.tax_rate) == pytest.approx(0.10)
    assert "AI 识别的价税合计与二维码不一致" in saved.review_notes
    assert saved.ai_status == "done"


def test_no_qr_takes_all_fields_from_ai(client, monkeypatch):
    headers = register_user(client, "worker_no_qr")
    entry = upload(client, headers, data=white_png())
    mock_ai(
        monkeypatch,
        ai_raw(
            seller_name="",
            date="2026-03-05",
            items=[
                {
                    "name": "打印纸",
                    "amount": "47.17",
                    "tax_rate": "6%",
                    "tax_amount": "2.83",
                }
            ],
            amount="47.17",
            tax_amount="2.83",
            total="50.00",
            category="办公用品",
        ),
    )

    assert run_once() == 1

    saved = stored_entry(entry["id"])
    assert saved is not None
    assert saved.invoice_number == AI_NUMBER
    assert saved.date.isoformat() == "2026-03-05"
    assert float(saved.amount) == pytest.approx(47.17)
    assert float(saved.tax_amount) == pytest.approx(2.83)
    assert float(saved.total) == pytest.approx(50.00)
    assert float(saved.tax_rate) == pytest.approx(0.06)
    assert saved.item_summary == "打印纸"
    assert saved.category == "办公用品"
    assert saved.review_notes.startswith("未识别到二维码，全部字段由 AI 识别")
    # field_status 的中文字段名映射（前端 FIELD_LABELS 口径）
    assert "销售方：未识别到销售方名称，请核对" in saved.review_notes
    assert saved.needs_review is True
    assert saved.ai_status == "done"


def test_ai_income_uses_buyer_as_counterparty(client, monkeypatch):
    headers = register_user(client, "worker_income")
    entry = upload(client, headers, data=white_png())
    # 识别流程按税号判断方向：本企业出现在销售方 = 收入（buyer 是对方客户）。
    mock_ai(
        monkeypatch,
        ai_raw(
            seller_name="上海测试贸易有限公司",
            seller_tax_id=COMPANY_TAX_ID,
            buyer_name="杭州虚构客户有限公司",
            buyer_tax_id=BUYER_TAX_ID,
            category="办公用品",
        ),
    )

    assert run_once() == 1

    saved = stored_entry(entry["id"])
    assert saved is not None
    assert saved.direction == "income"
    # 收入取购买方作为对方单位（与前端 buildConfirmPayload 一致）
    assert saved.counterparty_name == "杭州虚构客户有限公司"
    assert saved.counterparty_tax_id == BUYER_TAX_ID
    # 收入分类由识别流程按企业行业给出，不沿用支出分类
    assert saved.category == "商品销售收入"
    assert saved.expense_detail == ""
    assert saved.ai_status == "done"


def test_ai_direction_unknown_keeps_expense_and_adds_note(client, monkeypatch):
    headers = register_user(client, "worker_unknown")
    entry = upload(client, headers, data=white_png())
    mock_ai(
        monkeypatch,
        ai_raw(
            seller_name="外部虚构公司",
            seller_tax_id="91320500MA3R8ABC7N",
            buyer_name="另一家虚构公司",
            buyer_tax_id="91320500MA3R8ABC7X",
        ),
    )

    assert run_once() == 1

    saved = stored_entry(entry["id"])
    assert saved is not None
    assert saved.direction == "expense"
    assert "无法判断收支方向，请核对" in saved.review_notes


# ---------------------------------------------------------------------------
# 并发编辑 / 删除
# ---------------------------------------------------------------------------


def test_manual_edit_during_ai_does_not_get_overwritten(client, monkeypatch):
    headers = register_user(client, "worker_edited")
    entry = upload(client, headers, data=qr_png(DIGITAL_QR))
    entry_id = entry["id"]

    async def edit_then_return(messages, **kwargs):
        with Session(engine) as session:
            current = session.get(LedgerEntry, entry_id)
            assert current is not None
            # 模拟用户在 AI 分析期间通过 PUT /api/ledger/{id} 保存
            current.counterparty_name = "用户手动填写"
            current.category = "办公用品"
            current.amount = 10
            current.tax_amount = 0
            current.total = 10
            current.updated_at = utcnow()
            session.add(current)
            session.commit()
        return ai_raw()

    monkeypatch.setattr(llm, "chat_json", edit_then_return)

    assert run_once() == 1

    saved = stored_entry(entry_id)
    assert saved is not None
    # AI 结果完全未覆盖手动修改
    assert saved.counterparty_name == "用户手动填写"
    assert saved.category == "办公用品"
    assert float(saved.total) == pytest.approx(10.00)
    assert saved.invoice_number == DIGITAL_NUMBER
    assert saved.ai_status == "done"
    assert "AI 分析期间账目已被手动修改，AI 结果未覆盖" in saved.review_notes


def test_entry_deleted_during_ai_is_noop(client, monkeypatch):
    headers = register_user(client, "worker_deleted")
    entry = upload(client, headers, data=qr_png(DIGITAL_QR))
    entry_id = entry["id"]

    async def delete_then_return(messages, **kwargs):
        with Session(engine) as session:
            current = session.get(LedgerEntry, entry_id)
            assert current is not None
            session.delete(current)
            session.commit()
        return ai_raw()

    monkeypatch.setattr(llm, "chat_json", delete_then_return)

    assert run_once() == 1
    assert stored_entry(entry_id) is None


def test_ai_number_matching_another_entry_keeps_row_and_adds_note(client, monkeypatch):
    headers = register_user(client, "worker_duplicate")
    existing = client.post(
        "/api/ledger",
        json={
            "direction": "expense",
            "date": "2026-02-10",
            "category": "办公用品",
            "amount": 120,
            "total": 120,
            "invoice_number": AI_NUMBER,
        },
        headers=headers,
    )
    assert existing.status_code == 200, existing.text

    entry = upload(client, headers, data=white_png())
    mock_ai(monkeypatch, ai_raw())

    assert run_once() == 1

    saved = stored_entry(entry["id"])
    assert saved is not None
    # 保留这条账目，但不写重复发票号（同公司发票号唯一），由用户核对
    assert saved.ai_status == "done"
    assert saved.invoice_number is None
    assert "可能与已入账发票重复（2026-02-10，120.00 元），请核对" in saved.review_notes
    assert saved.needs_review is True
    # 原账目不受影响
    original = stored_entry(existing.json()["id"])
    assert original is not None
    assert original.invoice_number == AI_NUMBER


# ---------------------------------------------------------------------------
# 失败重试与上线重置
# ---------------------------------------------------------------------------


def test_llm_error_marks_failed_then_retries(client, monkeypatch):
    headers = register_user(client, "worker_retry")
    entry = upload(client, headers, data=qr_png(DIGITAL_QR))
    entry_id = entry["id"]
    mock_ai(monkeypatch, error=llm.LLMError("虚构的模型故障"))

    assert run_once() == 1
    failed = stored_entry(entry_id)
    assert failed is not None
    assert failed.ai_status == "failed"
    assert failed.ai_attempts == 1

    # failed 且 attempts < 3 的账目会被下一轮继续重试
    mock_ai(monkeypatch, ai_raw())
    assert run_once() == 1
    retried = stored_entry(entry_id)
    assert retried is not None
    assert retried.ai_status == "done"
    assert retried.ai_attempts == 1
    assert float(retried.tax_amount) == pytest.approx(6.00)


def test_three_failures_switch_to_manual_review(client, monkeypatch, caplog):
    headers = register_user(client, "worker_three_failures")
    entry = upload(client, headers, data=qr_png(DIGITAL_QR))
    entry_id = entry["id"]
    mock_ai(monkeypatch, error=llm.LLMError("虚构的模型故障"))

    caplog.set_level(logging.INFO)
    for _ in range(3):
        assert run_once() == 1

    saved = stored_entry(entry_id)
    assert saved is not None
    assert saved.ai_status == "failed"
    assert saved.ai_attempts == 3
    assert saved.needs_review is True
    assert saved.review_notes == "AI 分析失败，请手动补全"

    # 达到上限后不再被选中
    assert run_once() == 0

    # 日志只允许 entry_id 与异常类型，不得出现发票号码/名称/金额
    joined = " ".join(record.getMessage() for record in caplog.records)
    assert "AI 补全失败 entry_id=" in joined
    assert "LLMError" in joined
    assert DIGITAL_NUMBER not in joined
    assert "苏州测试服务有限公司" not in joined
    assert "100.00" not in joined


def test_start_resets_stuck_running_entries(client, monkeypatch):
    headers = register_user(client, "worker_reset")
    entry = upload(client, headers, data=qr_png(DIGITAL_QR))
    with Session(engine) as session:
        stored = session.get(LedgerEntry, entry["id"])
        assert stored is not None
        stored.ai_status = "running"
        session.add(stored)
        session.commit()

    # 测试环境 AI_WORKER_ENABLED=false：start() 只做重置，不创建后台任务
    assert settings.ai_worker_enabled is False
    task = asyncio.run(invoice_ai_worker.start())

    assert task is None
    reset = stored_entry(entry["id"])
    assert reset is not None
    assert reset.ai_status == "pending"


# ---------------------------------------------------------------------------
# AI 状态轮询 / 报表口径
# ---------------------------------------------------------------------------


def test_ai_status_endpoint_only_returns_own_company_entries(client):
    headers_a = register_user(client, "worker_status_a")
    headers_b = register_user(client, "worker_status_b")
    own = upload(client, headers_a, data=qr_png(DIGITAL_QR))
    other = upload(client, headers_b, data=white_png())
    hidden = upload(client, headers_a, data=white_png())

    response = client.get(
        f"/api/ledger/ai-status?ids={own['id']},{other['id']},999999",
        headers=headers_a,
    )

    assert response.status_code == 200, response.text
    assert response.json() == [{"id": own["id"], "ai_status": "pending"}]

    # 公司 B 看不到公司 A 的账目；未知 id 直接省略
    response_b = client.get(
        f"/api/ledger/ai-status?ids={own['id']},{hidden['id']}",
        headers=headers_b,
    )
    assert response_b.status_code == 200, response_b.text
    assert response_b.json() == []


def test_ai_status_endpoint_rejects_more_than_50_ids(client):
    headers = register_user(client, "worker_status_limit")
    ids = ",".join(str(index) for index in range(1, 52))

    response = client.get(f"/api/ledger/ai-status?ids={ids}", headers=headers)

    assert response.status_code == 422
    assert response.json()["detail"] == "一次最多查询 50 个账目"


def test_report_and_breakdown_include_pending_entries(client):
    headers = register_user(client, "worker_report")
    from datetime import date as DateOnly

    today = DateOnly.today()
    qr_text = (
        f"01,32,,{DIGITAL_NUMBER},100.00,{today.strftime('%Y%m%d')},"
        "01234567890123456789,ABC"
    )
    entry = upload(client, headers, data=qr_png(qr_text))
    assert entry["ai_status"] == "pending"

    monthly = client.get("/api/report/monthly", headers=headers)
    assert monthly.status_code == 200, monthly.text
    current_month = monthly.json()["months"][-1]
    assert current_month["count"] == 1
    assert current_month["expense"] == pytest.approx(100.00)

    breakdown = client.get(
        "/api/report/breakdown",
        params={
            "direction": "expense",
            "dimension": "category",
            "start": today.isoformat(),
            "end": today.isoformat(),
        },
        headers=headers,
    )
    assert breakdown.status_code == 200, breakdown.text
    assert breakdown.json()["count"] == 1
    assert breakdown.json()["total"] == pytest.approx(100.00)

    ledger = client.get("/api/ledger", headers=headers)
    assert ledger.json()["totals"]["count"] == 1

def test_review_notes_skip_qr_field_checks_and_dedupe_direction():
    """二维码字段的 AI「请核对」不出现；「收支方向」提示只保留一条。"""
    from types import SimpleNamespace

    from app.services import invoice_ai_worker, invoice_recognize

    entry = SimpleNamespace(id=1, qr_fields="invoice_number,date,total")
    result = invoice_recognize.RecognitionResult(
        fields={},
        field_status={
            "invoice_number": {"status": "check", "reason": "号码应为 8 位数字，请核对"},
            "seller_name": {"status": "check", "reason": "名称与税号不一致"},
        },
        direction=None,
        warnings=["企业资料还没有填写统一社会信用代码，无法判断收支方向，请到「企业设置」补充"],
    )
    notes = invoice_ai_worker._review_notes_for(entry, result, ["无法判断收支方向，请核对"])
    assert "8 位数字" not in notes
    assert "销售方：名称与税号不一致" in notes
    assert notes.count("收支方向") == 1
