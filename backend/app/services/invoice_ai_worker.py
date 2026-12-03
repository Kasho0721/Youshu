"""D32-2b：后台 AI 补全 worker（二维码优先入账的后续分析）。

产品约定：
- 二维码里读到的字段（``entry.qr_fields``）永远不被 AI 覆盖；
- AI 补全后账目进入「待核对」（``needs_review=True``），由用户确认；
- 服务以 ``uvicorn --workers 1`` 运行，因此进程内 asyncio 循环即可。

测试/脚本可通过 ``AI_WORKER_ENABLED=false`` 关闭后台循环，直接调用
``process_pending_once()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date as DateOnly
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from app import db
from app.config import settings
from app.models import Company, InvoiceFile, LedgerEntry, utcnow
from app.routers.ledger import LedgerEntryIn, _validated_values
from app.services import invoice_recognize, llm

logger = logging.getLogger(__name__)

#: 没有新通知时最多等多久再扫一次（秒）
SWEEP_SECONDS = 60
#: 失败重试上限；达到后不再自动重试
MAX_ATTEMPTS = 3
#: review_notes 字段上限（与模型/接口保持一致）
_REVIEW_NOTES_LIMIT = 2000
_MONEY = Decimal("0.01")
_AI_AMOUNT_MISMATCH_NOTE = (
    "AI 识别的价税合计与二维码不一致，已以二维码为准，请核对税额"
)

# 模块级事件：notify() 可在没有事件循环时安全调用（只置标志，不等待）。
_wake_event = asyncio.Event()


def notify() -> None:
    """有新账目待分析时唤醒循环；测试/非运行状态调用也安全。"""
    _wake_event.set()


def _as_utc(value: datetime) -> datetime:
    """SQLite 读出的 datetime 可能无时区；统一按 UTC 比较。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _qr_fields(entry: LedgerEntry) -> list[str]:
    stored = getattr(entry, "qr_fields", "") or ""
    return [name.strip() for name in stored.split(",") if name.strip()]


