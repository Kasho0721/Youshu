"""月度经营报表与申报日历接口（报表页 / 首页复用）。"""

from __future__ import annotations

import calendar
from datetime import date as DateOnly
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import get_session
from app.models import Company, User
from app.services import health_check
from app.services.categories import category_subject_name

router = APIRouter(tags=["报表"])

_COMPANY_REQUIRED_MESSAGE = "请先完善企业资料，再来查看报表"
_MONEY = Decimal("0.01")


def _require_company(session: Session, user: User) -> Company:
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_COMPANY_REQUIRED_MESSAGE,
        )
    return company


def _money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY)


def _recent_months(today: DateOnly, count: int) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    year, month = today.year, today.month
    for _ in range(count):
        months.append((year, month))
        month -= 1
        if month == 0:
            year -= 1
            month = 12
    return list(reversed(months))


def _month_bounds(year: int, month: int) -> tuple[DateOnly, DateOnly]:
    last_day = calendar.monthrange(year, month)[1]
    return DateOnly(year, month, 1), DateOnly(year, month, last_day)


def _category_breakdown(entries, company: Company) -> list[dict]:
    """按分类汇总费用成本（与所得税口径一致：含不可抵扣增值税）。"""
    totals: dict[str, Decimal] = {}
    for entry in entries:
        if getattr(entry, "direction", "") != "expense":
            continue
        category = getattr(entry, "category", "") or "其他"
        totals[category] = totals.get(category, Decimal("0")) + health_check.expense_cost(
            entry, company
        )
    return [
        {"category": category, "amount": float(_money(amount))}
        for category, amount in sorted(totals.items(), key=lambda item: item[1], reverse=True)
    ]


def _entry_subject(entry) -> str:
    stored = (getattr(entry, "subject", "") or "").strip()
    return stored or category_subject_name(getattr(entry, "category", "") or "")


def _subject_breakdown(entries, company: Company) -> list[dict]:
    """按准则科目汇总费用成本（ALGO-4 统计卡片「按科目」）。"""
    totals: dict[str, Decimal] = {}
    for entry in entries:
        if getattr(entry, "direction", "") != "expense":
            continue
        subject = _entry_subject(entry) or "未分类科目"
        totals[subject] = totals.get(subject, Decimal("0")) + health_check.expense_cost(
            entry, company
        )
    return [
        {"name": subject, "amount": float(_money(amount))}
        for subject, amount in sorted(totals.items(), key=lambda item: item[1], reverse=True)
    ]


