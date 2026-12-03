"""D14：发票原件下载、预览缓存头、删除/过期清理、台账文件元数据。

全部使用临时上传目录与合成数据，不读取仓库里的真实发票。
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

import pytest
from sqlmodel import Session

from app.services.legal import LEGAL_VERSION
from app.db import engine
from app.models import InvoiceFile
from app.services import invoice_recognize

PASSWORD = "password123"
COMPANY_TAX_ID = "91310000MA1FL0QH8X"
OTHER_TAX_ID = "91320000MA2N7XYZ3K"
CLEANUP_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cleanup_uploads.py"


@pytest.fixture(autouse=True)
def _uploads_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(invoice_recognize, "UPLOADS_DIR", tmp_path / "uploads")


def _register(client, username: str, *, tax_id: str = COMPANY_TAX_ID) -> dict:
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
            "taxpayer_type": "small",
            "industry": "批发零售",
            "region": "上海市",
            "tax_id": tax_id,
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    me = client.get("/api/me", headers=headers).json()
    return {"headers": headers, "company_id": me["company"]["id"]}


def _create_invoice_file(
    tmp_path: Path,
    company_id: int,
    *,
    original_name: str = "invoice.pdf",
    data: bytes = b"ORIGINAL-BYTES",
    mime: str = "application/pdf",
    with_preview: bool = True,
    with_thumb: bool = False,
    stored_missing: bool = False,
    created_at: datetime | None = None,
) -> tuple[InvoiceFile, Path]:
    file_id = uuid.uuid4().hex
    directory = tmp_path / "uploads" / str(company_id)
    directory.mkdir(parents=True, exist_ok=True)
    stored = directory / f"{file_id}.pdf"
    if not stored_missing:
        stored.write_bytes(data)
    if with_preview:
        Path(str(stored) + ".preview.jpg").write_bytes(b"JPEG-PREVIEW")
    if with_thumb:
        Path(str(stored) + ".thumb.jpg").write_bytes(b"JPEG-THUMB")
    with Session(engine) as session:
        row = InvoiceFile(
            id=file_id,
            company_id=company_id,
            original_name=original_name,
            stored_path=str(stored),
            mime=mime,
            size=len(data),
            created_at=created_at or datetime.now(timezone.utc),
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        session.expunge(row)
    return row, stored


def _create_entry(client, headers: dict, file_id: str | None, **overrides) -> dict:
    payload = {
        "direction": "expense",
        "date": "2026-10-17",
        "counterparty_name": "测试供应商",
        "amount": 100,
        "tax_rate": 0.13,
        "tax_amount": 13,
        "total": 113,
        "category": "办公用品",
        "file_id": file_id,
        "source": "invoice" if file_id else "manual",
    }
    payload.update(overrides)
    response = client.post("/api/ledger", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# /original：下载原件 + 文件名安全
# ---------------------------------------------------------------------------


def test_original_download_own_file_headers_and_sanitized_filename(client, tmp_path):
    setup = _register(client, "files_original")
    invoice_file, _stored = _create_invoice_file(
        tmp_path,
        setup["company_id"],
        original_name='../evil"name\n.pdf',
    )

    response = client.get(
        f"/api/invoices/{invoice_file.id}/original", headers=setup["headers"]
    )

    assert response.status_code == 200, response.text
    assert response.content == b"ORIGINAL-BYTES"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert 'filename="' in disposition
    assert "filename*=UTF-8''" in disposition
    # ASCII fallback 存在且不含非 ASCII
    fallback = disposition.split('filename="', 1)[1].split('"', 1)[0]
    assert fallback
    assert all(ord(char) < 128 for char in fallback)
    # RFC 5987 文件名已清理：无目录分隔符/引号/换行
    encoded = disposition.split("filename*=UTF-8''", 1)[1]
    name = unquote(encoded)
    for forbidden in ("/", "\\", '"', "\r", "\n"):
        assert forbidden not in name
    assert name.endswith(".pdf")
    assert "evil" in name and "name" in name


def test_original_empty_filename_falls_back_to_invoice_extension(client, tmp_path):
    setup = _register(client, "files_original_empty")
    invoice_file, _stored = _create_invoice_file(
        tmp_path, setup["company_id"], original_name=""
    )

    response = client.get(
        f"/api/invoices/{invoice_file.id}/original", headers=setup["headers"]
    )

    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    encoded = disposition.split("filename*=UTF-8''", 1)[1]
    assert unquote(encoded) == "invoice.pdf"
    fallback = disposition.split('filename="', 1)[1].split('"', 1)[0]
    assert fallback == "invoice.pdf"


def test_original_cross_company_unknown_and_missing_file_404(client, tmp_path):
    owner = _register(client, "files_owner")
    attacker = _register(client, "files_attacker", tax_id=OTHER_TAX_ID)
    invoice_file, _stored = _create_invoice_file(tmp_path, owner["company_id"])

    response = client.get(
        f"/api/invoices/{invoice_file.id}/original", headers=attacker["headers"]
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "发票文件不存在"

    response = client.get(
        "/api/invoices/does-not-exist/original", headers=owner["headers"]
    )
    assert response.status_code == 404

    missing, _stored = _create_invoice_file(
        tmp_path, owner["company_id"], stored_missing=True
    )
    response = client.get(
        f"/api/invoices/{missing.id}/original", headers=owner["headers"]
    )
    assert response.status_code == 404
    assert response.json()["detail"]


# ---------------------------------------------------------------------------
# /preview 缓存头
# ---------------------------------------------------------------------------


def test_preview_has_private_no_store_cache_control(client, tmp_path):
    setup = _register(client, "files_preview")
    invoice_file, _stored = _create_invoice_file(tmp_path, setup["company_id"])

    response = client.get(
        f"/api/invoices/{invoice_file.id}/preview", headers=setup["headers"]
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.headers["cache-control"] == "private, no-store"


# ---------------------------------------------------------------------------
# 台账删除：最后一个引用时删除文件 + InvoiceFile 行
# ---------------------------------------------------------------------------


def test_delete_last_entry_removes_original_preview_thumb_and_row(client, tmp_path):
    setup = _register(client, "files_delete")
    invoice_file, stored = _create_invoice_file(
        tmp_path, setup["company_id"], with_thumb=True
    )
    preview = Path(str(stored) + ".preview.jpg")
    thumb = Path(str(stored) + ".thumb.jpg")
    entry = _create_entry(client, setup["headers"], invoice_file.id)

    response = client.delete(
        f"/api/ledger/{entry['id']}", headers=setup["headers"]
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert not stored.exists()
    assert not preview.exists()
    assert not thumb.exists()
    with Session(engine) as session:
        assert session.get(InvoiceFile, invoice_file.id) is None


def test_delete_one_of_two_entries_sharing_file_keeps_files(client, tmp_path):
    setup = _register(client, "files_shared")
    invoice_file, stored = _create_invoice_file(tmp_path, setup["company_id"])
    first = _create_entry(client, setup["headers"], invoice_file.id)
    second = _create_entry(
        client, setup["headers"], invoice_file.id, date="2026-10-18"
    )

    response = client.delete(f"/api/ledger/{first['id']}", headers=setup["headers"])
    assert response.status_code == 200
    assert stored.exists()
    with Session(engine) as session:
        assert session.get(InvoiceFile, invoice_file.id) is not None

    response = client.delete(f"/api/ledger/{second['id']}", headers=setup["headers"])
    assert response.status_code == 200
    assert not stored.exists()
    with Session(engine) as session:
        assert session.get(InvoiceFile, invoice_file.id) is None


# ---------------------------------------------------------------------------
# 7 天未引用清理（service 注入 now）+ CLI
# ---------------------------------------------------------------------------


def test_cleanup_removes_only_old_unreferenced_files(client, tmp_path):
    setup = _register(client, "files_cleanup")
    now = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    old_unref, old_unref_path = _create_invoice_file(
        tmp_path, setup["company_id"], created_at=now - timedelta(days=8)
    )
    referenced, referenced_path = _create_invoice_file(
        tmp_path, setup["company_id"], created_at=now - timedelta(days=8)
    )
    _create_entry(client, setup["headers"], referenced.id)
    new_unref, new_unref_path = _create_invoice_file(
        tmp_path, setup["company_id"], created_at=now - timedelta(days=1)
    )

    with Session(engine) as session:
        removed = invoice_recognize.cleanup_unreferenced_files(
            session, days=7, now=now
        )

    assert removed == 1
    assert not old_unref_path.exists()
    assert referenced_path.exists()
    assert new_unref_path.exists()
    with Session(engine) as session:
        assert session.get(InvoiceFile, old_unref.id) is None
        assert session.get(InvoiceFile, referenced.id) is not None
        assert session.get(InvoiceFile, new_unref.id) is not None


def test_cleanup_dry_run_counts_without_deleting(client, tmp_path):
    setup = _register(client, "files_cleanup_dry")
    now = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
    invoice_file, stored = _create_invoice_file(
        tmp_path, setup["company_id"], created_at=now - timedelta(days=30)
    )

    with Session(engine) as session:
        removed = invoice_recognize.cleanup_unreferenced_files(
            session, days=7, now=now, dry_run=True
        )

    assert removed == 1
    assert stored.exists()
    with Session(engine) as session:
        assert session.get(InvoiceFile, invoice_file.id) is not None


def test_cleanup_cli_prints_count_and_exit_zero(client, tmp_path):
    setup = _register(client, "files_cleanup_cli")
    now = datetime.now(timezone.utc)
    _create_invoice_file(
        tmp_path, setup["company_id"], created_at=now - timedelta(days=30)
    )
    db_path = engine.url.database
    assert db_path is not None

    completed = subprocess.run(
        [
            sys.executable,
            str(CLEANUP_SCRIPT),
            "--db",
            str(db_path),
            "--uploads-dir",
            str(tmp_path / "uploads"),
            "--days",
            "7",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    assert "清理未入账文件 1 个" in completed.stdout
    # dry-run 不打印文件路径/发票内容
    assert "ORIGINAL-BYTES" not in completed.stdout


# ---------------------------------------------------------------------------
# 台账列表/创建/更新返回 file_id + file_name + file_type
# ---------------------------------------------------------------------------


def test_ledger_returns_file_metadata(client, tmp_path):
    setup = _register(client, "files_ledger")
    invoice_file, _stored = _create_invoice_file(
        tmp_path, setup["company_id"], original_name="进货发票.pdf"
    )

    created = _create_entry(client, setup["headers"], invoice_file.id)
    assert created["file_id"] == invoice_file.id
    assert created["file_name"] == "进货发票.pdf"
    assert created["file_type"] == "PDF"

    manual = _create_entry(client, setup["headers"], None, date="2026-10-18")
    assert manual["file_id"] is None
    assert manual["file_name"] is None
    assert manual["file_type"] is None

    listed = client.get("/api/ledger", headers=setup["headers"])
    assert listed.status_code == 200
    by_id = {item["id"]: item for item in listed.json()["items"]}
    assert by_id[created["id"]]["file_id"] == invoice_file.id
    assert by_id[created["id"]]["file_name"] == "进货发票.pdf"
    assert by_id[created["id"]]["file_type"] == "PDF"
    assert by_id[manual["id"]]["file_id"] is None
    assert by_id[manual["id"]]["file_name"] is None

    updated = client.put(
        f"/api/ledger/{created['id']}",
        json={
            "direction": "expense",
            "date": "2026-10-17",
            "counterparty_name": "测试供应商",
            "amount": 100,
            "tax_rate": 0.13,
            "tax_amount": 13,
            "total": 113,
            "category": "办公用品",
            "file_id": invoice_file.id,
            "source": "invoice",
        },
        headers=setup["headers"],
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["file_name"] == "进货发票.pdf"
    assert updated.json()["file_type"] == "PDF"
