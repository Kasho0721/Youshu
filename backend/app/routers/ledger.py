"""收支台账接口：识别结果确认入账 / 手动记账 / 查询 / 编辑 / 删除。"""

from __future__ import annotations

import calendar
import logging
import re
from datetime import date as DateOnly
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import get_session
from app.models import Company, Employee, InvoiceFile, LedgerEntry, User, utcnow
from app.services import (
    account_suggest,
    health_check,
    invoice_recognize,
    rate_limit,
    reimbursement,
)
from app.services.categories import (
    EXPENSE_CATEGORIES,
    EXPENSE_SUBJECTS,
    categories_for_direction,
    category_business_tag,
    category_subject_name,
    income_categories_for,
    income_groups_for,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["台账"])

_COMPANY_REQUIRED_MESSAGE = "请先完善企业资料，再来记账"
_ENTRY_NOT_FOUND_MESSAGE = "账目不存在"
_FILE_NOT_FOUND_MESSAGE = "关联的发票文件不存在"
_INCOME_CATEGORY_MESSAGE = "收入分类不正确，请从列表中选择"
_EXPENSE_CATEGORY_MESSAGE = "支出分类不正确，请从列表中选择"
_DATE_MESSAGE = "日期格式应为 YYYY-MM-DD"
_MONTH_MESSAGE = "月份格式应为 YYYY-MM"
_START_DATE_MESSAGE = "开始日期格式应为 YYYY-MM-DD"
_END_DATE_MESSAGE = "结束日期格式应为 YYYY-MM-DD"
_RANGE_PAIR_MESSAGE = "开始日期和结束日期需同时提供"
_RANGE_ORDER_MESSAGE = "开始日期不能晚于结束日期"
_DUPLICATE_MESSAGE = "该发票已入账，如仍需入账请确认覆盖"
_NEGATIVE_AMOUNT_MESSAGE = "金额不能为负数"
_TAX_ID_MESSAGE = "对方税号需为 18 位数字或大写字母"
_CLAIMANT_MESSAGE = "报销人不存在，请从名单中选择"
_EXPENSE_DETAIL_MESSAGE = "报销明细不正确，请从列表中选择"
_AI_STATUS_LIMIT = 50
_AI_STATUS_LIMIT_MESSAGE = "一次最多查询 50 个账目"
_AI_STATUS_IDS_MESSAGE = "账目编号格式不正确"

_TAX_ID_PATTERN = re.compile(r"^[0-9A-Z]{18}$")
_MONTH_PATTERN = re.compile(r"^(\d{4})-(\d{2})$")
_MONEY = Decimal("0.01")


class LedgerEntryIn(BaseModel):
    direction: Literal["income", "expense"]
    date: str
    counterparty_name: str = Field(default="", max_length=200)
    counterparty_tax_id: str = Field(default="", max_length=64)
    item_summary: str = Field(default="", max_length=500)
    amount: float = 0
    tax_rate: float = 0
    tax_amount: float = 0
    total: float = 0
    category: str = Field(default="其他", max_length=32)
    # D31：报销明细末级路径；支出生效，收入忽略并清空
    expense_detail: str = Field(default="", max_length=48)
    invoice_number: str | None = Field(default=None, max_length=64)
    file_id: str | None = Field(default=None, max_length=64)
    note: str = Field(default="", max_length=2000)
    source: Literal["invoice", "manual"] = "manual"
    # D8 check 9：识别结果仍有「请核对」字段时置 True，review_notes 记录待核对项与原因
    needs_review: bool = False
    review_notes: str = Field(default="", max_length=2000)
    override_duplicate: bool = False
    # 报销人（员工名单 id）；只对支出生效，收入一律置空
    claimant_id: int | None = None


class LedgerEntryOut(BaseModel):
    id: int
    direction: str
    date: str
    counterparty_name: str
    counterparty_tax_id: str
    item_summary: str
    amount: float
    tax_rate: float
    tax_amount: float
    total: float
    category: str
    # D31：报销明细末级路径（收入恒为空）
    expense_detail: str = ""
    # ALGO-4：准则科目与主营/其他业务标注（由后端按分类派生）
    subject: str
    business_tag: str
    invoice_number: str | None
    file_id: str | None
    # D14：前端发票查看器头部展示原始文件名/类型；绝不暴露 stored_path
    file_name: str | None = None
    file_type: str | None = None
    note: str
    source: str
    needs_review: bool
    review_notes: str
    # D32：AI 分析状态（pending | running | done | failed）与二维码来源字段名
    ai_status: str = "done"
    qr_fields: list[str] = Field(default_factory=list)
    claimant_id: int | None = None
    claimant_name: str | None = None
    claimant_no: str | None = None
    created_at: datetime
    updated_at: datetime