@router.get("/report/monthly")
def monthly_report(
    months: int = Query(default=6, ge=1, le=24),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """最近 N 个月收支、分类、季度税负率与合计（全部 Decimal 计算）。"""
    company = _require_company(session, current_user)
    entries = health_check.list_company_entries(session, int(company.id))
    today = DateOnly.today()
    month_keys = _recent_months(today, months)

    monthly_items: list[dict] = []
    range_entries: list = []
    latest_entries: list = []
    for index, (year, month) in enumerate(month_keys):
        start, end = _month_bounds(year, month)
        month_entries = health_check.entries_between(entries, start, end)
        if index == len(month_keys) - 1:
            latest_entries = month_entries
        range_entries.extend(month_entries)
        income = health_check.sum_amount(month_entries, "income")
        expense = health_check.sum_expense_cost(
            [
                entry
                for entry in month_entries
                if getattr(entry, "direction", "") == "expense"
            ],
            company,
        )
        monthly_items.append(
            {
                "month": f"{year}-{month:02d}",
                "income": float(_money(income)),
                "expense": float(_money(expense)),
                "profit": float(_money(income - expense)),
                "count": len(month_entries),
            }
        )

    # 季度税负率：覆盖最近 N 个月涉及的季度
    quarters: list[tuple[DateOnly, DateOnly]] = []
    seen: set[str] = set()
    for year, month in month_keys:
        start, end = health_check.quarter_bounds(DateOnly(year, month, 1))
        key = f"{start.isoformat()}/{end.isoformat()}"
        if key not in seen:
            seen.add(key)
            quarters.append((start, end))
    tax_burden = [
        health_check.estimate_quarter_tax(company, entries, start, end)
        for start, end in quarters
    ]

    income_total = health_check.sum_amount(range_entries, "income")
    expense_total = health_check.sum_expense_cost(
        [
            entry
            for entry in range_entries
            if getattr(entry, "direction", "") == "expense"
        ],
        company,
    )
    return {
        "months": monthly_items,
        "expense_by_category": {
            "latest_month": _category_breakdown(latest_entries, company),
            "range": _category_breakdown(range_entries, company),
        },
        "expense_by_subject": {
            "latest_month": _subject_breakdown(latest_entries, company),
            "range": _subject_breakdown(range_entries, company),
        },
        "tax_burden": tax_burden,
        "tax_burden_note": "含增值税及附加、企业所得税（估算）",
        "totals": {
            "income": float(_money(income_total)),
            "expense": float(_money(expense_total)),
            "profit": float(_money(income_total - expense_total)),
        },
        "range": {
            "start": f"{month_keys[0][0]}-{month_keys[0][1]:02d}",
            "end": f"{month_keys[-1][0]}-{month_keys[-1][1]:02d}",
        },
    }


_EMPTY_COUNTERPARTY = "未填写对方单位"
_BREAKDOWN_BASIS = {
    "income": "收入按不含税金额统计（增值税不计入）",
    "expense": (
        "支出按所得税口径成本统计：小规模纳税人含不可抵扣增值税；"
        "一般纳税人仅业务招待/餐饮含税"
    ),
}


def _dec_money(value: object) -> Decimal:
    if value is None:
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _breakdown_amount(entry, company: Company, direction: str) -> Decimal:
    """收入按不含税金额；支出按所得税口径成本（D13-B expense_cost）。"""
    if direction == "income":
        return _dec_money(getattr(entry, "amount", 0))
    return health_check.expense_cost(entry, company)


def _parse_breakdown_date(value: str, label: str) -> DateOnly:
    try:
        return DateOnly.fromisoformat((value or "").strip())
    except (AttributeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{label}格式应为 YYYY-MM-DD",
        )


def _five_years_after(start: DateOnly) -> DateOnly:
    try:
        return start.replace(year=start.year + 5)
    except ValueError:  # 2 月 29 日 -> 5 年后的 2 月 28 日
        return start.replace(year=start.year + 5, day=28)


@router.get("/report/breakdown")
def report_breakdown(
    direction: Literal["income", "expense"] = Query(...),
    dimension: Literal["category", "counterparty", "subject", "expense_detail"] = Query(...),
    level: Literal["1", "2", "leaf"] = Query(
        default="2", description="报销明细层级：1/2/leaf（仅 expense_detail 使用）"
    ),
    start: str | None = Query(default=None, description="YYYY-MM-DD"),
    end: str | None = Query(default=None, description="YYYY-MM-DD"),
    limit: int = Query(default=10),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """收支统计：按分类/科目/对方单位/报销明细汇总收入或所得税口径支出。"""
    company = _require_company(session, current_user)
    if dimension == "expense_detail" and direction != "expense":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="报销明细统计仅支持支出（direction=expense）",
        )
    today = DateOnly.today()
    month_start, month_end = _month_bounds(today.year, today.month)
    start_date = _parse_breakdown_date(start, "开始日期") if start else month_start
    end_date = _parse_breakdown_date(end, "结束日期") if end else month_end
    if start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="开始日期不能晚于结束日期",
        )
    five_years_later = _five_years_after(start_date)
    if end_date > five_years_later:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="统计范围不能超过 5 年",
        )
    if dimension == "counterparty" and not 1 <= limit <= 50:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="limit 需为 1-50 的整数",
        )

    entries = health_check.entries_between(
        health_check.list_company_entries(session, int(company.id)),
        start_date,
        end_date,
    )
    entries = [
        entry for entry in entries if getattr(entry, "direction", "") == direction
    ]

    groups: dict[str, dict] = {}
    total_amount = Decimal("0")
    total_count = 0
    for entry in entries:
        amount = _breakdown_amount(entry, company, direction)
        total = _dec_money(getattr(entry, "total", 0))
        total_amount += amount
        total_count += 1
        if dimension == "category":
            key = (getattr(entry, "category", "") or "").strip() or "其他"
            display = key
            name = display
            sort_key = (entry.date, int(entry.id or 0))
        elif dimension == "subject":
            key = _entry_subject(entry) or "未分类科目"
            display = key
            name = display
            sort_key = (entry.date, int(entry.id or 0))
        elif dimension == "expense_detail":
            raw_detail = (getattr(entry, "expense_detail", "") or "").strip()
            if not raw_detail:
                key = "__missing__"
                display = "未填写报销明细"
            else:
                parts = [part for part in raw_detail.split("/") if part]
                if level == "1":
                    display = parts[0] if parts else raw_detail
                elif level == "2":
                    display = "/".join(parts[:2]) if parts else raw_detail
                else:
                    display = raw_detail
                key = display
            name = display
            sort_key = (entry.date, int(entry.id or 0))
        else:
            raw_name = (getattr(entry, "counterparty_name", "") or "").strip()
            tax_id = (getattr(entry, "counterparty_tax_id", "") or "").strip()
            key = tax_id or raw_name or "__empty__"
            display = raw_name or _EMPTY_COUNTERPARTY
            name = display
            sort_key = (entry.date, int(entry.id or 0))
        group = groups.get(key)
        if group is None:
            group = {
                "key": key,
                "name": name,
                "amount": Decimal("0"),
                "total": Decimal("0"),
                "count": 0,
                "invoice_count": 0,
                "latest_sort": (DateOnly.min, 0),
                "latest_name": "",
            }
            groups[key] = group
        group["amount"] += amount
        group["total"] += total
        group["count"] += 1
        if health_check.is_invoice_entry(entry):
            group["invoice_count"] += 1
        # 对方单位显示名取最近一条非空名称（按日期、id）
        if dimension == "counterparty" and raw_name and sort_key > group["latest_sort"]:
            group["latest_sort"] = sort_key
            group["latest_name"] = raw_name
            group["name"] = raw_name

    ordered = sorted(
        groups.values(),
        key=lambda item: (-item["amount"], item["name"], item["key"]),
    )
    if dimension == "counterparty":
        shown = ordered[:limit]
        hidden = ordered[limit:]
    else:
        shown = ordered
        hidden = []
    others_amount = sum((item["amount"] for item in hidden), Decimal("0"))
    others_count = sum(item["count"] for item in hidden)

    items = []
    for group in shown:
        share = (
            (group["amount"] / total_amount).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            if total_amount > 0
            else Decimal("0.0000")
        )
        items.append(
            {
                "name": group["name"],
                "amount": float(_money(group["amount"])),
                "total": float(_money(group["total"])),
                "share": float(share),
                "count": group["count"],
                "invoice_count": group["invoice_count"],
            }
        )
    result = {
        "direction": direction,
        "dimension": dimension,
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
        "basis": _BREAKDOWN_BASIS[direction],
        "total": float(_money(total_amount)),
        "count": total_count,
        "items": items,
        "others": {
            "amount": float(_money(others_amount)),
            "count": others_count,
        },
    }
    if dimension == "expense_detail":
        result["level"] = level
    return result
