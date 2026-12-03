"""D32-2a 二维码优先上传接口测试。

全部使用虚构二维码字符串与现场生成的图片；不访问网络、不调用 LLM。
"""

from __future__ import annotations

import io
from datetime import date as DateOnly
from decimal import Decimal

import pytest
import qrcode
from PIL import Image
from sqlmodel import Session, SQLModel

from app import db
from app.db import engine
from app.models import LedgerEntry
from app.services import invoice_recognize, llm
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"
COMPANY_TAX_ID = "91310000MA1FL0QH89"

# 虚构数据：20 位数电票号码、12 位旧版发票代码 + 8 位号码；日期 2026-01-15。
DIGITAL_NUMBER = "26000000000000000001"
DIGITAL_TEXT = (
    f"01,32,,{DIGITAL_NUMBER},100.00,20260115,01234567890123456789,ABC"
)
OLD_CODE = "123456789012"
OLD_NUMBER = "12345678"
OLD_TEXT = f"01,04,{OLD_CODE},{OLD_NUMBER},88.50,20260115,12345678901234567890,XYZ"


def qr_png(text: str, *, box_size: int = 10) -> bytes:
    """把二维码贴到白色画布上，模拟整张发票图片（PNG）。"""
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
    """上传目录改到 tmp_path，绝不写 backend/data/uploads。"""
    directory = tmp_path / "uploads"
    monkeypatch.setattr(invoice_recognize, "UPLOADS_DIR", directory)
    return directory


@pytest.fixture(autouse=True)
def forbidden_llm(monkeypatch):
    """二维码优先上传不应调用 LLM；一旦调用即失败。"""
    calls: list[object] = []

    async def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("二维码优先上传不应调用 LLM")

    monkeypatch.setattr(llm, "chat_json", forbidden)
    return calls


def register_user(client, username: str = "qr_user") -> dict[str, str]:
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


def post_upload(client, headers, *, data: bytes, filename: str = "invoice.png"):
    return client.post(
        "/api/invoices/upload",
        files={"file": (filename, data, "image/png")},
        headers=headers,
    )


# ---------------------------------------------------------------------------
# 二维码入账
# ---------------------------------------------------------------------------


def test_upload_digital_qr_creates_pending_entry(client, forbidden_llm):
    headers = register_user(client)

    response = post_upload(client, headers, data=qr_png(DIGITAL_TEXT))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["qr_found"] is True
    assert body["qr_fields"] == ["invoice_number", "date", "total"]
    assert body["message"] == (
        "已读取发票二维码并入账，AI 正在后台补全其余信息，可以直接上传下一张"
    )

    entry = body["entry"]
    assert entry["ai_status"] == "pending"
    assert entry["qr_fields"] == ["invoice_number", "date", "total"]
    assert entry["needs_review"] is True
    assert entry["review_notes"] == "AI 分析中"
    assert entry["invoice_number"] == DIGITAL_NUMBER
    assert entry["date"] == "2026-01-15"
    assert entry["amount"] == 100.0
    assert entry["total"] == 100.0
    assert entry["tax_amount"] == 0
    assert entry["tax_rate"] == 0
    assert entry["direction"] == "expense"
    assert entry["category"] == "其他"
    # 与正常台账创建路径同口径：subject 由分类派生
    assert entry["subject"] == "管理费用"
    assert entry["source"] == "invoice"
    assert entry["file_id"]

    assert forbidden_llm == []

    with Session(engine) as session:
        stored = session.get(LedgerEntry, entry["id"])
        assert stored is not None
        assert stored.ai_status == "pending"
        assert stored.ai_attempts == 0
        assert stored.qr_fields == "invoice_number,date,total"


def test_upload_old_style_qr_uses_amount_not_total(client):
    headers = register_user(client, "qr_old")

    response = post_upload(client, headers, data=qr_png(OLD_TEXT))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["qr_found"] is True
    assert body["qr_fields"] == ["invoice_number", "date", "amount"]

    entry = body["entry"]
    assert entry["invoice_number"] == OLD_NUMBER
    assert entry["date"] == "2026-01-15"
    assert entry["amount"] == 88.5
    assert entry["total"] == 88.5
    assert "amount" in entry["qr_fields"]
    assert "total" not in entry["qr_fields"]
    assert entry["ai_status"] == "pending"


def test_upload_qr_without_amount_leaves_amounts_zero(client):
    headers = register_user(client, "qr_no_amount")
    text = f"01,32,,{DIGITAL_NUMBER},,20260115,01234567890123456789,ABC"

    response = post_upload(client, headers, data=qr_png(text))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["qr_found"] is True
    assert body["qr_fields"] == ["invoice_number", "date"]
    entry = body["entry"]
    assert entry["invoice_number"] == DIGITAL_NUMBER
    assert entry["amount"] == 0
    assert entry["total"] == 0
    assert entry["qr_fields"] == ["invoice_number", "date"]


def test_upload_without_qr_defers_everything_to_ai(client):
    headers = register_user(client, "qr_none")

    response = post_upload(client, headers, data=white_png())

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["qr_found"] is False
    assert body["qr_fields"] == []
    assert body["message"] == (
        "未识别到二维码，已交给 AI 在后台识别，可以直接上传下一张"
    )

    entry = body["entry"]
    assert entry["date"] == DateOnly.today().isoformat()
    assert entry["amount"] == 0
    assert entry["total"] == 0
    assert entry["invoice_number"] is None
    assert entry["qr_fields"] == []
    assert entry["ai_status"] == "pending"
    assert entry["file_id"]