class LedgerListOut(BaseModel):
    items: list[LedgerEntryOut]
    totals: dict[str, float | int]
    month: str | None


class LedgerAiStatusOut(BaseModel):
    """D32：后台 AI 补全状态轮询返回项。"""

    id: int
    ai_status: str


def _require_company(session: Session, user: User) -> Company:
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_COMPANY_REQUIRED_MESSAGE,
        )
    return company


def _current_company(session: Session, user: User) -> Company | None:
    """当前用户的企业；还没建企业时返回 None（分类/建议接口回退兜底列表，不报错）。"""
    return session.exec(select(Company).where(Company.user_id == user.id)).first()


def _parse_entry_date(value: str) -> DateOnly | None:
    text = (value or "").strip()
    try:
        return DateOnly.fromisoformat(text)
    except ValueError:
        return None


def _parse_month(month: str) -> tuple[DateOnly, DateOnly]:
    match = _MONTH_PATTERN.fullmatch((month or "").strip())
    if match is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_MONTH_MESSAGE
        )
    year, month_number = int(match.group(1)), int(match.group(2))
    if not 1 <= month_number <= 12:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_MONTH_MESSAGE
        )
    start = DateOnly(year, month_number, 1)
    last_day = calendar.monthrange(year, month_number)[1]
    end = DateOnly(year, month_number, last_day)
    return start, end


def _parse_filter_date(value: str | None, message: str) -> DateOnly | None:
    if not value:
        return None
    try:
        return DateOnly.fromisoformat(value.strip())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=message
        )


def _money(value: float) -> Decimal:
    try:
        return Decimal(str(value)).quantize(_MONEY)
    except (InvalidOperation, ValueError):  # pragma: no cover - pydantic 已保证是 float
        return Decimal("0.00")


def _normalize_tax_rate(value: float) -> Decimal:
    rate = value
    if rate > 1:
        rate = rate / 100  # 允许前端传 13 表示 13%
    rate = max(0.0, min(rate, 1.0))
    return Decimal(str(rate)).quantize(Decimal("0.0001"))


def _find_entry(session: Session, company_id: int, entry_id: int) -> LedgerEntry:
    entry = session.get(LedgerEntry, entry_id)
    if entry is None or entry.company_id != company_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_ENTRY_NOT_FOUND_MESSAGE
        )
    return entry


def _check_file(session: Session, company_id: int, file_id: str | None) -> str | None:
    if not file_id:
        return None
    invoice_file = session.get(InvoiceFile, file_id)
    if invoice_file is None or invoice_file.company_id != company_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND_MESSAGE
        )
    return invoice_file.id


def _check_claimant(
    session: Session, company_id: int, direction: str, claimant_id: int | None
) -> int | None:
    """支出的报销人必须是本企业名单里的人；收入不记录报销人。"""
    if direction != "expense" or claimant_id is None:
        return None
    employee = session.get(Employee, claimant_id)
    if employee is None or employee.company_id != company_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_CLAIMANT_MESSAGE
        )
    return int(employee.id)


def _claimant_for(session: Session, entry: LedgerEntry) -> Employee | None:
    if entry.claimant_id is None:
        return None
    return session.get(Employee, entry.claimant_id)


def _find_duplicate(
    session: Session, company_id: int, invoice_number: str | None, *, exclude_id: int | None = None
) -> LedgerEntry | None:
    number = (invoice_number or "").strip()
    if not number:
        return None
    entry = session.exec(
        select(LedgerEntry).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.invoice_number == number,
        )
    ).first()
    if entry is not None and exclude_id is not None and entry.id == exclude_id:
        return None
    return entry


