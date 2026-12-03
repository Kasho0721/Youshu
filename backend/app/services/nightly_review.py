"""D32-4：夜间 DeepSeek 复核 AI 补全过的发票账目。

产品约定（owner 决定）：
- 复核**只标记、不改值**：发现问题时置 ``needs_review=True`` 并追加 ``review_notes``；
- 二维码字段可信：模型提示词里只发分类/摘要/金额等必要字段，**绝不发税号与发票号码**；
- 先跑确定性检查（不调用模型），再按 ≤20 条/批调用 ``settings.review_model``；
- 模型出错只记 warning，保留确定性结果继续下一批；日志只输出计数，不输出名称/金额。

脚本入口：``backend/scripts/nightly_review.py``（systemd ``xiaoqi-review.timer`` 每日 02:30）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Sequence

from sqlalchemy import or_
from sqlmodel import Session, select

from app.config import settings
from app.models import Company, LedgerEntry, utcnow
from app.services import llm
from app.services.tax_id import tax_id_checksum_ok

logger = logging.getLogger(__name__)

#: 单次模型调用最多复核多少条账目
MODEL_BATCH_SIZE = 20
#: 只复核最近多少天内创建的账目
REVIEW_WINDOW_DAYS = 7
#: review_notes 字段上限（与模型/接口保持一致）
_REVIEW_NOTES_LIMIT = 2000
_MONEY = Decimal("0.01")
#: 税率检查容差：绝对 0.05 元，或税额的 1%，取较大者
_RATE_ABS_TOLERANCE = Decimal("0.05")
_RATE_REL_TOLERANCE = Decimal("0.01")
_NIGHT_NOTE_PREFIX = "夜间复核："

# 确定性检查的问题文案（同时写入 review_notes）
PROBLEM_AMOUNT_MISMATCH = "金额 + 税额 ≠ 价税合计"
PROBLEM_TAX_RATE_MISMATCH = "税额与税率不符"
PROBLEM_TAX_ID_INVALID = "对方税号校验不通过"

_MODEL_SYSTEM = (
    "你是中国小微企业记账复核助手。用户会给出一批由发票自动补全的收支账目（已脱敏，"
    "不含税号与发票号码），只做合理性复核。逐条判断是否存在以下问题：\n"
    "1. 分类（category / expense_detail）与商品明细或对方单位明显不符；\n"
    "2. 收支方向（income=收入/销项，expense=支出/进项）与明细明显不符；\n"
    "3. 业务招待费与差旅餐饮费混淆；\n"
    "4. 金额相对明细明显不合理。\n"
    '只输出 JSON 对象：{"issues": [{"id": 账目id, "problem": "不超过40字的中文问题说明"}]}。'
    '没有问题时输出 {"issues": []}；只能使用给出的 id，不要输出任何其他文字。'
)


@dataclass
class ReviewSummary:
    """一轮夜间复核的计数（用于脚本输出与日志）。"""

    checked: int = 0
    flagged: int = 0
    model_calls: int = 0
    model_errors: int = 0


# ---------------------------------------------------------------------------
# 确定性检查
# ---------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal:
    """把数据库里的数值安全地转成 Decimal；非法值按 0 处理。"""
    if value is None or isinstance(value, bool):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):  # pragma: no cover - 防御性兜底
        return Decimal("0")


def _mentions_rail(entry: LedgerEntry) -> bool:
    """铁路电子客票：税额由规则计算，跳过「税额与税率不符」检查。"""
    texts: tuple[str | None, ...] = (
        entry.category,
        entry.item_summary,
        entry.note,
        entry.review_notes,
    )
    return any("铁路" in (text or "") for text in texts)


def deterministic_problems(entry: LedgerEntry) -> list[str]:
    """不调用模型的确定性检查；返回问题文案列表（空列表表示通过）。"""
    problems: list[str] = []
    amount = _decimal(entry.amount)
    tax_amount = _decimal(entry.tax_amount)
    total = _decimal(entry.total)
    tax_rate = _decimal(entry.tax_rate)

    if abs(amount + tax_amount - total) > _MONEY:
        problems.append(PROBLEM_AMOUNT_MISMATCH)

    rate_tolerance = max(_RATE_ABS_TOLERANCE, abs(tax_amount) * _RATE_REL_TOLERANCE)
    if tax_rate > 0 and abs(amount * tax_rate - tax_amount) > rate_tolerance:
        if not _mentions_rail(entry):
            problems.append(PROBLEM_TAX_RATE_MISMATCH)

    tax_id = (entry.counterparty_tax_id or "").strip()
    if tax_id and not tax_id_checksum_ok(tax_id):
        problems.append(PROBLEM_TAX_ID_INVALID)

    return problems


# ---------------------------------------------------------------------------
# 模型检查
# ---------------------------------------------------------------------------


def _money_text(value: Any) -> str:
    """金额以两位小数的字符串发给模型（不出现浮点误差）。"""
    return f"{_decimal(value):.2f}"


def build_model_messages(
    entries: Sequence[LedgerEntry],
    industries: dict[int, str],
) -> list[dict[str, Any]]:
    """构造模型提示词：只包含允许发送的字段（不含税号/发票号码/企业名称）。"""
    items = [
        {
            "id": int(entry.id),
            "direction": entry.direction,
            "counterparty_name": entry.counterparty_name,
            "item_summary": entry.item_summary,
            "category": entry.category,
            "expense_detail": entry.expense_detail,
            "amount": _money_text(entry.amount),
            "total": _money_text(entry.total),
            "industry": industries.get(int(entry.company_id), ""),
        }
        for entry in entries
    ]
    payload = json.dumps({"entries": items}, ensure_ascii=False)
    return [
        {"role": "system", "content": _MODEL_SYSTEM},
        {"role": "user", "content": payload},
    ]


def _coerce_entry_id(value: Any) -> int | None:
    """模型返回的 id 只接受整数或纯数字字符串；其余忽略。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


