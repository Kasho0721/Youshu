#!/usr/bin/env python
"""清理超过 N 天且没有任何账目引用的发票文件（原件 + 预览/缩略图 sidecar + InvoiceFile 行）。

用法（部署在 backup.sh 中，也可手动运行）：
  /srv/xiaoqi/venv/bin/python backend/scripts/cleanup_uploads.py \
      --db /srv/xiaoqi/data/app.db \
      --uploads-dir /srv/xiaoqi/data/uploads \
      --days 7 [--dry-run]

只输出清理数量，不输出文件名、发票内容或任何密钥。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# 该脚本不提供 Web 服务，只需要加载 app.config 以复用识别服务；缺 JWT_SECRET 时
# 给一个进程内占位值（不打印、不落盘），避免一键脚本因未 source 环境文件而失败。
os.environ.setdefault("JWT_SECRET", "cleanup-uploads-cli-local-only")

from sqlalchemy import create_engine  # noqa: E402
from sqlmodel import Session  # noqa: E402

from app.models import InvoiceFile  # noqa: E402,F401 - 确保模型已注册
from app.services.invoice_recognize import cleanup_unreferenced_files  # noqa: E402


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="清理超过指定天数且未被台账引用的发票文件",
    )
    parser.add_argument("--db", required=True, help="SQLite 数据库文件路径")
    parser.add_argument("--uploads-dir", required=True, help="上传文件根目录")
    parser.add_argument("--days", type=int, default=7, help="保留天数（默认 7）")
    parser.add_argument(
        "--dry-run", action="store_true", help="只统计，不删除文件或数据库记录"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    db_path = Path(args.db).expanduser().resolve()
    uploads_dir = Path(args.uploads_dir).expanduser().resolve()
    if not db_path.is_file():
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        return 1
    if args.days < 0:
        print("--days 不能为负数", file=sys.stderr)
        return 2

    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    try:
        with Session(engine) as session:
            removed = cleanup_unreferenced_files(
                session,
                days=args.days,
                dry_run=bool(args.dry_run),
            )
    finally:
        engine.dispose()

    suffix = "（dry-run，未删除）" if args.dry_run else ""
    print(f"清理未入账文件 {removed} 个{suffix}")
    if not uploads_dir.is_dir():
        # 目录不存在不影响数据库/行清理；只提示，不当作失败。
        print(f"[提示] 上传目录不存在：{uploads_dir}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