def _validated_values(
    payload: LedgerEntryIn, session: Session, company: Company
) -> dict:
    entry_date = _parse_entry_date(payload.date)
    if entry_date is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_DATE_MESSAGE
        )
    category = (payload.category or "").strip()
    expense_detail = (payload.expense_detail or "").strip()
    if payload.direction == "income":
        # 收入没有报销明细；即使客户端传了也忽略并清空
        expense_detail = ""
        if category not in categories_for_direction("income"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=_INCOME_CATEGORY_MESSAGE,
            )
    elif expense_detail:
        detail_reason = reimbursement.excluded_reason(expense_detail)
        if detail_reason is None and reimbursement.category_for_detail(expense_detail) is None:
            detail_reason = _EXPENSE_DETAIL_MESSAGE
        if detail_reason is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=detail_reason,
            )
        # 明细是唯一事实来源：从映射派生分类，忽略 payload.category
        category = reimbursement.category_for_detail(expense_detail) or ""
    elif category not in categories_for_direction("expense"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_EXPENSE_CATEGORY_MESSAGE,
        )
    tax_id = re.sub(r"\s+", "", payload.counterparty_tax_id or "").upper()
    if tax_id and not _TAX_ID_PATTERN.fullmatch(tax_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_TAX_ID_MESSAGE
        )
    for value in (payload.amount, payload.tax_amount, payload.total):
        if value < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=_NEGATIVE_AMOUNT_MESSAGE,
            )
    return {
        "direction": payload.direction,
        "date": entry_date,
        "counterparty_name": (payload.counterparty_name or "").strip(),
        "counterparty_tax_id": tax_id,
        "item_summary": (payload.item_summary or "").strip(),
        "amount": _money(payload.amount),
        "tax_rate": _normalize_tax_rate(payload.tax_rate),
        "tax_amount": _money(payload.tax_amount),
        "total": _money(payload.total),
        "category": category,
        "expense_detail": expense_detail,
        "subject": category_subject_name(category),
        "invoice_number": (payload.invoice_number or "").strip() or None,
        "file_id": _check_file(session, int(company.id), payload.file_id),
        "note": (payload.note or "").strip(),
        "source": payload.source,
        "needs_review": bool(payload.needs_review),
        "review_notes": (payload.review_notes or "").strip(),
        "claimant_id": _check_claimant(
            session, int(company.id), payload.direction, payload.claimant_id
        ),
    }


_FILE_TYPE_BY_EXTENSION = {
    "pdf": "PDF",
    "ofd": "OFD",
    "xml": "XML",
    "jpg": "JPG",
    "jpeg": "JPG",
    "png": "PNG",
    "webp": "WEBP",
    "gif": "GIF",
}


def _file_type_for(invoice_file: InvoiceFile) -> str | None:
    """从原文件名/ MIME 推导大写扩展名（PDF/OFD/JPG…）。"""
    suffix = Path(invoice_file.original_name or "").suffix.lower().lstrip(".")
    if not suffix:
        mime = (invoice_file.mime or "").split(";")[0].strip().lower()
        if mime.startswith("image/"):
            suffix = mime.split("/", 1)[1]
        elif mime == "application/pdf":
            suffix = "pdf"
    if not suffix:
        return None
    return _FILE_TYPE_BY_EXTENSION.get(suffix, suffix.upper())


def _invoice_file_for(session: Session, file_id: str | None) -> InvoiceFile | None:
    if not file_id:
        return None
    return session.get(InvoiceFile, file_id)


def _entry_subject(entry: LedgerEntry) -> str:
    """旧行可能没有 subject（迁移前写入），按分类即时派生。"""
    stored = (getattr(entry, "subject", "") or "").strip()
    return stored or category_subject_name(entry.category)


def _entry_qr_fields(entry: LedgerEntry) -> list[str]:
    """把存的逗号分隔字段名还原成列表（空串 → []）。"""
    stored = getattr(entry, "qr_fields", "") or ""
    return [name.strip() for name in stored.split(",") if name.strip()]


def _entry_ai_status(entry: LedgerEntry) -> str:
    """旧行迁移前可能读不到状态；缺省按已完成处理。"""
    return (getattr(entry, "ai_status", "") or "").strip() or "done"