async def _model_issues(
    entries: Sequence[LedgerEntry],
    industries: dict[int, str],
    *,
    model: str,
) -> dict[int, list[str]]:
    """调用复核模型，返回 ``{entry_id: [问题文案]}``；只保留本批内的 id。"""
    messages = build_model_messages(entries, industries)
    data = await llm.chat_json(messages, model=model, timeout=60)
    if not isinstance(data, dict):
        raise ValueError("复核模型返回的 JSON 不是对象")
    raw_issues = data.get("issues", [])
    if not isinstance(raw_issues, list):
        raise ValueError("复核模型返回的 issues 不是数组")

    allowed_ids = {int(entry.id) for entry in entries}
    problems: dict[int, list[str]] = {}
    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        entry_id = _coerce_entry_id(item.get("id"))
        if entry_id is None or entry_id not in allowed_ids:
            continue
        problem = str(item.get("problem") or "").strip()
        if not problem:
            continue
        bucket = problems.setdefault(entry_id, [])
        if problem not in bucket:
            bucket.append(problem)
    return problems


# ---------------------------------------------------------------------------
# 选取 / 写回
# ---------------------------------------------------------------------------


def _select_entries(
    session: Session, *, now: datetime, limit: int
) -> list[LedgerEntry]:
    """选取需要复核的账目：最近 7 天、发票来源、AI 已完成、且未复核或复核后又被改过。"""
    cutoff = now - timedelta(days=REVIEW_WINDOW_DAYS)
    statement = (
        select(LedgerEntry)
        .where(
            LedgerEntry.source == "invoice",
            LedgerEntry.ai_status == "done",
            LedgerEntry.created_at >= cutoff,
            or_(
                LedgerEntry.ai_reviewed_at.is_(None),
                LedgerEntry.ai_reviewed_at < LedgerEntry.updated_at,
            ),
        )
        .order_by(LedgerEntry.created_at, LedgerEntry.id)
        .limit(limit)
    )
    return list(session.exec(statement).all())


def _industries(session: Session, entries: Sequence[LedgerEntry]) -> dict[int, str]:
    company_ids = {int(entry.company_id) for entry in entries}
    if not company_ids:
        return {}
    rows = session.exec(
        select(Company.id, Company.industry).where(Company.id.in_(company_ids))
    ).all()
    return {int(company_id): (industry or "") for company_id, industry in rows}


def _chunks(items: Sequence[LedgerEntry], size: int) -> Iterable[Sequence[LedgerEntry]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def append_night_note(existing: str, problems: Sequence[str]) -> str:
    """追加「夜间复核：……」，已存在的同一问题不重复追加，总长截到 2000 字。"""
    current = (existing or "").strip()
    fresh = [problem for problem in dict.fromkeys(problems) if problem not in current]
    if not fresh:
        return current[:_REVIEW_NOTES_LIMIT]
    line = _NIGHT_NOTE_PREFIX + "；".join(fresh)
    combined = f"{current}；{line}" if current else line
    return combined[:_REVIEW_NOTES_LIMIT]


async def review_entries(
    session: Session,
    *,
    now: datetime | None = None,
    limit: int = 200,
) -> ReviewSummary:
    """复核一批 AI 补全账目：先确定性检查，再（可选）调用复核模型。

    只标记 ``needs_review`` / ``review_notes``，不改任何账目数值；
    每个处理过的账目都会写 ``ai_reviewed_at``（不 bump ``updated_at``，避免被反复选中）。
    函数在结束时提交事务。
    """
    summary = ReviewSummary()
    moment = now or utcnow()
    if limit <= 0:
        logger.info("夜间复核跳过 checked=0（limit<=0）")
        return summary

    entries = _select_entries(session, now=moment, limit=limit)
    if not entries:
        logger.info("夜间复核完成 checked=0 flagged=0 model_calls=0 model_errors=0")
        return summary
    summary.checked = len(entries)

    problems_by_id: dict[int, list[str]] = {
        int(entry.id): deterministic_problems(entry) for entry in entries
    }

    if (settings.review_model or "").strip():
        review_model = settings.review_model.strip()
        industries = _industries(session, entries)
        for batch in _chunks(entries, MODEL_BATCH_SIZE):
            summary.model_calls += 1
            try:
                model_problems = await _model_issues(
                    batch, industries, model=review_model
                )
            except Exception as exc:  # noqa: BLE001 - 模型故障不能中断整轮复核
                summary.model_errors += 1
                logger.warning(
                    "夜间复核模型调用失败 entries=%s error=%s",
                    len(batch),
                    type(exc).__name__,
                )
                continue
            for entry in batch:
                bucket = problems_by_id[int(entry.id)]
                for problem in model_problems.get(int(entry.id), []):
                    if problem not in bucket:
                        bucket.append(problem)

    for entry in entries:
        entry_problems = problems_by_id.get(int(entry.id)) or []
        if entry_problems:
            summary.flagged += 1
            entry.needs_review = True
            entry.review_notes = append_night_note(entry.review_notes, entry_problems)
        entry.ai_reviewed_at = moment
        session.add(entry)
    session.commit()

    logger.info(
        "夜间复核完成 checked=%s flagged=%s model_calls=%s model_errors=%s",
        summary.checked,
        summary.flagged,
        summary.model_calls,
        summary.model_errors,
    )
    return summary