"""D17 运维清理 CLI 测试：全部虚构数据 + 临时 SQLite/uploads，不访问真实数据。"""

from __future__ import annotations

import uuid
from datetime import date as DateOnly
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel, select

from app.auth import hash_password, verify_password
from app.models import (
    Company,
    Conversation,
    FilingRecord,
    HealthReport,
    InvoiceFile,
    LedgerEntry,
    Message,
    User,
)
from scripts import admin_ops

PASSWORD_A = "OldPassword!123"
PASSWORD_B = "OtherPassword!456"


@pytest.fixture
def ops(tmp_path):
    db_path = tmp_path / "ops.db"
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    try:
        yield SimpleNamespace(db=db_path, uploads=uploads, engine=engine, tmp=tmp_path)
    finally:
        engine.dispose()


def _make_invoice(
    session: Session,
    company_id: int,
    uploads: Path,
    name: str,
    *,
    created_at: datetime | None = None,
    with_thumb: bool = False,
) -> tuple[InvoiceFile, Path, Path | None]:
    file_id = uuid.uuid4().hex
    directory = uploads / str(company_id)
    directory.mkdir(parents=True, exist_ok=True)
    stored = directory / f"{name}.pdf"
    stored.write_bytes(b"ORIGINAL-FICTIONAL")
    preview = Path(str(stored) + ".preview.jpg")
    preview.write_bytes(b"PREVIEW-FICTIONAL")
    thumb: Path | None = None
    if with_thumb:
        thumb = Path(str(stored) + ".thumb.jpg")
        thumb.write_bytes(b"THUMB-FICTIONAL")
    row = InvoiceFile(
        id=file_id,
        company_id=company_id,
        original_name=f"{name}.pdf",
        stored_path=str(stored),
        mime="application/pdf",
        size=stored.stat().st_size,
        created_at=created_at or datetime.now(timezone.utc),
    )
    session.add(row)
    session.flush()
    return row, stored, thumb


def _seed(ops):
    now = datetime.now(timezone.utc)
    with Session(ops.engine) as session:
        user_a = User(username="fictional_user_a", password_hash=hash_password(PASSWORD_A))
        user_b = User(username="fictional_user_b", password_hash=hash_password(PASSWORD_B))
        session.add_all([user_a, user_b])
        session.commit()
        session.refresh(user_a)
        session.refresh(user_b)

        company_a = Company(
            user_id=user_a.id,
            name="虚构甲公司",
            short_name="虚构甲",
            taxpayer_type="small",
            industry="批发零售",
            region="某省某市",
        )
        company_b = Company(
            user_id=user_b.id,
            name="虚构乙公司",
            short_name="虚构乙",
            taxpayer_type="general",
            industry="制造业",
            region="某省某市",
        )
        session.add_all([company_a, company_b])
        session.commit()
        session.refresh(company_a)
        session.refresh(company_b)

        conv_a1 = Conversation(company_id=company_a.id, title="虚构会话一")
        conv_a2 = Conversation(company_id=company_a.id, title="虚构会话二")
        conv_b = Conversation(company_id=company_b.id, title="虚构会话乙")
        session.add_all([conv_a1, conv_a2, conv_b])
        session.commit()
        for conversation in (conv_a1, conv_a2, conv_b):
            session.refresh(conversation)
        session.add_all(
            [
                Message(conversation_id=conv_a1.id, role="user", content="虚构问题一"),
                Message(conversation_id=conv_a1.id, role="assistant", content="虚构回答一"),
                Message(conversation_id=conv_a2.id, role="user", content="虚构问题二"),
                Message(conversation_id=conv_b.id, role="user", content="虚构问题乙"),
            ]
        )

        referenced, referenced_path, _ = _make_invoice(
            session, company_a.id, ops.uploads, "referenced", with_thumb=True
        )
        unreferenced, unreferenced_path, _ = _make_invoice(
            session, company_a.id, ops.uploads, "unreferenced"
        )
        old_unreferenced, old_unreferenced_path, _ = _make_invoice(
            session,
            company_a.id,
            ops.uploads,
            "old_unreferenced",
            created_at=now - timedelta(days=30),
        )
        other_file, other_path, _ = _make_invoice(
            session, company_b.id, ops.uploads, "other_company"
        )

        session.add_all(
            [
                LedgerEntry(
                    company_id=company_a.id,
                    direction="expense",
                    date=DateOnly(2026, 10, 17),
                    counterparty_name="虚构供应商",
                    amount=100,
                    tax_amount=13,
                    total=113,
                    category="办公用品",
                    file_id=referenced.id,
                ),
                LedgerEntry(
                    company_id=company_b.id,
                    direction="income",
                    date=DateOnly(2026, 10, 18),
                    counterparty_name="虚构客户",
                    amount=200,
                    total=200,
                    category="产品收入",
                ),
                HealthReport(company_id=company_a.id, status="ok", score=81, grade="B"),
                FilingRecord(company_id=company_a.id, key="vat:2026Q3"),
            ]
        )
        session.commit()
        result = SimpleNamespace(
            user_a=user_a.id,
            user_b=user_b.id,
            company_a=company_a.id,
            company_b=company_b.id,
            conv_a1=conv_a1.id,
            conv_a2=conv_a2.id,
            conv_b=conv_b.id,
            referenced=referenced.id,
            referenced_path=referenced_path,
            unreferenced=unreferenced.id,
            unreferenced_path=unreferenced_path,
            old_unreferenced=old_unreferenced.id,
            old_unreferenced_path=old_unreferenced_path,
            other_file=other_file.id,
            other_path=other_path,
        )
        return result