def _entry_out(
    entry: LedgerEntry,
    invoice_file: InvoiceFile | None = None,
    claimant: Employee | None = None,
) -> LedgerEntryOut:
    file_name = None
    file_type = None
    if invoice_file is not None:
        file_name = (invoice_file.original_name or "").strip() or None
        file_type = _file_type_for(invoice_file)
    subject = _entry_subject(entry)
    return LedgerEntryOut(
        id=int(entry.id),
        direction=entry.direction,
        date=entry.date.isoformat(),
        counterparty_name=entry.counterparty_name,
        counterparty_tax_id=entry.counterparty_tax_id,
        item_summary=entry.item_summary,
        amount=float(entry.amount),
        tax_rate=float(entry.tax_rate),
        tax_amount=float(entry.tax_amount),
        total=float(entry.total),
        category=entry.category,
        expense_detail=getattr(entry, "expense_detail", "") or "",
        subject=subject,
        business_tag=category_business_tag(entry.category),
        invoice_number=entry.invoice_number,
        file_id=entry.file_id,
        file_name=file_name,
        file_type=file_type,
        note=entry.note,
        source=entry.source,
        needs_review=bool(entry.needs_review),
        review_notes=entry.review_notes,
        ai_status=_entry_ai_status(entry),
        qr_fields=_entry_qr_fields(entry),
        claimant_id=entry.claimant_id,
        claimant_name=claimant.name if claimant is not None else None,
        claimant_no=claimant.employee_no if claimant is not None else None,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


@router.post("/ledger", response_model=LedgerEntryOut)
def create_ledger_entry(
    payload: LedgerEntryIn,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> LedgerEntryOut:
    """确认发票入账或手动记一笔；重复发票号未 override 时 409。"""
    company = _require_company(session, current_user)
    values = _validated_values(payload, session, company)
    duplicate = _find_duplicate(session, int(company.id), values["invoice_number"])
    if duplicate is not None:
        if not payload.override_duplicate:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=_DUPLICATE_MESSAGE
            )
        # 覆盖语义：同公司同发票号唯一，用新数据覆盖已有账目而不是插入第二条
        now = utcnow()
        for field, value in values.items():
            setattr(duplicate, field, value)
        duplicate.updated_at = now
        session.add(duplicate)
        session.commit()
        session.refresh(duplicate)
        return _entry_out(
            duplicate,
            _invoice_file_for(session, duplicate.file_id),
            _claimant_for(session, duplicate),
        )

    now = utcnow()
    entry = LedgerEntry(
        company_id=int(company.id), created_at=now, updated_at=now, **values
    )
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return _entry_out(
        entry, _invoice_file_for(session, entry.file_id), _claimant_for(session, entry)
    )


@router.get("/ledger/categories")
def get_ledger_categories(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """本公司收入分类（按行业）/ 支出分类（扁平列表 + 按准则科目分组）。"""

    def groups(subjects) -> list[dict[str, object]]:
        return [
            {
                "subject": subject.name,
                "business_tag": subject.business_tag,
                "description": subject.description,
                "categories": list(subject.categories),
            }
            for subject in subjects
        ]

    company = _current_company(session, current_user)
    default_group = (
        (getattr(company, "default_expense_group", "") or "").strip()
        if company is not None
        else ""
    )
    if default_group not in ("管理费用", "销售费用"):
        default_group = "管理费用"
    return {
        "income": list(income_categories_for(company)),
        "expense": list(EXPENSE_CATEGORIES),
        "income_groups": groups(income_groups_for(company)),
        "expense_groups": groups(EXPENSE_SUBJECTS),
        "reimbursement": {
            "enabled": bool(
                getattr(company, "reimbursement_detail_enabled", False)
            ),
            "default_group": default_group,
            "tree": reimbursement.REIMBURSEMENT_TREE,
        },
    }


@router.get("/ledger/ai-status", response_model=list[LedgerAiStatusOut])
def get_ledger_ai_status(
    ids: str = Query(description="逗号分隔的账目 id，最多 50 个"),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[LedgerAiStatusOut]:
    """D32：批量查询本公司账目的 AI 补全状态（前端在有待分析账目时轮询）。"""
    company = _require_company(session, current_user)
    raw_ids = [part.strip() for part in (ids or "").split(",") if part.strip()]
    if len(raw_ids) > _AI_STATUS_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_AI_STATUS_LIMIT_MESSAGE,
        )
    parsed_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_ids:
        try:
            entry_id = int(raw)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=_AI_STATUS_IDS_MESSAGE,
            )
        if entry_id in seen:
            continue
        seen.add(entry_id)
        parsed_ids.append(entry_id)
    if not parsed_ids:
        return []
    rows = session.exec(
        select(LedgerEntry.id, LedgerEntry.ai_status).where(
            LedgerEntry.company_id == company.id,
            LedgerEntry.id.in_(parsed_ids),
        )
    ).all()
    status_by_id = {int(entry_id): (ai_status or "done") for entry_id, ai_status in rows}
    return [
        LedgerAiStatusOut(id=entry_id, ai_status=status_by_id[entry_id])
        for entry_id in parsed_ids
        if entry_id in status_by_id
    ]


class LedgerSuggestIn(BaseModel):
    direction: Literal["income", "expense"]
    item_summary: str = Field(default="", max_length=200)
    counterparty_name: str = Field(default="", max_length=100)
    amount: float | None = Field(default=None, ge=0)
    tax_rate: float | None = Field(default=None, ge=0, le=1)
    items: list[str] = Field(default_factory=list)


class LedgerSuggestionOut(BaseModel):
    category: str
    subject: str
    business_tag: str
    reason: str


class LedgerSuggestOut(BaseModel):
    suggestion: LedgerSuggestionOut | None
    source: str = "qwen"
    latency_ms: int = 0


@router.post("/ledger/suggest-account", response_model=LedgerSuggestOut)
async def suggest_ledger_account(
    payload: LedgerSuggestIn,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> LedgerSuggestOut:
    """Qwen 实时科目建议：只建议、不落账；超时/非法输出返回 suggestion=null。

    收入候选分类只来自本公司行业列表（见 categories.catalog_text）。
    """
    company = _current_company(session, current_user)
    rate_limit.enforce(
        "ai:suggest", str(current_user.id), limit=30, window_seconds=600
    )
    items = [
        item.strip()[:50]
        for item in payload.items[:10]
        if isinstance(item, str) and item.strip()
    ]
    outcome = await account_suggest.suggest_category_detailed(
        direction=payload.direction,
        company=company,
        item_summary=(payload.item_summary or "").strip()[:200],
        counterparty_name=(payload.counterparty_name or "").strip()[:100],
        amount=payload.amount,
        tax_rate=payload.tax_rate,
        items=items,
    )
    suggestion = (
        LedgerSuggestionOut(**outcome.suggestion)
        if outcome.suggestion is not None
        else None
    )
    return LedgerSuggestOut(
        suggestion=suggestion, source="qwen", latency_ms=outcome.latency_ms
    )


@router.get("/ledger", response_model=LedgerListOut)
def list_ledger_entries(
    month: str | None = Query(default=None, description="YYYY-MM"),
    start: str | None = Query(default=None, description="YYYY-MM-DD"),
    end: str | None = Query(default=None, description="YYYY-MM-DD"),
    direction: Literal["income", "expense"] | None = Query(default=None),
    category: str | None = Query(default=None, description="精确匹配分类"),
    subject: str | None = Query(default=None, description="精确匹配准则科目"),
    expense_detail: str | None = Query(
        default=None, description="精确匹配报销明细完整路径"
    ),
    expense_detail_prefix: str | None = Query(
        default=None, description="按 / 边界匹配报销明细前缀（含自身）"
    ),
    counterparty: str | None = Query(
        default=None, description="精确匹配对方单位名称或税号"
    ),
    counterparty_empty: bool = Query(
        default=False, description="只看未填写对方单位的账目"
    ),
    claimant_id: int | None = Query(default=None, description="仅该报销人的账目"),
    needs_review: bool = Query(default=False, description="仅待核对账目"),
    invoice_only: bool = Query(
        default=False, description="仅发票口径账目（source=invoice 或带发票号码）"
    ),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> LedgerListOut:
    """按月份/日期区间/方向/分类/科目/对方单位/待核对筛选台账：日期倒序 + 过滤后的收支合计。"""
    company = _require_company(session, current_user)
    start_date = _parse_filter_date(start, _START_DATE_MESSAGE)
    end_date = _parse_filter_date(end, _END_DATE_MESSAGE)
    if (start_date is None) != (end_date is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_RANGE_PAIR_MESSAGE,
        )
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_RANGE_ORDER_MESSAGE,
        )
    entries = list(
        session.exec(
            select(LedgerEntry)
            .where(LedgerEntry.company_id == company.id)
            .order_by(LedgerEntry.date.desc(), LedgerEntry.id.desc())
        ).all()
    )
    if month:
        month_start, month_end = _parse_month(month)
        entries = [
            entry for entry in entries if month_start <= entry.date <= month_end
        ]
    if start_date is not None and end_date is not None:
        entries = [
            entry for entry in entries if start_date <= entry.date <= end_date
        ]
    if category is not None:
        category_value = category.strip()
        entries = [entry for entry in entries if entry.category == category_value]
    if subject is not None:
        subject_value = subject.strip()
        entries = [entry for entry in entries if _entry_subject(entry) == subject_value]
    if expense_detail is not None:
        detail_value = expense_detail.strip()
        entries = [
            entry
            for entry in entries
            if (getattr(entry, "expense_detail", "") or "").strip() == detail_value
        ]
    if expense_detail_prefix is not None:
        prefix_value = expense_detail_prefix.strip().rstrip("/")
        if prefix_value:
            entries = [
                entry
                for entry in entries
                if (
                    detail := (getattr(entry, "expense_detail", "") or "").strip()
                )
                == prefix_value
                or detail.startswith(prefix_value + "/")
            ]
    if counterparty is not None:
        counterparty_value = counterparty.strip()
        entries = [
            entry
            for entry in entries
            if (entry.counterparty_name or "").strip() == counterparty_value
            or (entry.counterparty_tax_id or "").strip() == counterparty_value
        ]
    if counterparty_empty:
        entries = [
            entry for entry in entries if not (entry.counterparty_name or "").strip()
        ]
    if claimant_id is not None:
        entries = [entry for entry in entries if entry.claimant_id == claimant_id]
    # D29：待核对筛选跨全部日期，与其余筛选同口径叠加（不隐式限制月份）
    if needs_review:
        entries = [entry for entry in entries if bool(entry.needs_review)]
    # D30：只看发票口径（与 totals.invoice_count 共用 is_invoice_entry，先过滤再算合计）
    if invoice_only:
        entries = [entry for entry in entries if health_check.is_invoice_entry(entry)]

    # 合计反映全部筛选（含 needs_review/direction/invoice_only）：列表只剩支出时，收入合计为 0、结余为负支出。
    if direction:
        entries = [entry for entry in entries if entry.direction == direction]
    invoice_count = sum(1 for entry in entries if health_check.is_invoice_entry(entry))
    income_total = sum(
        (entry.total for entry in entries if entry.direction == "income"),
        Decimal("0"),
    )
    expense_total = sum(
        (entry.total for entry in entries if entry.direction == "expense"),
        Decimal("0"),
    )
    # 结余 = 收入 - 支出（Decimal 计算，2 位小数；结余可能为负）
    balance = (income_total - expense_total).quantize(_MONEY)
    file_ids = {entry.file_id for entry in entries if entry.file_id}
    invoice_files: dict[str, InvoiceFile] = {}
    if file_ids:
        invoice_files = {
            invoice_file.id: invoice_file
            for invoice_file in session.exec(
                select(InvoiceFile).where(InvoiceFile.id.in_(file_ids))
            ).all()
        }
    claimants = {
        int(employee.id): employee
        for employee in session.exec(
            select(Employee).where(Employee.company_id == company.id)
        ).all()
    }
    return LedgerListOut(
        items=[
            _entry_out(
                entry,
                invoice_files.get(entry.file_id),
                claimants.get(entry.claimant_id) if entry.claimant_id is not None else None,
            )
            for entry in entries
        ],
        totals={
            "income": float(income_total),
            "expense": float(expense_total),
            "balance": float(balance),
            "count": len(entries),
            "invoice_count": invoice_count,
        },
        month=month,
    )


@router.put("/ledger/{entry_id}", response_model=LedgerEntryOut)
def update_ledger_entry(
    entry_id: int,
    payload: LedgerEntryIn,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> LedgerEntryOut:
    """编辑本公司账目；改成别的已入账发票号会 409。"""
    company = _require_company(session, current_user)
    entry = _find_entry(session, int(company.id), entry_id)
    values = _validated_values(payload, session, company)
    duplicate = _find_duplicate(
        session, int(company.id), values["invoice_number"], exclude_id=entry.id
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_DUPLICATE_MESSAGE
        )
    for field, value in values.items():
        setattr(entry, field, value)
    entry.updated_at = utcnow()
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return _entry_out(
        entry, _invoice_file_for(session, entry.file_id), _claimant_for(session, entry)
    )


@router.delete("/ledger/{entry_id}")
def delete_ledger_entry(
    entry_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """删除本公司账目。"""
    company = _require_company(session, current_user)
    entry = _find_entry(session, int(company.id), entry_id)
    file_id = entry.file_id
    session.delete(entry)
    session.commit()

    # D14：该账目是文件的最后一个引用时，删除原件/预览/缩略图 + InvoiceFile 行。
    # 清理失败不影响删除响应（记录 warning），避免磁盘异常阻塞用户操作。
    if file_id:
        try:
            if not invoice_recognize.has_other_entry(session, file_id):
                invoice_file = session.get(InvoiceFile, file_id)
                if invoice_file is not None:
                    invoice_recognize.delete_invoice_file(session, invoice_file)
                    session.commit()
                    logger.info("已删除未引用的发票文件 file_id=%s", file_id)
        except Exception:  # noqa: BLE001 - 清理是尽力而为
            session.rollback()
            logger.warning("删除未引用发票文件失败 file_id=%s", file_id)
    return {"ok": True}
