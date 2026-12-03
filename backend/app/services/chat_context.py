"""财税问答的【经营数据摘要】（D40-1）。

摘要只用**聚合数字**：不含对方名称、税号、发票号、备注、员工姓名等明细，
目的只是让模型知道本企业台账的大致规模，避免对「我的收入/税额/申报」类问题凭空编造。

口径全部复用首页/体检的既有函数（禁止另写一套）：
- `health_check.estimate_current_taxes`：本期增值税及附加、今年以来所得税；
- `health_check.quarter_bounds / month_bounds / entries_between / sum_amount`：本期的
  收入/支出金额与笔数（与 estimate_current_taxes 使用同一个判定周期）；
- `filing.next_deadlines / overdue_items`：最近申报截止与逾期情况。

`build_data_summary` 是纯函数（便于单测）；`load_data_summary` 负责读库，
任何异常都只记日志并返回 None，保证问答主流程不受影响。
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Sequence

from sqlmodel import Session

from app.models import Company, LedgerEntry
from app.services import filing, health_check
from app.services.vat_period import vat_judging_period

logger = logging.getLogger(__name__)

SUMMARY_HEADER = "【经营数据摘要】"
EMPTY_LEDGER_TEXT = f"{SUMMARY_HEADER}\n本企业尚未录入任何账目。"
MAX_SUMMARY_LENGTH = 450
_AI_PENDING_STATUSES = ("pending", "running")


def _money(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 - 摘要绝不因坏数据中断
        return Decimal("0")


def _fmt_money(value: Any) -> str:
    return f"{_money(value):,.2f}"


def _period_display(period_key: str, today: date) -> str:
    """把 estimate_current_taxes 的 period key（2026Q4 / 2026-10）变成中文期间。"""
    key = (period_key or "").strip()
    if "Q" in key:
        year, _, quarter = key.partition("Q")
        if year.isdigit() and quarter in {"1", "2", "3", "4"}:
            return f"{year}年第{quarter}季度"
    if "-" in key:
        year, _, month = key.partition("-")
        if year.isdigit() and month.isdigit():
            return f"{year}年{int(month)}月"
    if key:
        return key
    return f"{today.year}年第{(today.month - 1) // 3 + 1}季度"


def _sum_money(entries: Sequence[Any]) -> Decimal:
    return health_check.sum_amount(entries)


def _format_deadline(item: dict[str, Any]) -> str:
    tax_name = item.get("tax_name") or "纳税申报"
    period_label = item.get("period_label") or ""
    due = item.get("due_date")
    days_left = item.get("days_left")
    label = f"{tax_name}（{period_label}）" if period_label else str(tax_name)
    if due is None:
        return f"{label}：截止日待公布"
    due_text = due.isoformat() if hasattr(due, "isoformat") else str(due)
    if isinstance(days_left, int):
        if days_left >= 0:
            return f"{label}{due_text}，还剩 {days_left} 天"
        return f"{label}{due_text}，已逾期 {-days_left} 天"
    return f"{label}{due_text}"


def _format_overdue(item: dict[str, Any]) -> str:
    tax_name = item.get("tax_name") or "纳税申报"
    period_label = item.get("period_label") or ""
    label = f"{tax_name}（{period_label}）" if period_label else str(tax_name)
    days = int(item.get("overdue_days") or 0)
    return f"{label}已逾期 {days} 天"


def _fit_length(text: str) -> str:
    """总长度硬上限（正常数据远低于 450；异常长文案兜底截断）。"""
    if len(text) <= MAX_SUMMARY_LENGTH:
        return text
    return text[: MAX_SUMMARY_LENGTH - 1] + "…"


def build_data_summary(
    company: Any, entries: Sequence[LedgerEntry], today: date
) -> str:
    """根据本企业台账生成 ≤450 字的经营数据摘要（纯函数，供 prompt 使用）。"""
    entry_list = list(entries)
    if not entry_list:
        return EMPTY_LEDGER_TEXT

    taxes = health_check.estimate_current_taxes(company, entry_list, today)
    vat_period = vat_judging_period(company)
    if vat_period == "month":
        period_start, period_end = health_check.month_bounds(today)
    else:
        period_start, period_end = health_check.quarter_bounds(today)
    period_entries = health_check.entries_between(entry_list, period_start, period_end)
    period_income_entries = [
        entry for entry in period_entries if getattr(entry, "direction", "") == "income"
    ]
    period_expense_entries = [
        entry for entry in period_entries if getattr(entry, "direction", "") == "expense"
    ]
    income_amount = _sum_money(period_income_entries)
    expense_amount = _sum_money(period_expense_entries)

    income_tax = taxes.get("income_tax", {})
    income_tax_name = income_tax.get("name") or "企业所得税"
    lines = [
        f"{SUMMARY_HEADER}（截至{today.year}年{today.month}月{today.day}日，"
        "根据本企业已录入台账自动汇总，均为估算）",
        f"本期（{_period_display(taxes.get('period', ''), today)}）："
        f"收入 {_fmt_money(income_amount)} 元（{len(period_income_entries)} 笔）；"
        f"支出 {_fmt_money(expense_amount)} 元（{len(period_expense_entries)} 笔）",
        f"本期增值税及附加估算：{_fmt_money(taxes.get('vat_total', {}).get('amount', 0))} 元",
        f"今年以来：收入 {_fmt_money(income_tax.get('ytd_income_amount', 0))} 元；"
        f"支出 {_fmt_money(income_tax.get('ytd_expense_amount', 0))} 元；"
        f"利润 {_fmt_money(income_tax.get('ytd_profit', 0))} 元；"
        f"{income_tax_name}估算 {_fmt_money(income_tax.get('amount', 0))} 元",
    ]

    needs_review = sum(
        1 for entry in entry_list if bool(getattr(entry, "needs_review", False))
    )
    ai_pending = sum(
        1
        for entry in entry_list
        if (getattr(entry, "ai_status", "") or "") in _AI_PENDING_STATUSES
    )
    review_parts: list[str] = []
    if needs_review:
        review_parts.append(f"待核对账目 {needs_review} 笔")
    if ai_pending:
        review_parts.append(f"AI 识别中 {ai_pending} 笔")
    if review_parts:
        lines.append("；".join(review_parts))

    try:
        deadlines = list(filing.next_deadlines(company, today))[:2]
    except Exception:  # noqa: BLE001 - 申报日历异常不能拖垮摘要
        logger.exception("申报截止读取失败，摘要中省略截止信息")
        deadlines = []
    if deadlines:
        lines.append("最近申报截止：" + "；".join(_format_deadline(item) for item in deadlines))
    else:
        lines.append("最近申报截止：暂无")

    try:
        overdue = list(filing.overdue_items(company, today))
    except Exception:  # noqa: BLE001 - 逾期读取失败不能拖垮摘要
        logger.exception("逾期申报读取失败，摘要中按无逾期处理")
        overdue = []
    if not overdue:
        lines.append("逾期未申报：无")
    else:
        overdue_text = "；".join(_format_overdue(item) for item in overdue[:2])
        if len(overdue) > 2:
            overdue_text += f"（共 {len(overdue)} 项）"
        lines.append("逾期未申报：" + overdue_text)

    return _fit_length("\n".join(lines))


def load_data_summary(
    session: Session, company: Company, today: date
) -> str | None:
    """读本企业台账并生成摘要；任何异常只记日志，问答仍可继续。"""
    try:
        entries = health_check.list_company_entries(session, int(company.id))
        return build_data_summary(company, entries, today)
    except Exception:  # noqa: BLE001 - 摘要失败不能影响问答
        logger.exception(
            "企业数据摘要生成失败 company_id=%s", getattr(company, "id", None)
        )
        return None