def _run(ops, *args: str, apply: bool = False) -> int:
    argv = list(args) + ["--db", str(ops.db), "--uploads-dir", str(ops.uploads)]
    if apply:
        argv.append("--apply")
    return admin_ops.main(argv)


def _count(ops, model, *conditions) -> int:
    with Session(ops.engine) as session:
        statement = select(model)
        for condition in conditions:
            statement = statement.where(condition)
        return len(session.exec(statement).all())


def _user_hash(ops, username: str) -> str | None:
    with Session(ops.engine) as session:
        user = session.exec(select(User).where(User.username == username)).first()
        return user.password_hash if user is not None else None


# ---------------------------------------------------------------------------
# lock-user / reset-password
# ---------------------------------------------------------------------------


def test_lock_user_dry_run_default_then_apply_keeps_data(ops, capsys):
    data = _seed(ops)
    old_hash = _user_hash(ops, "fictional_user_a")
    ledger_before = _count(ops, LedgerEntry, LedgerEntry.company_id == data.company_a)

    assert _run(ops, "lock-user", "fictional_user_a") == 0
    dry_output = capsys.readouterr()
    assert "dry-run" in dry_output.out
    assert "fictional_user_a" not in dry_output.out + dry_output.err
    assert _user_hash(ops, "fictional_user_a") == old_hash

    assert _run(ops, "lock-user", "fictional_user_a", apply=True) == 0
    applied_output = capsys.readouterr()
    new_hash = _user_hash(ops, "fictional_user_a")
    assert new_hash is not None and new_hash != old_hash
    assert verify_password(PASSWORD_A, new_hash) is False
    assert _count(ops, LedgerEntry, LedgerEntry.company_id == data.company_a) == ledger_before
    assert "$2b$" not in applied_output.out + applied_output.err
    assert "fictional_user_a" not in applied_output.out + applied_output.err


def test_reset_password_env_rules_and_unknown_user(ops, monkeypatch, capsys):
    _seed(ops)
    new_password = "NewStrong!2345"
    monkeypatch.setenv("NEW_PASSWORD", new_password)
    assert _run(ops, "reset-password", "fictional_user_a", apply=True) == 0
    updated_hash = _user_hash(ops, "fictional_user_a")
    assert updated_hash is not None
    assert verify_password(new_password, updated_hash) is True
    assert verify_password(PASSWORD_A, updated_hash) is False
    output = capsys.readouterr()
    assert new_password not in output.out + output.err

    before_weak = _user_hash(ops, "fictional_user_a")
    monkeypatch.setenv("NEW_PASSWORD", "1234567890")
    assert _run(ops, "reset-password", "fictional_user_a", apply=True) == 1
    assert _user_hash(ops, "fictional_user_a") == before_weak
    weak_output = capsys.readouterr()
    assert "1234567890" not in weak_output.out + weak_output.err

    monkeypatch.setenv("NEW_PASSWORD", new_password)
    assert _run(ops, "reset-password", "missing_user_xyz", apply=True) == 1
    assert _run(ops, "lock-user", "missing_user_xyz", apply=True) == 1