def _money(value: Any) -> Decimal:
    try:
        return Decimal(str(value)).quantize(_MONEY, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _tax_rate_from_fields(fields: dict[str, Any]) -> float:
    """结果里没有发票级税率时按前端口径从明细推断（首条非空税率）。"""
    top_level = fields.get("tax_rate")
    if top_level is not None:
        try:
            return float(top_level)
        except (TypeError, ValueError):
            return 0.0
    for item in fields.get("items") or []:
        if not isinstance(item, dict):
            continue
        rate = item.get("tax_rate")
        if rate is not None:
            try:
                return float(rate)
            except (TypeError, ValueError):
                continue
    # 明细里也没有税率时，用 AI 的金额/税额反推（保留 4 位小数）。
    amount = _decimal_or_none(fields.get("amount"))
    tax_amount = _decimal_or_none(fields.get("tax_amount"))
    if amount is not None and amount > 0 and tax_amount is not None:
        rate = (tax_amount / amount).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        return float(rate)
    return 0.0


def _item_summary(fields: dict[str, Any]) -> str:
    """与前端 ``itemSummary()`` 一致：明细名称顿号连接，否则发票类型/兜底。"""
    names = [
        str(item.get("name")).strip()
        for item in fields.get("items") or []
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    ]
    if names:
        return "、".join(names)[:500]
    return (str(fields.get("invoice_type") or "").strip() or "发票识别入账")[:500]


def _entry_date(value: Any, fallback: DateOnly) -> DateOnly:
    if isinstance(value, DateOnly):
        return value
    try:
        return DateOnly.fromisoformat(str(value))
    except (TypeError, ValueError):
        return fallback


# 前端 FIELD_LABELS / buildReviewNotes 的中文字段名（含后端特有字段）
_FIELD_LABELS: dict[str, str] = {
    "invoice_number": "发票号码",
    "date": "开票日期",
    "seller_name": "销售方",
    "seller_tax_id": "销售方税号",
    "buyer_name": "购买方",
    "buyer_tax_id": "购买方税号",
    "amount": "金额",
    "tax_rate": "税率",
    "tax_amount": "税额",
    "total": "价税合计",
    "invoice_type": "发票类型",
    "items": "发票明细",
    "total_in_words": "价税合计大写",
    "category": "分类",
    "expense_detail": "报销明细",
}


def _field_status_notes(field_status: dict[str, Any]) -> list[str]:
    """把 field_status 中 status=check 的项转成「字段中文名：原因」。"""
    notes: list[str] = []
    extra_keys = [key for key in field_status if key not in _FIELD_LABELS]
    for key in [*_FIELD_LABELS, *sorted(extra_keys)]:
        if key not in field_status:
            continue
        state = field_status.get(key)
        if isinstance(state, dict):
            status = str(state.get("status") or "")
            reason = str(state.get("reason") or "").strip()
        else:
            status = str(state or "")
            reason = ""
        if status != "check":
            continue
        notes.append(f"{_FIELD_LABELS.get(key, key)}：{reason or '请核对'}")
    return notes


def _truncate_notes(notes: str) -> str:
    return notes[:_REVIEW_NOTES_LIMIT]


def _append_note(existing: str, note: str) -> str:
    parts = [part for part in ((existing or "").strip(), note) if part]
    return _truncate_notes("；".join(parts))


def _review_notes_for(
    entry: LedgerEntry,
    result: invoice_recognize.RecognitionResult,
    merge_notes: list[str],
) -> str:
    parts: list[str] = []
    if _qr_fields(entry):
        parts.append("二维码已读取：发票号码、开票日期、价税合计/金额")
    else:
        parts.append("未识别到二维码，全部字段由 AI 识别")
    # 二维码字段可信：AI 对这些字段的「请核对」（如号码位数）不再提示
    qr_fields = set(_qr_fields(entry))
    parts.extend(
        _field_status_notes(
            {k: v for k, v in result.field_status.items() if k not in qr_fields}
        )
    )
    warnings = [str(warning).strip() for warning in result.warnings if str(warning).strip()]
    # 二维码发票在识别时必然查到「自己」：这不是重复入账，过滤掉这条误导性警告。
    if result.duplicate and result.duplicate.get("id") == entry.id:
        warnings = [
            warning for warning in warnings if "这张发票已入账" not in warning
        ]
    parts.extend(warnings)
    parts.extend(note for note in merge_notes if note)
    # 去重：识别警告与合并提示可能都提到「收支方向」，只保留第一条
    deduped: list[str] = []
    for part in parts:
        if "收支方向" in part and any("收支方向" in kept for kept in deduped):
            continue
        if part not in deduped:
            deduped.append(part)
    return _truncate_notes("；".join(deduped))


def _merge_result(
    entry: LedgerEntry,
    result: invoice_recognize.RecognitionResult,
    session: Session,
    company: Company,
) -> None:
    """把识别结果合并进账目；二维码字段保持原值，最后走正常入账校验/科目派生。"""
    fields = result.fields
    qr_fields = set(_qr_fields(entry))
    merge_notes: list[str] = []

    # 方向：二维码不含方向；AI 判断不了时保留暂定的支出并提示核对。
    if result.direction is None:
        direction = entry.direction or "expense"
        merge_notes.append("无法判断收支方向，请核对")
    else:
        direction = result.direction

    # 对方单位：支出取销售方，收入取购买方（与前端 buildConfirmPayload 一致）。
    if direction == "income":
        counterparty_name = str(fields.get("buyer_name") or "").strip()
        counterparty_tax_id = str(fields.get("buyer_tax_id") or "").strip()
    else:
        counterparty_name = str(fields.get("seller_name") or "").strip()
        counterparty_tax_id = str(fields.get("seller_tax_id") or "").strip()

    invoice_number = (
        entry.invoice_number
        if "invoice_number" in qr_fields
        else (str(fields.get("invoice_number") or "").strip() or None)
    )
    if "invoice_number" not in qr_fields and invoice_number:
        duplicate = invoice_recognize.find_duplicate_invoice(
            session, int(entry.company_id), invoice_number
        )
        if duplicate is not None and duplicate.id != entry.id:
            merge_notes.append(
                "可能与已入账发票重复（"
                + duplicate.date.isoformat()
                + "，"
                + f"{float(duplicate.total):,.2f}"
                + " 元），请核对"
            )
            # 同公司发票号唯一：保留本条账目但不写入重复号码，由用户核对后决定。
            invoice_number = None

    target_date = (
        entry.date
        if "date" in qr_fields
        else _entry_date(fields.get("date"), entry.date)
    )

    ai_amount = _decimal_or_none(fields.get("amount"))
    ai_tax_amount = _decimal_or_none(fields.get("tax_amount"))
    ai_total = _decimal_or_none(fields.get("total"))
    tax_amount = _money(ai_tax_amount or 0)
    tax_rate = _tax_rate_from_fields(fields)

    # 金额：二维码值固定，税额/税率取 AI；无二维码时全部取 AI。
    if "total" in qr_fields:
        total = _money(entry.total)
        amount = _money(total - tax_amount)
        if ai_total is not None and abs(ai_total - total) > Decimal("0.01"):
            merge_notes.append(_AI_AMOUNT_MISMATCH_NOTE)
    elif "amount" in qr_fields:
        amount = _money(entry.amount)
        total = _money(amount + tax_amount)
        if ai_amount is not None and abs(ai_amount - amount) > Decimal("0.01"):
            merge_notes.append(_AI_AMOUNT_MISMATCH_NOTE)
    else:
        amount = _money(ai_amount or 0)
        total = _money(ai_total or 0)

    category = str(fields.get("category") or "其他").strip() or "其他"
    expense_detail = (
        str(fields.get("expense_detail") or "").strip()
        if direction == "expense"
        else ""
    )

    review_notes = _review_notes_for(entry, result, merge_notes)
    payload = LedgerEntryIn(
        direction=direction,
        date=target_date.isoformat(),
        counterparty_name=counterparty_name,
        counterparty_tax_id=counterparty_tax_id,
        item_summary=_item_summary(fields),
        amount=float(amount),
        tax_rate=tax_rate,
        tax_amount=float(tax_amount),
        total=float(total),
        category=category,
        expense_detail=expense_detail,
        invoice_number=invoice_number,
        file_id=entry.file_id,
        note=entry.note or "",
        source=entry.source or "invoice",
        needs_review=True,
        review_notes=review_notes,
        claimant_id=entry.claimant_id,
    )
    # 复用正常入账路径：分类校验、金额归一、subject 由分类派生。
    values = _validated_values(payload, session, company)
    for field, value in values.items():
        setattr(entry, field, value)
    entry.needs_review = True
    entry.review_notes = review_notes
    entry.ai_status = "done"
    entry.updated_at = utcnow()


def _is_pending(entry: LedgerEntry) -> bool:
    status = (entry.ai_status or "").strip()
    if status == "pending":
        return True
    return status == "failed" and int(entry.ai_attempts or 0) < MAX_ATTEMPTS


def _pending_entry_ids(limit: int) -> list[int]:
    if limit <= 0:
        return []
    with Session(db.engine) as session:
        rows = session.exec(
            select(LedgerEntry.id)
            .where(
                or_(
                    LedgerEntry.ai_status == "pending",
                    and_(
                        LedgerEntry.ai_status == "failed",
                        LedgerEntry.ai_attempts < MAX_ATTEMPTS,
                    ),
                )
            )
            .order_by(LedgerEntry.created_at, LedgerEntry.id)
            .limit(limit)
        ).all()
    return [int(row) for row in rows]


def _mark_running(entry_id: int) -> datetime | None:
    """把待处理账目标成 running，返回标记时刻；不可处理时返回 None。"""
    try:
        with Session(db.engine) as session:
            entry = session.get(LedgerEntry, entry_id)
            if entry is None or not _is_pending(entry):
                return None
            started_at = utcnow()
            entry.ai_status = "running"
            session.add(entry)
            session.commit()
            return started_at
    except Exception as exc:  # noqa: BLE001 - 单条标记失败不能中断整轮
        logger.warning("AI 补全标记失败 entry_id=%s error=%s", entry_id, type(exc).__name__)
        return None


def _mark_failed(entry_id: int) -> None:
    """失败计数 +1；达到上限后转为人工补全。"""
    try:
        with Session(db.engine) as session:
            entry = session.get(LedgerEntry, entry_id)
            if entry is None:
                return
            entry.ai_attempts = int(entry.ai_attempts or 0) + 1
            entry.ai_status = "failed"
            if entry.ai_attempts >= MAX_ATTEMPTS:
                entry.needs_review = True
                entry.review_notes = "AI 分析失败，请手动补全"
            entry.updated_at = utcnow()
            session.add(entry)
            session.commit()
    except Exception as exc:  # noqa: BLE001 - 失败状态写入尽力而为
        logger.warning(
            "AI 失败状态写入失败 entry_id=%s error=%s", entry_id, type(exc).__name__
        )


def _read_entry_inputs(entry_id: int) -> tuple[int, str, bytes, list[str]] | None:
    """读取识别所需的企业/文件信息（不把 session 带去 await）。"""
    with Session(db.engine) as session:
        entry = session.get(LedgerEntry, entry_id)
        if entry is None:
            return None
        invoice_file = session.get(InvoiceFile, entry.file_id)
        if invoice_file is None:
            raise FileNotFoundError("associated invoice file is missing")
        path = Path(invoice_file.stored_path or "")
        if not path.is_file():
            raise FileNotFoundError("stored invoice file is missing")
        data = path.read_bytes()
        filename = (invoice_file.original_name or path.name).strip() or path.name
        return int(entry.company_id), filename, data, _qr_fields(entry)


async def _process_entry(entry_id: int, started_at: datetime) -> None:
    """处理单条账目；任何异常都转成 failed，绝不让循环退出。"""
    clock = time.monotonic()
    try:
        inputs = _read_entry_inputs(entry_id)
        if inputs is None:
            return
        company_id, filename, data, qr_fields = inputs
        with Session(db.engine) as session:
            company = session.get(Company, company_id)
            if company is None:
                raise RuntimeError("company is missing")
            _parsed, result = await invoice_recognize.recognize_invoice(
                data, filename=filename, company=company, session=session
            )

        with Session(db.engine) as session:
            entry = session.get(LedgerEntry, entry_id)
            if entry is None:
                return
            if _as_utc(entry.updated_at) > _as_utc(started_at):
                # 用户已通过 PUT 保存过：不覆盖，只结束状态并追加说明。
                entry.ai_status = "done"
                entry.review_notes = _append_note(
                    entry.review_notes, "AI 分析期间账目已被手动修改，AI 结果未覆盖"
                )
                entry.updated_at = utcnow()
                session.add(entry)
                session.commit()
                logger.info(
                    "AI 补全跳过（已手动修改） entry_id=%s ms=%s qr_fields=%s",
                    entry_id,
                    int(round((time.monotonic() - clock) * 1000)),
                    ",".join(qr_fields),
                )
                return
            _merge_result(entry, result, session, company)
            session.add(entry)
            session.commit()

        logger.info(
            "AI 补全完成 entry_id=%s ms=%s qr_fields=%s",
            entry_id,
            int(round((time.monotonic() - clock) * 1000)),
            ",".join(qr_fields),
        )
    except Exception as exc:  # noqa: BLE001 - 单条失败不能中断整轮
        # 只记录账目 id 与异常类型，绝不记录发票号码/名称/金额。
        logger.warning("AI 补全失败 entry_id=%s error=%s", entry_id, type(exc).__name__)
        _mark_failed(entry_id)


async def process_pending_once(limit: int = 20) -> int:
    """处理一轮待补全账目（逐条串行），返回实际尝试处理的条数。"""
    entry_ids = _pending_entry_ids(limit)
    processed = 0
    for entry_id in entry_ids:
        started_at = _mark_running(entry_id)
        if started_at is None:
            continue
        processed += 1
        await _process_entry(entry_id, started_at)
    return processed


def _reset_running_entries() -> int:
    """启动时把上次进程崩溃遗留的 running 重置为 pending。"""
    with Session(db.engine) as session:
        entries = list(
            session.exec(
                select(LedgerEntry).where(LedgerEntry.ai_status == "running")
            ).all()
        )
        for entry in entries:
            entry.ai_status = "pending"
            session.add(entry)
        if entries:
            session.commit()
    return len(entries)


async def start() -> asyncio.Task[None] | None:
    """lifespan 启动：重置 stuck 状态；启用时创建后台任务并返回（关闭时返回 None）。"""
    reset_count = _reset_running_entries()
    if reset_count:
        logger.info("AI worker 启动：重置中断任务 entries=%s", reset_count)
    if not settings.ai_worker_enabled:
        return None
    notify()
    return asyncio.create_task(run_forever(), name="invoice-ai-worker")


async def run_forever() -> None:
    """等待通知或 60 秒后扫一轮；任何异常都只记录，循环永不退出。"""
    while True:
        try:
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=SWEEP_SECONDS)
            except asyncio.TimeoutError:
                pass
            _wake_event.clear()
            await process_pending_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 循环必须一直活着
            logger.warning("AI 后台 worker 异常 error=%s", type(exc).__name__)