def test_upload_same_qr_twice_returns_409_without_second_entry(client):
    headers = register_user(client, "qr_duplicate")

    first = post_upload(client, headers, data=qr_png(DIGITAL_TEXT))
    assert first.status_code == 200, first.text

    second = post_upload(client, headers, data=qr_png(DIGITAL_TEXT))

    assert second.status_code == 409, second.text
    assert second.json()["detail"] == "这张发票已入账（2026-01-15，100.00 元）"
    ledger = client.get("/api/ledger", headers=headers)
    assert ledger.status_code == 200
    assert len(ledger.json()["items"]) == 1


# ---------------------------------------------------------------------------
# 鉴权 / 上传校验（与识别接口一致）
# ---------------------------------------------------------------------------


def test_upload_requires_login(client):
    response = client.post(
        "/api/invoices/upload",
        files={"file": ("invoice.png", white_png(), "image/png")},
    )
    assert response.status_code == 401


def test_upload_requires_company(client):
    response = client.post(
        "/api/auth/register",
        json={
            "username": "qr_no_company",
            "password": PASSWORD,
            "agree": True,
            "terms_version": LEGAL_VERSION,
        },
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}

    result = post_upload(client, headers, data=white_png())

    assert result.status_code == 400
    assert "企业资料" in result.json()["detail"]


def test_upload_rejects_empty_file(client):
    headers = register_user(client, "qr_empty")

    response = post_upload(client, headers, data=b"")

    assert response.status_code == 422
    assert "上传文件为空" in response.json()["detail"]


def test_upload_parse_error_returns_400(client):
    headers = register_user(client, "qr_parse_error")

    response = post_upload(
        client, headers, data=b"this is not an invoice", filename="invoice.png"
    )

    assert response.status_code == 400
    assert response.json()["detail"]


# ---------------------------------------------------------------------------
# 台账返回与筛选
# ---------------------------------------------------------------------------


def test_ledger_list_exposes_ai_status_and_qr_fields(client):
    headers = register_user(client, "qr_ledger")

    qr_entry = post_upload(client, headers, data=qr_png(DIGITAL_TEXT)).json()["entry"]
    no_qr_entry = post_upload(client, headers, data=white_png()).json()["entry"]
    manual = client.post(
        "/api/ledger",
        json={
            "direction": "expense",
            "date": "2026-02-01",
            "category": "办公用品",
            "amount": 10,
            "total": 10,
            "source": "manual",
        },
        headers=headers,
    )
    assert manual.status_code == 200, manual.text

    response = client.get("/api/ledger", headers=headers)
    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()["items"]}
    assert items[qr_entry["id"]]["ai_status"] == "pending"
    assert items[qr_entry["id"]]["qr_fields"] == ["invoice_number", "date", "total"]
    assert items[no_qr_entry["id"]]["ai_status"] == "pending"
    assert items[no_qr_entry["id"]]["qr_fields"] == []
    assert items[manual.json()["id"]]["ai_status"] == "done"
    assert items[manual.json()["id"]]["qr_fields"] == []

    # 既有筛选/合计继续可用；待核对列只包含 AI 分析中的发票
    filtered = client.get("/api/ledger?direction=expense", headers=headers).json()
    assert filtered["totals"]["count"] == 3
    pending = client.get("/api/ledger?needs_review=true", headers=headers).json()
    assert {item["id"] for item in pending["items"]} == {
        qr_entry["id"],
        no_qr_entry["id"],
    }


# ---------------------------------------------------------------------------
# 旧库迁移
# ---------------------------------------------------------------------------


def _table_columns(target_engine, table: str) -> set[str]:
    with target_engine.connect() as connection:
        rows = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
    return {row[1] for row in rows}


def test_init_db_adds_d32_columns_to_old_ledger_table(monkeypatch, tmp_path):
    engine = db.create_db_engine(
        f"sqlite:///{(tmp_path / 'old-d32a.db').as_posix()}"
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        entry = LedgerEntry(
            company_id=1,
            direction="expense",
            date=DateOnly(2026, 1, 1),
            amount=Decimal("1.00"),
            total=Decimal("1.00"),
            category="办公用品",
        )
        session.add(entry)
        session.commit()
        session.refresh(entry)
        entry_id = int(entry.id)

    d32_columns = {"ai_status", "qr_fields", "ai_attempts", "ai_reviewed_at"}
    with engine.begin() as connection:
        for column in d32_columns:
            connection.exec_driver_sql(
                f"ALTER TABLE ledger_entry DROP COLUMN {column}"
            )
    assert d32_columns.isdisjoint(_table_columns(engine, "ledger_entry"))

    monkeypatch.setattr(db, "engine", engine)
    db.init_db()

    assert d32_columns <= _table_columns(engine, "ledger_entry")
    with Session(engine) as session:
        migrated = session.get(LedgerEntry, entry_id)
        assert migrated is not None
        assert migrated.ai_status == "done"
        assert migrated.qr_fields == ""
        assert migrated.ai_attempts == 0
        assert migrated.ai_reviewed_at is None
        # 旧数据不受影响
        assert migrated.category == "办公用品"
        assert migrated.total == Decimal("1.00")

    # 幂等：重复 init 不报错、不重复加列
    db.init_db()
    assert d32_columns <= _table_columns(engine, "ledger_entry")