# ---------------------------------------------------------------------------
# delete-user
# ---------------------------------------------------------------------------


def test_delete_user_removes_only_target_company_and_files(ops, capsys):
    data = _seed(ops)
    assert _run(ops, "delete-user", "fictional_user_a", apply=True) == 0
    output = capsys.readouterr()
    combined = output.out + output.err
    assert "fictional_user_a" not in combined
    assert "虚构甲" not in combined
    assert "referenced.pdf" not in combined

    with Session(ops.engine) as session:
        assert session.exec(select(User).where(User.id == data.user_a)).first() is None
        assert session.exec(select(Company).where(Company.id == data.company_a)).first() is None
    assert _count(ops, LedgerEntry, LedgerEntry.company_id == data.company_a) == 0
    assert _count(ops, Conversation, Conversation.company_id == data.company_a) == 0
    assert (
        _count(
            ops,
            Message,
            Message.conversation_id.in_([data.conv_a1, data.conv_a2]),
        )
        == 0
    )
    assert _count(ops, HealthReport, HealthReport.company_id == data.company_a) == 0
    assert _count(ops, FilingRecord, FilingRecord.company_id == data.company_a) == 0
    assert _count(ops, InvoiceFile, InvoiceFile.company_id == data.company_a) == 0
    assert not data.referenced_path.exists()
    assert not Path(str(data.referenced_path) + ".preview.jpg").exists()
    assert not Path(str(data.referenced_path) + ".thumb.jpg").exists()
    assert not data.unreferenced_path.exists()
    assert not data.old_unreferenced_path.exists()

    # 另一家公司全部保留（含文件）
    with Session(ops.engine) as session:
        assert session.get(User, data.user_b) is not None
        assert session.get(Company, data.company_b) is not None
        assert session.get(InvoiceFile, data.other_file) is not None
    assert data.other_path.exists()
    assert _count(ops, LedgerEntry, LedgerEntry.company_id == data.company_b) == 1
    assert _count(ops, Conversation, Conversation.company_id == data.company_b) == 1
    assert _count(ops, Message, Message.conversation_id == data.conv_b) == 1


# ---------------------------------------------------------------------------
# delete-unreferenced-files
# ---------------------------------------------------------------------------


def test_delete_unreferenced_files_only_unreferenced(ops, capsys):
    data = _seed(ops)
    assert _run(ops, "delete-unreferenced-files", "--company-id", str(data.company_a)) == 0
    assert "dry-run" in capsys.readouterr().out
    assert data.unreferenced_path.exists()
    assert data.old_unreferenced_path.exists()

    assert (
        _run(
            ops,
            "delete-unreferenced-files",
            "--company-id",
            str(data.company_a),
            apply=True,
        )
        == 0
    )
    with Session(ops.engine) as session:
        assert session.get(InvoiceFile, data.referenced) is not None
        assert session.get(InvoiceFile, data.unreferenced) is None
        assert session.get(InvoiceFile, data.old_unreferenced) is None
        assert session.get(InvoiceFile, data.other_file) is not None
    assert data.referenced_path.exists()
    assert not data.unreferenced_path.exists()
    assert not data.old_unreferenced_path.exists()
    assert data.other_path.exists()


def test_delete_unreferenced_files_older_than_days(ops):
    data = _seed(ops)
    assert (
        _run(
            ops,
            "delete-unreferenced-files",
            "--company-id",
            str(data.company_a),
            "--older-than-days",
            "7",
            apply=True,
        )
        == 0
    )
    with Session(ops.engine) as session:
        assert session.get(InvoiceFile, data.old_unreferenced) is None
        assert session.get(InvoiceFile, data.unreferenced) is not None
        assert session.get(InvoiceFile, data.referenced) is not None
    assert not data.old_unreferenced_path.exists()
    assert data.unreferenced_path.exists()
    assert data.referenced_path.exists()


# ---------------------------------------------------------------------------
# delete-conversations
# ---------------------------------------------------------------------------


