#!/usr/bin/env python
"""D32-4：夜间 DeepSeek 复核 AI 补全过的发票账目（systemd xiaoqi-review.timer 每日 02:30）。

用法（服务器上由 systemd 调用，也可手动运行）：
  /srv/xiaoqi/venv/bin/python /srv/xiaoqi/app/backend/scripts/nightly_review.py

REVIEW_MODEL 为空时不启用夜间复核：只打印一行日志并以 0 退出。
复核只标记不改值；日志只输出计数，不输出企业名、对方单位、发票号码或金额。
数据库路径来自 DB_URL（systemd Environment= 固定为 /srv/xiaoqi/data/app.db）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# 该脚本不提供 Web 服务，只需要加载 app.config 以便复用 LLM 配置；缺 JWT_SECRET 时
# 给一个进程内占位值（不打印、不落盘），避免手动运行时因未 source 环境文件而失败。
os.environ.setdefault("JWT_SECRET", "nightly-review-cli-local-only")

from sqlmodel import Session  # noqa: E402

from app import db  # noqa: E402
from app.config import settings  # noqa: E402
from app.models import LedgerEntry  # noqa: E402,F401 - 确保模型已注册
from app.services import nightly_review  # noqa: E402

logger = logging.getLogger("nightly_review")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if not (settings.review_model or "").strip():
        logger.info("夜间复核已跳过：未配置 REVIEW_MODEL")
        return 0

    try:
        with Session(db.engine) as session:
            summary = asyncio.run(nightly_review.review_entries(session))
    finally:
        db.engine.dispose()

    print(
        "夜间复核完成：检查 {checked} 条，标记 {flagged} 条，"
        "模型调用 {model_calls} 次，模型错误 {model_errors} 次".format(
            checked=summary.checked,
            flagged=summary.flagged,
            model_calls=summary.model_calls,
            model_errors=summary.model_errors,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())