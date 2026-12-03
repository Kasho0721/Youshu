#!/usr/bin/env python
"""D17 运维清理 CLI：默认 dry-run，--apply 才真正修改；只输出计数和 id。

安全规则：
- 每个子命令的数据库修改在一个事务内完成；文件只在 commit 成功后才删除；
- 删除文件前校验 stored_path（解析 symlink 后）必须位于 --uploads-dir 内；
- 密码永不从 argv 读取，reset-password 只接受 NEW_PASSWORD 环境变量或 getpass；
- 不打印用户名、文件名、发票内容、密码哈希或密钥。

用法示例（部署服务器上以应用用户运行）：
  /srv/xiaoqi/venv/bin/python backend/scripts/admin_ops.py lock-user <username> --db ... --uploads-dir ...
  /srv/xiaoqi/venv/bin/python backend/scripts/admin_ops.py delete-user <username> --db ... --uploads-dir ... --apply
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# 该脚本不提供 Web 服务，只需要 app.config 的 DB/上传目录默认值；
# 缺 JWT_SECRET 时给进程内占位值（不打印、不落盘），避免未 source 环境文件时无法启动。
os.environ.setdefault("JWT_SECRET", "admin-ops-cli-local-only")

from sqlalchemy import create_engine  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app.auth import hash_password  # noqa: E402
from app.config import BACKEND_DIR as APP_BACKEND_DIR  # noqa: E402
from app.config import settings  # noqa: E402
from app.models import (  # noqa: E402
    Company,
    Conversation,
    Employee,
    FilingRecord,
    HealthReport,
    InvoiceFile,
    LedgerEntry,
    Message,
    User,
)
from app.routers.auth import validate_password_strength  # noqa: E402
from app.services import invoice_recognize  # noqa: E402

_SQLITE_PREFIX = "sqlite:///"


class AdminOpsError(Exception):
    """可预期的操作错误（打印中文原因、退出 1）。"""


class UnsafePathError(AdminOpsError):
    """发票文件路径不在上传目录内（拒绝执行并回滚）。"""


# ---------------------------------------------------------------------------
# 通用参数 / 路径
# ---------------------------------------------------------------------------


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="SQLite 数据库文件路径（默认取应用 settings.db_url）",
    )
    parser.add_argument(
        "--uploads-dir",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="上传文件根目录（默认取应用 settings.uploads_dir）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=argparse.SUPPRESS,
        help="真正执行；不加时只做 dry-run（默认）",
    )


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common_args(common)
    parser = argparse.ArgumentParser(
        prog="admin_ops.py",
        description="运维清理工具：默认 dry-run，--apply 才修改数据/文件；只输出计数和 id。",
        parents=[common],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    lock = subparsers.add_parser(
        "lock-user", parents=[common], help="锁定用户密码（保留全部数据）"
    )
    lock.add_argument("username")

    reset = subparsers.add_parser(
        "reset-password", parents=[common], help="重置用户密码（NEW_PASSWORD 或隐藏提示）"
    )
    reset.add_argument("username")

    delete_user = subparsers.add_parser(
        "delete-user", parents=[common], help="删除用户、企业及其全部数据与发票文件"
    )
    delete_user.add_argument("username")

    delete_unreferenced = subparsers.add_parser(
        "delete-unreferenced-files",
        parents=[common],
        help="删除某企业未被台账引用的发票文件",
    )
    delete_unreferenced.add_argument("--company-id", type=int, required=True)
    delete_unreferenced.add_argument("--older-than-days", type=int, default=None)

    delete_conversations = subparsers.add_parser(
        "delete-conversations",
        parents=[common],
        help="删除某企业指定的会话及其消息",
    )
    delete_conversations.add_argument("--company-id", type=int, required=True)
    delete_conversations.add_argument("--ids", required=True, help="逗号分隔的会话 id")

    return parser


def _default_db_path() -> Path:
    url = (settings.db_url or "").strip()
    if not url.startswith(_SQLITE_PREFIX):
        raise AdminOpsError("当前仅支持 SQLite 数据库")
    raw = url[len(_SQLITE_PREFIX) :]
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (APP_BACKEND_DIR / path).resolve()
    return path


def _db_path_from_arg(value: str | None) -> Path:
    if not value:
        return _default_db_path()
    text = str(value).strip()
    if text.startswith(_SQLITE_PREFIX):
        text = text[len(_SQLITE_PREFIX) :]
    path = Path(text).expanduser()
    return path if path.is_absolute() else path.resolve()


def _uploads_root(value: str | None) -> Path:
    raw = value if value is not None else settings.uploads_dir
    return Path(raw).expanduser().resolve()


# ---------------------------------------------------------------------------
# 行/文件辅助
# ---------------------------------------------------------------------------


def _find_user(session: Session, username: str) -> User | None:
    return session.exec(select(User).where(User.username == username)).first()


def _delete_rows(session: Session, model: Any, condition: Any) -> int:
    """按条件加载并删除行，返回删除数量（便于测试 monkeypatch 注入失败）。"""
    rows = list(session.exec(select(model).where(condition)).all())
    for row in rows:
        session.delete(row)
    return len(rows)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _validate_invoice_paths(
    invoice_files: Sequence[InvoiceFile], uploads_root: Path
) -> list[Path]:
    """校验所有原件/预览/缩略图路径都在上传目录内（resolve 后检查，防 symlink 逃逸）。"""
    root = uploads_root.expanduser().resolve()
    checked: list[Path] = []
    for invoice_file in invoice_files:
        raw = (invoice_file.stored_path or "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        try:
            resolved = path.resolve()
        except OSError as exc:
            raise UnsafePathError("发票文件路径无法解析") from exc
        if resolved == root or not resolved.is_relative_to(root):
            raise UnsafePathError("发票文件路径不在上传目录内")
        candidates = [
            path,
            Path(str(path) + ".preview.jpg"),
            Path(str(path) + ".thumb.jpg"),
        ]
        for candidate in candidates:
            try:
                candidate_resolved = candidate.resolve()
            except OSError as exc:
                raise UnsafePathError("发票文件路径无法解析") from exc
            if not candidate_resolved.is_relative_to(root):
                raise UnsafePathError("发票文件路径不在上传目录内")
            checked.append(candidate)
    return checked


def _existing_file_count(paths: Sequence[Path]) -> int:
    return sum(1 for path in paths if path.is_file())


class _RowCommittedSession:
    """文件已在事务中删除；只借用 invoice_recognize.delete_invoice_file 的文件删除语义。"""

    def delete(self, instance: Any) -> None:  # noqa: ARG002 - 兼容 helper 接口
        return None


def _delete_files_after_commit(invoice_files: Sequence[InvoiceFile]) -> None:
    shim = _RowCommittedSession()
    for invoice_file in invoice_files:
        try:
            invoice_recognize.delete_invoice_file(shim, invoice_file)
        except Exception:  # noqa: BLE001 - 文件删除失败不影响已提交的 DB 结果
            print("警告：部分发票文件删除失败，请人工检查上传目录", file=sys.stderr)


def _print_summary(prefix: str, command: str, **fields: Any) -> None:
    parts = [prefix, command]
    for key, value in fields.items():
        parts.append(f"{key}={value}")
    print(" ".join(parts))


# ---------------------------------------------------------------------------
# 子命令实现
# ---------------------------------------------------------------------------


def _cmd_lock_user(session: Session, args: argparse.Namespace, apply: bool) -> int:
    user = _find_user(session, args.username)
    if user is None:
        print("错误：用户不存在", file=sys.stderr)
        return 1
    user_id = int(user.id)
    if not apply:
        _print_summary("[dry-run]", "lock-user", user_id=user_id, changed=0)
        return 0
    # 随机密文只在内存中生成并立即哈希；绝不打印/保存明文。
    user.password_hash = hash_password(secrets.token_urlsafe(32))
    session.add(user)
    session.commit()
    _print_summary("[apply]", "lock-user", user_id=user_id, changed=1)
    return 0


def _read_new_password() -> str | None:
    if "NEW_PASSWORD" in os.environ:
        return os.environ["NEW_PASSWORD"]
    try:
        return getpass.getpass("请输入新密码（输入不回显）：")
    except (EOFError, OSError, KeyboardInterrupt):
        return None


def _cmd_reset_password(session: Session, args: argparse.Namespace, apply: bool) -> int:
    user = _find_user(session, args.username)
    if user is None:
        print("错误：用户不存在", file=sys.stderr)
        return 1
    user_id = int(user.id)
    password = _read_new_password()
    if password is None:
        print("错误：未提供新密码（请设置 NEW_PASSWORD 环境变量或使用交互终端）", file=sys.stderr)
        return 1
    reason = validate_password_strength(password)
    if reason is not None:
        print(f"错误：新密码不符合密码策略：{reason}", file=sys.stderr)
        return 1
    if not apply:
        _print_summary("[dry-run]", "reset-password", user_id=user_id, changed=0)
        return 0
    user.password_hash = hash_password(password)
    session.add(user)
    session.commit()
    _print_summary("[apply]", "reset-password", user_id=user_id, changed=1)
    return 0


def _cmd_delete_user(
    session: Session,
    args: argparse.Namespace,
    apply: bool,
    uploads_root: Path,
) -> int:
    user = _find_user(session, args.username)
    if user is None:
        print("错误：用户不存在", file=sys.stderr)
        return 1
    user_id = int(user.id)
    company = session.exec(select(Company).where(Company.user_id == user_id)).first()
    company_id: int | None = int(company.id) if company is not None else None
    invoice_files: list[InvoiceFile] = []
    file_paths: list[Path] = []
    counts = {
        "messages": 0,
        "conversations": 0,
        "ledger_entries": 0,
        "health_reports": 0,
        "filing_records": 0,
        "employees": 0,
        "invoice_files": 0,
    }
    if company is not None:
        invoice_files = list(
            session.exec(
                select(InvoiceFile).where(InvoiceFile.company_id == company.id)
            ).all()
        )
        file_paths = _validate_invoice_paths(invoice_files, uploads_root)
        conversation_ids = list(
            session.exec(
                select(Conversation.id).where(
                    Conversation.company_id == company.id
                )
            ).all()
        )
        if conversation_ids:
            counts["messages"] = _delete_rows(
                session,
                Message,
                Message.conversation_id.in_(conversation_ids),
            )
        counts["conversations"] = _delete_rows(
            session, Conversation, Conversation.company_id == company.id
        )
        counts["ledger_entries"] = _delete_rows(
            session, LedgerEntry, LedgerEntry.company_id == company.id
        )
        counts["health_reports"] = _delete_rows(
            session, HealthReport, HealthReport.company_id == company.id
        )
        counts["filing_records"] = _delete_rows(
            session, FilingRecord, FilingRecord.company_id == company.id
        )
        counts["employees"] = _delete_rows(
            session, Employee, Employee.company_id == company.id
        )
        counts["invoice_files"] = _delete_rows(
            session, InvoiceFile, InvoiceFile.company_id == company.id
        )
        session.delete(company)
    session.delete(user)
    file_count = _existing_file_count(file_paths)

    if not apply:
        session.rollback()
        _print_summary(
            "[dry-run]",
            "delete-user",
            user_id=user_id,
            company_id=company_id if company_id is not None else "-",
            files=file_count,
            **counts,
        )
        return 0

    session.commit()
    _delete_files_after_commit(invoice_files)
    _print_summary(
        "[apply]",
        "delete-user",
        user_id=user_id,
        company_id=company_id if company_id is not None else "-",
        files=file_count,
        **counts,
    )
    return 0


def _cmd_delete_unreferenced_files(
    session: Session,
    args: argparse.Namespace,
    apply: bool,
    uploads_root: Path,
) -> int:
    company = session.get(Company, int(args.company_id))
    if company is None:
        print("错误：公司不存在", file=sys.stderr)
        return 1
    if args.older_than_days is not None and args.older_than_days < 0:
        print("错误：--older-than-days 不能为负数", file=sys.stderr)
        return 1
    file_rows = list(
        session.exec(
            select(InvoiceFile).where(InvoiceFile.company_id == company.id)
        ).all()
    )
    file_ids = [invoice_file.id for invoice_file in file_rows]
    referenced: set[str] = set()
    if file_ids:
        referenced = {
            file_id
            for file_id in session.exec(
                select(LedgerEntry.file_id).where(LedgerEntry.file_id.in_(file_ids))
            ).all()
            if file_id is not None
        }
    targets = [
        invoice_file for invoice_file in file_rows if invoice_file.id not in referenced
    ]
    if args.older_than_days is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=args.older_than_days)
        targets = [
            invoice_file
            for invoice_file in targets
            if _as_utc(invoice_file.created_at) < cutoff
        ]
    paths = _validate_invoice_paths(targets, uploads_root)
    file_count = _existing_file_count(paths)
    company_id = int(company.id)

    if not apply:
        _print_summary(
            "[dry-run]",
            "delete-unreferenced-files",
            company_id=company_id,
            invoice_files=len(targets),
            files=file_count,
        )
        return 0
    if targets:
        target_ids = [invoice_file.id for invoice_file in targets]
        _delete_rows(session, InvoiceFile, InvoiceFile.id.in_(target_ids))
        session.commit()
        _delete_files_after_commit(targets)
    _print_summary(
        "[apply]",
        "delete-unreferenced-files",
        company_id=company_id,
        invoice_files=len(targets),
        files=file_count,
    )
    return 0


def _parse_conversation_ids(raw: str) -> list[int] | None:
    ids: list[int] = []
    for part in (raw or "").split(","):
        text = part.strip()
        if not text:
            continue
        try:
            ids.append(int(text))
        except ValueError:
            return None
    return ids or None


def _cmd_delete_conversations(
    session: Session, args: argparse.Namespace, apply: bool
) -> int:
    company = session.get(Company, int(args.company_id))
    if company is None:
        print("错误：公司不存在", file=sys.stderr)
        return 1
    ids = _parse_conversation_ids(args.ids)
    if ids is None:
        print("错误：--ids 需要逗号分隔的整数会话 id", file=sys.stderr)
        return 1
    requested = set(ids)
    conversations = list(
        session.exec(select(Conversation).where(Conversation.id.in_(requested))).all()
    )
    by_id = {int(conversation.id): conversation for conversation in conversations}
    if set(by_id) != requested or any(
        int(conversation.company_id) != int(company.id)
        for conversation in conversations
    ):
        print("错误：会话不存在或不属于该公司，未做任何修改", file=sys.stderr)
        return 1

    messages = list(
        session.exec(
            select(Message).where(Message.conversation_id.in_(requested))
        ).all()
    )
    if not apply:
        _print_summary(
            "[dry-run]",
            "delete-conversations",
            company_id=int(company.id),
            ids=",".join(str(conversation_id) for conversation_id in sorted(requested)),
            conversations=len(conversations),
            messages=len(messages),
        )
        return 0

    for message in messages:
        session.delete(message)
    for conversation in conversations:
        session.delete(conversation)
    session.commit()
    _print_summary(
        "[apply]",
        "delete-conversations",
        company_id=int(company.id),
        ids=",".join(str(conversation_id) for conversation_id in sorted(requested)),
        conversations=len(conversations),
        messages=len(messages),
    )
    return 0


def _dispatch(
    args: argparse.Namespace,
    session: Session,
    apply: bool,
    uploads_root: Path,
) -> int:
    command = args.command
    if command == "lock-user":
        return _cmd_lock_user(session, args, apply)
    if command == "reset-password":
        return _cmd_reset_password(session, args, apply)
    if command == "delete-user":
        return _cmd_delete_user(session, args, apply, uploads_root)
    if command == "delete-unreferenced-files":
        return _cmd_delete_unreferenced_files(session, args, apply, uploads_root)
    if command == "delete-conversations":
        return _cmd_delete_conversations(session, args, apply)
    print("错误：未知子命令", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    apply = bool(getattr(args, "apply", False))
    try:
        db_path = _db_path_from_arg(getattr(args, "db", None))
        uploads_root = _uploads_root(getattr(args, "uploads_dir", None))
    except (AdminOpsError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    if not db_path.is_file():
        print("错误：数据库文件不存在，未执行任何操作", file=sys.stderr)
        return 1

    engine = create_engine(
        f"{_SQLITE_PREFIX}{db_path}", connect_args={"check_same_thread": False}
    )
    try:
        with Session(engine, expire_on_commit=False) as session:
            try:
                return _dispatch(args, session, apply, uploads_root)
            except UnsafePathError:
                session.rollback()
                print(
                    "错误：存在不在上传目录内的文件，已拒绝并回滚，未做任何修改",
                    file=sys.stderr,
                )
                return 1
            except Exception:  # noqa: BLE001 - 任何异常都回滚，不打印内容
                session.rollback()
                print("错误：操作失败，已回滚，未做任何修改", file=sys.stderr)
                return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