def test_delete_conversations_scope_and_invalid_id(ops):
    data = _seed(ops)
    total_messages = _count(ops, Message)

    # 列表里混入别家公司的会话 -> 整单拒绝，什么都不改
    refused = _run(
        ops,
        "delete-conversations",
        "--company-id",
        str(data.company_a),
        "--ids",
        f"{data.conv_a1},{data.conv_b}",
        apply=True,
    )
    assert refused == 1
    assert _count(ops, Conversation) == 3
    assert _count(ops, Message) == total_messages

    # 合法 ids：删目标公司两个会话及消息，别家公司同 id 不存在、也不动
    assert (
        _run(
            ops,
            "delete-conversations",
            "--company-id",
            str(data.company_a),
            "--ids",
            f"{data.conv_a1},{data.conv_a2}",
            apply=True,
        )
        == 0
    )
    with Session(ops.engine) as session:
        assert session.get(Conversation, data.conv_a1) is None
        assert session.get(Conversation, data.conv_a2) is None
        assert session.get(Conversation, data.conv_b) is not None
    assert _count(ops, Message, Message.conversation_id == data.conv_b) == 1


# ---------------------------------------------------------------------------
# 安全：路径越界、强制失败回滚
# ---------------------------------------------------------------------------


def test_path_outside_uploads_is_refused_and_rolled_back(ops, capsys):
    data = _seed(ops)
    outside_dir = ops.tmp / "outside"
    outside_dir.mkdir()
    outside_path = outside_dir / "evil.pdf"
    outside_path.write_bytes(b"OUTSIDE")
    with Session(ops.engine) as session:
        session.add(
            InvoiceFile(
                id=uuid.uuid4().hex,
                company_id=data.company_a,
                original_name="evil.pdf",
                stored_path=str(outside_path),
                mime="application/pdf",
                size=len(b"OUTSIDE"),
            )
        )
        session.commit()
    invoices_before = _count(ops, InvoiceFile, InvoiceFile.company_id == data.company_a)

    assert (
        _run(
            ops,
            "delete-unreferenced-files",
            "--company-id",
            str(data.company_a),
            apply=True,
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "上传目录" in captured.err or "回滚" in captured.err
    assert outside_path.exists()
    assert _count(ops, InvoiceFile, InvoiceFile.company_id == data.company_a) == invoices_before
    assert data.unreferenced_path.exists()
    assert data.old_unreferenced_path.exists()


def test_forced_mid_failure_leaves_db_and_files_unchanged(ops, monkeypatch, capsys):
    data = _seed(ops)
    invoices_before = _count(ops, InvoiceFile)
    ledger_before = _count(ops, LedgerEntry)
    original_delete_rows = admin_ops._delete_rows
    calls = {"count": 0}

    def failing_delete_rows(session, model, condition):
        calls["count"] += 1
        if calls["count"] >= 2:
            raise RuntimeError("forced failure")
        return original_delete_rows(session, model, condition)

    monkeypatch.setattr(admin_ops, "_delete_rows", failing_delete_rows)

    assert _run(ops, "delete-user", "fictional_user_a", apply=True) == 1
    assert calls["count"] >= 2
    captured = capsys.readouterr()
    assert "回滚" in captured.err

    with Session(ops.engine) as session:
        assert session.get(User, data.user_a) is not None
        assert session.get(Company, data.company_a) is not None
        assert session.get(InvoiceFile, data.referenced) is not None
    assert _count(ops, InvoiceFile) == invoices_before
    assert _count(ops, LedgerEntry) == ledger_before
    assert data.referenced_path.exists()
    assert data.unreferenced_path.exists()
    assert data.old_unreferenced_path.exists()


# ---------------------------------------------------------------------------
# 未知公司 / 会话 id / 默认 dry-run
# ---------------------------------------------------------------------------


def test_unknown_company_and_conversation_ids_exit_1(ops):
    data = _seed(ops)
    assert _run(ops, "delete-unreferenced-files", "--company-id", "99999", apply=True) == 1
    assert (
        _run(
            ops,
            "delete-conversations",
            "--company-id",
            "99999",
            "--ids",
            "1,2",
            apply=True,
        )
        == 1
    )
    assert (
        _run(
            ops,
            "delete-conversations",
            "--company-id",
            str(data.company_a),
            "--ids",
            "999998,999999",
            apply=True,
        )
        == 1
    )
