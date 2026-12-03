"""D19：用户协议/隐私政策的后端版本常量与文案。

前端 src/content/legal/config.ts 的 LEGAL_VERSION 必须与本文件一致（test_legal.py 校验）。
"""

from __future__ import annotations

LEGAL_VERSION = "2026-11-23"
LEGAL_UPDATED = "2026年11月23日"

LEGAL_AGREEMENT_REQUIRED_MESSAGE = "请先阅读并同意用户协议和隐私政策"
LEGAL_VERSION_STALE_MESSAGE = "协议版本已更新，请刷新页面后重试"


def consent_required(stored_version: str | None) -> bool:
    """存量版本与当前版本不同（含从未同意）时需要重新确认。"""
    return stored_version != LEGAL_VERSION
