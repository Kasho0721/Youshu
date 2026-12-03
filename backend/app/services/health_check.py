"""财税体检：13 项确定性检查 + 评分 + 数据完整性 + 税额估算 + AI 解读。

设计依据：docs/design/health-check.md（检查/评分/布局唯一依据）+ docs/tasks/D8-health-check-report.md。
原则：
- 所有检查与数字都是 Python（Decimal/tax_calc）计算，模型只负责解释；
- 所有日期逻辑支持注入 today，测试可复现；
- 每项 finding 携带 severity / policy_ids / action / deduction。
"""

from __future__ import annotations

import calendar
import json
import logging
import re
from dataclasses import dataclass
from datetime import date as DateOnly
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Sequence

from sqlmodel import Session, select

from app.db import engine
from app.models import Company, HealthReport, LedgerEntry, utcnow
from app.services import filing, llm, retrieval, tax_calc
from app.services.categories import category_subject_name
from app.services.company_tier import CITY_TIER_LABELS, company_city_tier
from app.services.vat_period import (
    VAT_CLOSE_THRESHOLDS,
    VAT_PERIOD_EXEMPT_TEXT,
    VAT_PERIOD_LABELS,
    VAT_PERIOD_WORDING,
    VAT_THRESHOLDS,
    vat_judging_period,
)

logger = logging.getLogger(__name__)

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
SEVERITY_DEDUCTION = {"high": 15, "medium": 8, "low": 3, "info": 0}
SME_WARN_PROFIT = Decimal("2700000")  # 年化应纳税所得额 270 万 -> medium
SME_LIMIT_PROFIT = Decimal("3000000")  # 超过 300 万 -> high
# 小型微利企业三条件（财政部 税务总局公告2023年第12号，执行至 2027-12-31）
SME_EMPLOYEE_LIMIT = 300
SME_ASSETS_LIMIT = Decimal("50000000")
# 六税两费减半（小规模纳税人/小型微利企业/个体工商户）
SIX_TAXES_TWO_FEES_HALF = Decimal("0.5")
ANNUAL_SALES_WARN = Decimal("4500000")
ANNUAL_SALES_LIMIT = Decimal("5000000")
MANUAL_EXPENSE_RATIO = Decimal("0.30")
ENTERTAINMENT_CATEGORIES = {"业务招待"}
ENTERTAINMENT_VAT_CATEGORIES = {"业务招待", "餐饮"}
# 所得税口径下不可抵扣的进项类别：成本按含税总额计（与 check7 口径一致）
NON_DEDUCTIBLE_VAT_CATEGORIES = ENTERTAINMENT_VAT_CATEGORIES
INSUFFICIENT_MESSAGE = "账还太少，先记几笔再看"
AI_UNAVAILABLE_MESSAGE = "解读暂时不可用，可以稍后刷新"
_MONEY = Decimal("0.01")
_POLICY_TITLES: dict[str, str] = {}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _money(value: Any) -> Decimal:
    return _dec(value).quantize(_MONEY)


def _fmt_money(value: Any) -> str:
    amount = _money(value)
    return f"{amount:,.2f}"


def _fmt_pct(value: Decimal) -> str:
    return f"{value * 100:.2f}%"


def _as_date(value: Any) -> DateOnly | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, DateOnly):
        return value
    if isinstance(value, str):
        try:
            return DateOnly.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _year_month(value: Any) -> tuple[int, int] | None:
    day = _as_date(value)
    return (day.year, day.month) if day is not None else None


def _shift_year(day: DateOnly, years: int) -> DateOnly:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 2-29 -> 2-28
        return day.replace(year=day.year + years, day=28)


def quarter_bounds(today: DateOnly) -> tuple[DateOnly, DateOnly]:
    """today 所在自然季度的起止日期。"""
    start_month = (today.month - 1) // 3 * 3 + 1
    end_month = start_month + 2
    start = DateOnly(today.year, start_month, 1)
    end = DateOnly(today.year, end_month, calendar.monthrange(today.year, end_month)[1])
    return start, end


def previous_quarter_bounds(today: DateOnly) -> tuple[DateOnly, DateOnly]:
    start, _ = quarter_bounds(today)
    prev_end = start - timedelta(days=1)
    return quarter_bounds(prev_end)


def ytd_bounds(today: DateOnly) -> tuple[DateOnly, DateOnly]:
    return DateOnly(today.year, 1, 1), today


def rolling_bounds(today: DateOnly) -> tuple[DateOnly, DateOnly]:
    """截至 today 的滚动 12 个月（含 today）。"""
    return _shift_year(today, -1) + timedelta(days=1), today


def years_elapsed_months(today: DateOnly) -> int:
    return max(today.month, 1)


def month_bounds(today: DateOnly) -> tuple[DateOnly, DateOnly]:
    """today 所在自然月的起止日期。"""
    return (
        DateOnly(today.year, today.month, 1),
        DateOnly(today.year, today.month, calendar.monthrange(today.year, today.month)[1]),
    )


def _policy_title(doc_id: str) -> str:
    if doc_id not in _POLICY_TITLES:
        doc = retrieval.get_doc(doc_id)
        _POLICY_TITLES[doc_id] = doc.title if doc is not None else ""
    return _POLICY_TITLES[doc_id]


def _policy_ids_for(doc_ids: Sequence[str]) -> list[str]:
    return [doc_id for doc_id in doc_ids if doc_id]


# ---------------------------------------------------------------------------
# 数据切片
# ---------------------------------------------------------------------------


def entries_between(
    entries: Iterable[Any], start: DateOnly, end: DateOnly
) -> list[Any]:
    result = []
    for entry in entries:
        entry_date = _as_date(getattr(entry, "date", None))
        if entry_date is not None and start <= entry_date <= end:
            result.append(entry)
    return result


def sum_amount(entries: Sequence[Any], direction: str | None = None) -> Decimal:
    total = Decimal("0")
    for entry in entries:
        if direction is not None and getattr(entry, "direction", "") != direction:
            continue
        total += _dec(getattr(entry, "amount", 0))
    return total


def sum_tax(entries: Sequence[Any], direction: str | None = None) -> Decimal:
    total = Decimal("0")
    for entry in entries:
        if direction is not None and getattr(entry, "direction", "") != direction:
            continue
        total += _dec(getattr(entry, "tax_amount", 0))
    return total


def expense_cost(entry: Any, company: Any) -> Decimal:
    """费用在所得税口径下的成本金额（D13-B FIX-2）。

    - 小规模纳税人：进项税不能抵扣，成本 = 含税总额（total）；
    - 一般纳税人：成本 = 不含税金额（amount），但业务招待/餐饮等
      不可抵扣进项类别（与 check7 同一集合）= 含税总额（total）。
    total 缺失（None/0）时回退 amount，兼容旧数据与测试替身。
    """
    amount = _dec(getattr(entry, "amount", 0))
    total = _dec(getattr(entry, "total", 0))
    if total <= 0:
        total = amount
    if _company_field(company, "taxpayer_type", "small") != "general":
        return total
    if (getattr(entry, "category", "") or "") in NON_DEDUCTIBLE_VAT_CATEGORIES:
        return total
    return amount


def sum_expense_cost(entries: Sequence[Any], company: Any) -> Decimal:
    """汇总若干费用条目在所得税口径下的成本（调用方按需先筛 direction=="expense"）。"""
    return sum((expense_cost(entry, company) for entry in entries), Decimal("0"))


def sum_pretax_expense_cost(entries: Sequence[Any], company: Any) -> Decimal:
    """税前利润口径：所得税费用已入账，但不冲减税前利润。"""
    return sum_expense_cost(
        [
            entry for entry in entries
            if category_subject_name(getattr(entry, "category", "") or "") != "所得税费用"
        ],
        company,
    )


def _company_field(company: Any, name: str, default: Any = None) -> Any:
    return getattr(company, name, default)


def is_small_low_profit(company: Any, taxable: Any) -> bool:
    """是否满足小型微利企业条件（三项同时满足，执行至 2027-12-31）。

    - 年应纳税所得额不超过 300 万元；
    - 从业人数不超过 300 人（字段为空时假定满足）；
    - 资产总额不超过 5000 万元（字段为空时假定满足）。
    """
    taxable_dec = max(_dec(taxable), Decimal("0"))
    if taxable_dec > SME_LIMIT_PROFIT:
        return False
    employee_count = _company_field(company, "employee_count", None)
    if employee_count is not None:
        try:
            employees = int(employee_count)
        except (TypeError, ValueError):
            employees = None
        if employees is not None and employees > SME_EMPLOYEE_LIMIT:
            return False
    total_assets = _company_field(company, "total_assets", None)
    if total_assets is not None and _dec(total_assets) > SME_ASSETS_LIMIT:
        return False
    return True


def _small_low_profit_missing_note(company: Any) -> str:
    """从业人数/资产总额未填写时的提示（与 check5 文案一致）。"""
    missing: list[str] = []
    if _company_field(company, "employee_count", None) is None:
        missing.append("从业人数")
    if _company_field(company, "total_assets", None) is None:
        missing.append("资产总额")
    if not missing:
        return ""
    return "从业人数/资产总额未填写，以上判断仅按利润。"


# ---------------------------------------------------------------------------
# Finding 构造
# ---------------------------------------------------------------------------


def make_finding(
    finding_id: str,
    title: str,
    severity: str,
    detail: str,
    *,
    numbers: dict[str, Any] | None = None,
    policy_ids: Sequence[str] = (),
    action: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": finding_id,
        "title": title,
        "severity": severity,
        "detail": detail,
        "numbers": numbers or {},
        "policy_ids": _policy_ids_for(policy_ids),
        "policy_titles": {
            doc_id: _policy_title(doc_id) for doc_id in _policy_ids_for(policy_ids)
        },
        "action": action or {"label": "查看详情", "route": "/report"},
    }


# ---------------------------------------------------------------------------
# 检查 1–13
# ---------------------------------------------------------------------------


def _check1_deadline(company: Any, today: DateOnly) -> dict[str, Any] | None:
    """逾期申报优先；无逾期时才检查 ≤7 天内到期的申报。"""
    try:
        overdue = filing.overdue_items(company, today)
    except Exception:  # noqa: BLE001 - 申报日历异常不能拖垮体检
        logger.exception("逾期申报读取失败，跳过逾期判断")
        overdue = []

    try:
        deadlines = filing.next_deadlines(company, today)
    except Exception:  # noqa: BLE001
        logger.exception("申报日历读取失败，跳过临近判断")
        deadlines = []
    nearest: tuple[int, DateOnly, dict[str, Any]] | None = None
    for item in deadlines or ():
        if not isinstance(item, dict):
            continue
        days_left = item.get("days_left")
        due_date = _as_date(item.get("due_date"))
        if days_left is None or due_date is None or int(days_left) < 0:
            continue
        candidate = (int(days_left), due_date, item)
        if nearest is None or candidate[0] < nearest[0]:
            nearest = candidate

    if overdue:
        max_days = max(int(item.get("overdue_days") or 0) for item in overdue)
        overdue_details = [
            {
                "key": item.get("key"),
                "tax_name": item.get("tax_name") or "纳税申报",
                "period_label": item.get("period_label") or "",
                "overdue_days": int(item.get("overdue_days") or 0),
                "due_date": item["due_date"].isoformat()
                if item.get("due_date")
                else None,
            }
            for item in overdue
        ]
        detail_parts = "；".join(
            f"「{item['tax_name']}」{item['period_label']}已逾期 "
            f"{item['overdue_days']} 天"
            for item in overdue_details[:4]
        )
        detail = (
            f"{detail_parts}（共 {len(overdue)} 项），请尽快补申报，"
            "并留意可能产生的滞纳金或影响纳税信用。"
        )
        numbers: dict[str, Any] = {
            "overdue_days": max_days,
            "count": len(overdue),
            "keys": [item.get("key") for item in overdue],
            "overdue_items": overdue_details,
        }
        if nearest is not None and nearest[0] <= 7:
            days_left, due_date, upcoming_item = nearest
            upcoming = {
                "tax_name": upcoming_item.get("tax_name") or "纳税申报",
                "period_label": upcoming_item.get("period_label") or "",
                "days_left": days_left,
                "due_date": due_date.isoformat(),
            }
            numbers["upcoming"] = upcoming
            detail += (
                f"另有「{upcoming['tax_name']}」{upcoming['period_label']} "
                f"{days_left} 天后（{due_date.isoformat()}）截止。"
            )
        return make_finding(
            "check1",
            "有申报已逾期",
            "high",
            detail,
            numbers=numbers,
            policy_ids=sorted(
                {
                    filing.policy_id_for(item["due_date"].year)
                    for item in overdue
                    if item.get("due_date")
                }
            )
            or [filing.policy_id_for(today.year)],
            action={"label": "去申报", "route": "/calendar"},
        )

    if nearest is not None and nearest[0] <= 7:
        days_left, due_date, item = nearest
        severity = "high" if days_left <= 2 else "medium"
        tax_name = item.get("tax_name") or "纳税申报"
        period_label = item.get("period_label") or ""
        return make_finding(
            "check1",
            "申报截止日临近",
            severity,
            f"距离「{tax_name}」{period_label}申报截止日还有 {days_left} 天"
            f"（{due_date.isoformat()}），请及时申报。",
            numbers={"days_left": days_left, "due_date": due_date.isoformat()},
            policy_ids=[filing.policy_id_for(due_date.year)],
            action={"label": "去申报", "route": "/calendar"},
        )
    return None


def _check2_vat_close(
    company: Any, period_income: Decimal, today: DateOnly
) -> dict[str, Any] | None:
    if _company_field(company, "taxpayer_type", "small") != "small":
        return None
    period = vat_judging_period(company)
    threshold = VAT_THRESHOLDS[period]
    close_threshold = VAT_CLOSE_THRESHOLDS[period]
    if not (close_threshold <= period_income < threshold):
        return None
    distance = threshold - period_income
    crossed = tax_calc.small_vat(
        threshold + Decimal("0.01"),
        period,
        city_tier=company_city_tier(company),
    )
    tax_if_crossed = _money(crossed.get("total", crossed.get("result", 0)))
    period_word = VAT_PERIOD_WORDING[period]
    period_unit = "月" if period == "month" else "季度"
    threshold_word = "10 万元" if period == "month" else "30 万元"
    if period == "month":
        period_start, period_end = month_bounds(today)
    else:
        period_start, period_end = quarter_bounds(today)
    return make_finding(
        "check2",
        "接近增值税起征点",
        "medium",
        f"{period_word}不含税销售额 {_fmt_money(period_income)} 元，"
        f"距离小规模纳税人{period_unit}起征点 {threshold_word}还有 {_fmt_money(distance)} 元；"
        f"超过后{period_word}需全额计税，估算约 {_fmt_money(tax_if_crossed)} 元"
        "（含附加税费）。",
        numbers={
            "period": period,
            "period_label": period_word,
            "period_income": float(_money(period_income)),
            "threshold": float(threshold),
            "distance": float(_money(distance)),
            "estimated_tax_if_crossed": float(tax_if_crossed),
        },
        policy_ids=["vat-small-threshold"],
        action={
            "label": "查看台账",
            "route": "/ledger",
            "query": {
                "direction": "income",
                "start": period_start.isoformat(),
                "end": period_end.isoformat(),
            },
        },
    )


def _check3_vat_over(
    company: Any, period_income: Decimal, today: DateOnly
) -> dict[str, Any] | None:
    if _company_field(company, "taxpayer_type", "small") != "small":
        return None
    period = vat_judging_period(company)
    threshold = VAT_THRESHOLDS[period]
    if period_income < threshold:
        return None
    result = tax_calc.small_vat(
        period_income,
        period,
        city_tier=company_city_tier(company),
    )
    total = _money(result.get("total", result.get("result", 0)))
    period_word = VAT_PERIOD_WORDING[period]
    threshold_word = "10 万元" if period == "month" else "30 万元"
    if period == "month":
        period_start, period_end = month_bounds(today)
    else:
        period_start, period_end = quarter_bounds(today)
    return make_finding(
        "check3",
        f"{period_word}销售额已达到增值税起征点",
        "info",
        f"{period_word}不含税销售额 {_fmt_money(period_income)} 元，已达到 {threshold_word}起征点，"
        f"需全额计税；估算应缴增值税及附加税费约 {_fmt_money(total)} 元。",
        numbers={
            "period": period,
            "period_label": period_word,
            "period_income": float(_money(period_income)),
            "threshold": float(threshold),
            "estimated_vat_total": float(total),
        },
        policy_ids=["vat-small-threshold", "vat-small-rate"],
        action={
            "label": "查看台账",
            "route": "/ledger",
            "query": {
                "direction": "income",
                "start": period_start.isoformat(),
                "end": period_end.isoformat(),
            },
        },
    )


def _check4_annual_sales(
    rolling_income: Decimal, today: DateOnly
) -> dict[str, Any] | None:
    if rolling_income < ANNUAL_SALES_WARN:
        return None
    severity = "high" if rolling_income > ANNUAL_SALES_LIMIT else "medium"
    if rolling_income > ANNUAL_SALES_LIMIT:
        detail = (
            f"最近 12 个月不含税销售额约 {_fmt_money(rolling_income)} 元，已超过 500 万元；"
            "除另有规定外，应办理一般纳税人登记，按一般计税方法计税。"
        )
    else:
        distance = ANNUAL_SALES_LIMIT - rolling_income
        detail = (
            f"最近 12 个月不含税销售额约 {_fmt_money(rolling_income)} 元，距离 500 万元"
            f"还差 {_fmt_money(distance)} 元；超过后需办理一般纳税人登记，请提前规划。"
        )
    rolling_start, rolling_end = rolling_bounds(today)
    return make_finding(
        "check4",
        "年销售额接近一般纳税人标准",
        severity,
        detail,
        numbers={
            "rolling_income": float(_money(rolling_income)),
            "limit": float(ANNUAL_SALES_LIMIT),
        },
        policy_ids=["vat-general-rates"],
        action={
            "label": "查看台账",
            "route": "/ledger",
            "query": {
                "direction": "income",
                "start": rolling_start.isoformat(),
                "end": rolling_end.isoformat(),
            },
        },
    )


def _ytd_profit(
    income_entries: Sequence[Any], expense_entries: Sequence[Any], company: Any
) -> Decimal:
    return sum_amount(income_entries) - sum_pretax_expense_cost(expense_entries, company)


def _check5_sme_profit(
    company: Any, ytd_profit: Decimal, today: DateOnly
) -> dict[str, Any] | None:
    months = years_elapsed_months(today)
    annualised = ytd_profit * Decimal("12") / Decimal(max(months, 1))
    notes: list[str] = []
    if _company_field(company, "employee_count", None) is None or _company_field(
        company, "total_assets", None
    ) is None:
        notes.append("从业人数/资产总额未填写，以上判断仅按利润。")

    entity_type = _company_field(company, "entity_type", "company") or "company"
    if entity_type == "individual_business":
        taxable = max(annualised, Decimal("0"))
        estimate = tax_calc.business_income_tax(taxable)
        tax = _money(estimate.get("result", 0))
        detail = (
            f"按今年前 {months} 个月利润 {_fmt_money(ytd_profit)} 元估算，"
            f"全年应纳税所得额约 {_fmt_money(annualised)} 元，应纳经营所得个人所得税约 "
            f"{_fmt_money(tax)} 元（估算）。"
        )
        if notes:
            detail += notes[0]
        return make_finding(
            "check5",
            "个体工商户经营所得个税估算",
            "info",
            detail,
            numbers={
                "ytd_profit": float(_money(ytd_profit)),
                "annualised_profit": float(_money(annualised)),
                "estimated_income_tax": float(tax),
                "months": months,
            },
            policy_ids=["individual-business-iit"],
            action={"label": "查看报告", "route": "/report"},
        )

    if annualised < SME_WARN_PROFIT:
        return None
    severity = "high" if annualised > SME_LIMIT_PROFIT else "medium"
    detail = (
        f"按今年前 {months} 个月利润 {_fmt_money(ytd_profit)} 元估算，年化应纳税所得额约 "
        f"{_fmt_money(annualised)} 元。小型微利企业要求年应纳税所得额不超过 300 万元"
        "（270 万元起需关注），且从业人数不超过 300 人、资产总额不超过 5000 万元。"
    )
    if notes:
        detail += notes[0]
    ytd_start, ytd_end = ytd_bounds(today)
    return make_finding(
        "check5",
        "年化利润接近小型微利企业上限",
        severity,
        detail,
        numbers={
            "ytd_profit": float(_money(ytd_profit)),
            "annualised_profit": float(_money(annualised)),
            "warn_threshold": float(SME_WARN_PROFIT),
            "limit": float(SME_LIMIT_PROFIT),
            "months": months,
        },
        policy_ids=["sme-income-tax"],
        action={
            "label": "查看台账",
            "route": "/ledger",
            "query": {
                "start": ytd_start.isoformat(),
                "end": ytd_end.isoformat(),
            },
        },
    )


def _check6_entertainment(
    company: Any,
    income_entries: Sequence[Any],
    expense_entries: Sequence[Any],
    today: DateOnly,
) -> dict[str, Any] | None:
    entertainment = sum(
        expense_cost(entry, company)
        for entry in expense_entries
        if getattr(entry, "category", "") in ENTERTAINMENT_CATEGORIES
    )
    if entertainment <= 0:
        return None
    revenue = sum_amount(income_entries)
    result = tax_calc.entertainment_deduction(entertainment, revenue)
    deductible = _money(result.get("deductible", result.get("result", 0)))
    adjustment = _money(result.get("adjustment", entertainment - deductible))
    if adjustment <= 0:
        return None
    ytd_start, ytd_end = ytd_bounds(today)
    return make_finding(
        "check6",
        "业务招待费超过税前扣除限额",
        "medium",
        f"今年以来业务招待费发生额 {_fmt_money(entertainment)} 元，按发生额 60% 与销售收入 5‰"
        f"孰低可税前扣除 {_fmt_money(deductible)} 元，需纳税调增 {_fmt_money(adjustment)} 元。",
        numbers={
            "entertainment_expense": float(_money(entertainment)),
            "deductible": float(deductible),
            "adjustment": float(adjustment),
            "ytd_revenue": float(_money(revenue)),
        },
        policy_ids=["eit-expense-deduction"],
        action={
            "label": "查看台账",
            "route": "/ledger",
            "query": {
                "direction": "expense",
                "category": "业务招待",
                "start": ytd_start.isoformat(),
                "end": ytd_end.isoformat(),
            },
        },
    )


def _check7_entertainment_vat(
    company: Any, quarter_expense_entries: Sequence[Any], today: DateOnly
) -> dict[str, Any] | None:
    if _company_field(company, "taxpayer_type", "small") != "general":
        return None
    matched = [
        entry
        for entry in quarter_expense_entries
        if getattr(entry, "category", "") in ENTERTAINMENT_VAT_CATEGORIES
        and _dec(getattr(entry, "tax_amount", 0)) > 0
    ]
    if not matched:
        return None
    tax_total = sum(_dec(getattr(entry, "tax_amount", 0)) for entry in matched)
    quarter_start, quarter_end = quarter_bounds(today)
    return make_finding(
        "check7",
        "业务招待/餐饮进项税额不得抵扣",
        "low",
        f"本季度有 {len(matched)} 笔业务招待/餐饮支出（进项税额合计 {_fmt_money(tax_total)} 元），"
        "一般纳税人用于交际应酬的进项税额不得抵扣，请在申报时转出。",
        numbers={"count": len(matched), "input_tax": float(_money(tax_total))},
        policy_ids=["vat-input-nondeductible"],
        action={
            "label": "查看台账",
            "route": "/ledger",
            "query": {
                "direction": "expense",
                "start": quarter_start.isoformat(),
                "end": quarter_end.isoformat(),
            },
        },
    )


def _check8_manual_expense(
    expense_entries: Sequence[Any], today: DateOnly
) -> dict[str, Any] | None:
    total_expense = sum_amount(expense_entries)
    if total_expense <= 0:
        return None
    manual_expense = sum(
        _dec(getattr(entry, "amount", 0))
        for entry in expense_entries
        if (getattr(entry, "source", "") or "") != "invoice"
        and not getattr(entry, "invoice_number", None)
    )
    if manual_expense <= 0:
        return None
    ratio = manual_expense / total_expense
    if ratio <= MANUAL_EXPENSE_RATIO:
        return None
    ytd_start, ytd_end = ytd_bounds(today)
    return make_finding(
        "check8",
        "无发票支出占比较高",
        "medium",
        f"今年以来无发票支出 {_fmt_money(manual_expense)} 元，占支出总额 "
        f"{_fmt_money(total_expense)} 元的 {_fmt_pct(ratio)}（超过 30%），相关支出可能无法税前扣除。",
        numbers={
            "manual_expense": float(_money(manual_expense)),
            "total_expense": float(_money(total_expense)),
            "ratio": float(ratio.quantize(Decimal("0.000001"))),
        },
        policy_ids=["eit-expense-deduction"],
        action={
            "label": "查看台账",
            "route": "/ledger",
            "query": {
                "direction": "expense",
                "start": ytd_start.isoformat(),
                "end": ytd_end.isoformat(),
            },
        },
    )


def _check9_needs_review(entries: Sequence[Any]) -> dict[str, Any] | None:
    pending = [entry for entry in entries if bool(getattr(entry, "needs_review", False))]
    if not pending:
        return None
    return make_finding(
        "check9",
        "有账目字段待核对",
        "low",
        f"有 {len(pending)} 条账目在识别时有字段标记为「请核对」，未核对可能影响税额与申报数据。",
        numbers={"count": len(pending)},
        policy_ids=["digital-invoice"],
        action={
            "label": "去核对",
            "route": "/invoice",
            "query": {"tab": "review"},
        },
    )


def _check10_duplicates(entries: Sequence[Any]) -> dict[str, Any] | None:
    counts: dict[str, int] = {}
    for entry in entries:
        number = (getattr(entry, "invoice_number", None) or "").strip()
        if number:
            counts[number] = counts.get(number, 0) + 1
    duplicates = {number: count for number, count in counts.items() if count > 1}
    if not duplicates:
        return None
    numbers = "、".join(list(duplicates)[:3])
    return make_finding(
        "check10",
        "存在重复入账发票",
        "high",
        f"发现 {len(duplicates)} 个重复入账的发票号（{numbers}），请核对并删除重复账目。",
        numbers={"duplicate_count": len(duplicates), "invoice_numbers": list(duplicates)},
        policy_ids=["digital-invoice"],
        action={"label": "去核对", "route": "/ledger"},
    )


@dataclass
class HealthSnapshot:
    """一次体检用到的切片数据（便于 check11/12 复用）。"""

    company: Any
    entries: list[Any]
    today: DateOnly
    quarter_start: DateOnly
    quarter_end: DateOnly
    vat_period: str
    period_start: DateOnly
    period_end: DateOnly
    period_income: Decimal
    period_label: str
    ytd_profit: Decimal
    months: int
    annualised_profit: Decimal


def _snapshot(company: Any, entries: Sequence[Any], today: DateOnly) -> HealthSnapshot:
    quarter_start, quarter_end = quarter_bounds(today)
    ytd_start, ytd_end = ytd_bounds(today)
    ytd_entries = entries_between(entries, ytd_start, ytd_end)
    ytd_income = [entry for entry in ytd_entries if getattr(entry, "direction", "") == "income"]
    ytd_expense = [entry for entry in ytd_entries if getattr(entry, "direction", "") == "expense"]
    months = years_elapsed_months(today)
    profit = _ytd_profit(ytd_income, ytd_expense, company)
    vat_period = vat_judging_period(company)
    if vat_period == "month":
        period_start, _ = month_bounds(today)
    else:
        period_start, _ = quarter_bounds(today)
    period_entries = entries_between(entries, period_start, today)
    period_income = sum_amount(
        [entry for entry in period_entries if getattr(entry, "direction", "") == "income"]
    )
    return HealthSnapshot(
        company=company,
        entries=list(entries),
        today=today,
        quarter_start=quarter_start,
        quarter_end=quarter_end,
        vat_period=vat_period,
        period_start=period_start,
        period_end=today,
        period_income=period_income,
        period_label=VAT_PERIOD_WORDING[vat_period],
        ytd_profit=profit,
        months=months,
        annualised_profit=profit * Decimal("12") / Decimal(max(months, 1)),
    )


def _check11_preferences(snapshot: HealthSnapshot) -> list[dict[str, Any]]:
    company = snapshot.company
    taxpayer_type = _company_field(company, "taxpayer_type", "small")
    entity_type = _company_field(company, "entity_type", "company") or "company"
    region = _company_field(company, "region", "") or ""
    findings: list[dict[str, Any]] = []
    policy_six = "six-taxes-two-fees"
    findings.append(
        make_finding(
            "check11_six_taxes",
            "可享受「六税两费」减半",
            "info",
            "作为小规模纳税人/小型微利企业/个体工商户，城市维护建设税、教育费附加、地方教育附加等"
            "「六税两费」可减半征收（申报时自动享受）。",
            numbers={},
            policy_ids=[policy_six],
            action={"label": "了解政策", "route": "/report"},
        )
    )
    if taxpayer_type == "small":
        period_word = snapshot.period_label
        threshold = VAT_THRESHOLDS[snapshot.vat_period]
        threshold_word = "10 万元" if snapshot.vat_period == "month" else "30 万元"
        if snapshot.period_income <= 0:
            pass
        elif snapshot.period_income < threshold:
            findings.append(
                make_finding(
                    "check11_vat_exempt",
                    f"{period_word}可免征增值税",
                    "info",
                    f"{period_word}不含税销售额 {_fmt_money(snapshot.period_income)} 元，"
                    f"未达 {threshold_word}起征点，可免征增值税（估算，以申报为准）。",
                    numbers={
                        "period": snapshot.vat_period,
                        "period_label": period_word,
                        "period_income": float(_money(snapshot.period_income)),
                    },
                    policy_ids=["vat-small-threshold"],
                    action={"label": "了解政策", "route": "/report"},
                )
            )
        else:
            findings.append(
                make_finding(
                    "check11_vat_rate",
                    "增值税按 1% 征收率缴纳",
                    "info",
                    f"{period_word}销售额超过起征点，小规模纳税人增值税可按 3% 征收率减按 1% 缴纳（估算）。",
                    numbers={
                        "period": snapshot.vat_period,
                        "period_label": period_word,
                        "period_income": float(_money(snapshot.period_income)),
                    },
                    policy_ids=["vat-small-rate"],
                    action={"label": "了解政策", "route": "/report"},
                )
            )
    if entity_type == "company" and is_small_low_profit(
        company, snapshot.annualised_profit
    ):
        findings.append(
            make_finding(
                "check11_income_tax",
                "小型微利企业所得税实际税负 5%",
                "info",
                f"按年化利润约 {_fmt_money(snapshot.annualised_profit)} 元估算，符合小型微利企业条件时，"
                "年应纳税所得额不超过 300 万元部分实际税负约 5%（估算，需同时满足人数/资产条件）。",
                numbers={"annualised_profit": float(_money(snapshot.annualised_profit))},
                policy_ids=["sme-income-tax"],
                action={"label": "了解政策", "route": "/report"},
            )
        )
    if entity_type == "individual_business":
        findings.append(
            make_finding(
                "check11_iit_half",
                "经营所得个人所得税减半",
                "info",
                "个体工商户年应纳税所得额不超过 200 万元的部分减半征收个人所得税（估算）。",
                numbers={},
                policy_ids=["individual-business-iit"],
                action={"label": "了解政策", "route": "/report"},
            )
        )
    if region:
        findings[-1]["numbers"]["region"] = region
    return findings


def _vat_sub_ranges(
    start: DateOnly, end: DateOnly, period: str
) -> list[tuple[DateOnly, DateOnly]]:
    """按判定周期把 [start, end] 切成自然月/自然季（首尾周期按实际日期裁剪）。"""
    ranges: list[tuple[DateOnly, DateOnly]] = []
    if start > end:
        return ranges
    if period == "month":
        cursor = DateOnly(start.year, start.month, 1)
        while cursor <= end:
            last_day = calendar.monthrange(cursor.year, cursor.month)[1]
            month_end = DateOnly(cursor.year, cursor.month, last_day)
            ranges.append((max(cursor, start), min(month_end, end)))
            if cursor.month == 12:
                cursor = DateOnly(cursor.year + 1, 1, 1)
            else:
                cursor = DateOnly(cursor.year, cursor.month + 1, 1)
        return ranges
    quarter_start, quarter_end = quarter_bounds(start)
    while quarter_start <= end:
        ranges.append((max(quarter_start, start), min(quarter_end, end)))
        quarter_start, quarter_end = quarter_bounds(quarter_end + timedelta(days=1))
    return ranges


def vat_for_range(
    company: Any, entries: Sequence[Any], start: DateOnly, end: DateOnly
) -> dict[str, Any]:
    """区间增值税+附加的唯一计算入口（D21）。

    - 小规模纳税人：按企业的判定周期（月/季）分段，对每段分别套起征点后求和；
      例如按月申报的 12 万/8 万/5 万，只对 12 万那个月计税。
    - 一般纳税人：区间销项 − 可抵扣进项，口径不变。
    """
    range_entries = entries_between(entries, start, end)
    income_entries = [
        entry for entry in range_entries if getattr(entry, "direction", "") == "income"
    ]
    expense_entries = [
        entry for entry in range_entries if getattr(entry, "direction", "") == "expense"
    ]
    income_amount = sum_amount(income_entries)
    taxpayer_type = _company_field(company, "taxpayer_type", "small")
    city_tier = company_city_tier(company)
    period = vat_judging_period(company)

    if taxpayer_type == "small":
        total_vat = Decimal("0")
        total_surcharges = Decimal("0")
        units: list[dict[str, Any]] = []
        for sub_start, sub_end in _vat_sub_ranges(start, end, period):
            sub_income = sum_amount(
                entries_between(entries, sub_start, sub_end), "income"
            )
            result = tax_calc.small_vat(sub_income, period, city_tier=city_tier)
            vat = _money(result.get("vat", result.get("result", 0)))
            surcharges = _money(result.get("surcharges", 0))
            total_vat += vat
            total_surcharges += surcharges
            units.append(
                {
                    "start": sub_start.isoformat(),
                    "end": sub_end.isoformat(),
                    "income_amount": float(_money(sub_income)),
                    "vat": float(vat),
                    "surcharges": float(surcharges),
                    "total": float(_money(vat + surcharges)),
                }
            )
        return {
            "vat": _money(total_vat),
            "surcharges": _money(total_surcharges),
            "total": _money(total_vat + total_surcharges),
            "income_amount": income_amount,
            "policies": ["vat-small-threshold", "vat-small-rate", "six-taxes-two-fees"],
            "period": period,
            "units": units,
        }

    output_tax = sum_tax(income_entries)
    deductible_input = sum(
        _dec(getattr(entry, "tax_amount", 0))
        for entry in expense_entries
        if getattr(entry, "category", "") not in ENTERTAINMENT_VAT_CATEGORIES
    )
    vat = max(Decimal("0"), output_tax - deductible_input)
    rate = {
        "urban": Decimal("0.12"),
        "county": Decimal("0.10"),
        "other": Decimal("0.06"),
    }[city_tier]
    # FIX-3：六税两费减半对小规模纳税人、小型微利企业、个体工商户都适用（与一般纳税人身份无关）
    entity_type = _company_field(company, "entity_type", "company") or "company"
    quarter_profit = income_amount - sum_pretax_expense_cost(expense_entries, company)
    halve_surcharges = entity_type == "individual_business" or is_small_low_profit(
        company, quarter_profit
    )
    if halve_surcharges:
        surcharges = _money(vat * rate * SIX_TAXES_TWO_FEES_HALF)
        policies = [
            "vat-general-rates",
            "vat-input-nondeductible",
            "six-taxes-two-fees",
        ]
    else:
        surcharges = _money(vat * rate)
        policies = ["vat-general-rates", "vat-input-nondeductible"]
    return {
        "vat": vat,
        "surcharges": surcharges,
        "total": _money(vat + surcharges),
        "income_amount": income_amount,
        "policies": policies,
        "period": period,
        "units": [],
    }


def _quarter_vat_and_surcharges(
    company: Any, entries: Sequence[Any], start: DateOnly, end: DateOnly
) -> tuple[Decimal, Decimal, list[str], Decimal]:
    """兼容旧调用：返回 (vat, surcharges, policy_ids, income_amount)。"""
    result = vat_for_range(company, entries, start, end)
    return (
        result["vat"],
        result["surcharges"],
        result["policies"],
        result["income_amount"],
    )


def _income_tax_for_taxable(
    company: Any, taxable: Decimal
) -> tuple[Decimal, Decimal, str, str]:
    """给定应纳税所得额，按公司/个体口径算所得税；返回 (tax, rate, policy_id, name)。"""
    taxable = max(taxable, Decimal("0"))
    entity_type = _company_field(company, "entity_type", "company") or "company"
    if entity_type == "individual_business":
        name = "经营所得个人所得税"
        if taxable <= 0:
            return Decimal("0"), Decimal("0"), "individual-business-iit", name
        tax = _money(tax_calc.business_income_tax(taxable).get("result", 0))
        return tax, (tax / taxable), "individual-business-iit", name
    name = "企业所得税"
    if taxable <= 0:
        return Decimal("0"), Decimal("0"), "sme-income-tax", name
    if not is_small_low_profit(company, taxable):
        # 不满足小型微利企业条件：按 25% 法定税率全额计税（企业所得税法第四条）
        tax = _money(taxable * Decimal("0.25"))
        return tax, Decimal("0.25"), "sme-income-tax", name
    tax = _money(tax_calc.sme_income_tax(taxable).get("result", 0))
    return tax, (tax / taxable), "sme-income-tax", name


def _quarter_income_tax(
    company: Any, profit: Decimal
) -> tuple[Decimal, Decimal, str]:
    """按适用所得税率估算季度利润对应所得税（公司=小型微利口径，个体=经营所得）。"""
    tax, rate, policy, _ = _income_tax_for_taxable(company, profit)
    return tax, rate, policy


def entries_for_company(
    company: Any, entries: Sequence[Any] | None = None
) -> list[Any]:
    """取企业台账：显式传入则直接用，否则从数据库读取（供 filing 估算复用）。"""
    if entries is not None:
        return list(entries)
    company_id = getattr(company, "id", None)
    if not company_id:
        return []
    try:
        with Session(engine) as session:
            return list_company_entries(session, int(company_id))
    except Exception:  # noqa: BLE001 - 未建表/单测环境下降级为空台账
        logger.warning("读取企业台账失败，估算按空台账处理", exc_info=True)
        return []


def estimate_vat_for_range(
    company: Any,
    start: DateOnly,
    end: DateOnly,
    *,
    entries: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """给定起止日期的增值税+附加估算（D10 申报日历与 health 同口径）。"""
    resolved = entries_for_company(company, entries)
    result = vat_for_range(company, resolved, start, end)
    vat = result["vat"]
    surcharges = result["surcharges"]
    period = result["period"]
    total = _money(vat + surcharges)
    taxpayer_type = _company_field(company, "taxpayer_type", "small")
    exempt = taxpayer_type == "small" and total <= 0
    if exempt:
        text = VAT_PERIOD_EXEMPT_TEXT[period]
    else:
        text = f"估算 ¥{_fmt_money(total)}（含附加）"
    return {
        "vat": vat,
        "surcharges": surcharges,
        "total": total,
        "income_amount": result["income_amount"],
        "exempt": exempt,
        "policy_ids": list(result["policies"]),
        "period": period,
        "units": result["units"],
        "text": text,
    }


def _entertainment_adjustment_for_range(
    company: Any, entries: Sequence[Any], start: DateOnly, end: DateOnly
) -> tuple[Decimal, Decimal, Decimal]:
    """给定区间的业务招待费纳税调增；返回 (adjustment, deductible, revenue)。"""
    range_entries = entries_between(entries, start, end)
    revenue = sum_amount(range_entries, "income")
    entertainment = sum(
        expense_cost(entry, company)
        for entry in range_entries
        if getattr(entry, "direction", "") == "expense"
        and getattr(entry, "category", "") in ENTERTAINMENT_CATEGORIES
    )
    if entertainment <= 0:
        return Decimal("0"), Decimal("0"), revenue
    result = tax_calc.entertainment_deduction(entertainment, revenue)
    return (
        _money(result.get("adjustment", 0)),
        _money(result.get("deductible", 0)),
        revenue,
    )


def estimate_income_tax_for_range(
    company: Any,
    start: DateOnly,
    end: DateOnly,
    *,
    entries: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """给定区间的所得税估算（累计收入−支出+业务招待调增）× 适用税率。"""
    resolved = entries_for_company(company, entries)
    range_entries = entries_between(resolved, start, end)
    income_amount = sum_amount(range_entries, "income")
    expense_amount = sum_pretax_expense_cost(
        [entry for entry in range_entries if getattr(entry, "direction", "") == "expense"],
        company,
    )
    profit = income_amount - expense_amount
    adjustment, deductible, _ = _entertainment_adjustment_for_range(
        company, resolved, start, end
    )
    taxable = max(profit + adjustment, Decimal("0"))
    income_tax, rate, policy, name = _income_tax_for_taxable(company, taxable)
    entity_type = _company_field(company, "entity_type", "company") or "company"
    note = ""
    if entity_type == "company":
        if not is_small_low_profit(company, taxable):
            note = "不适用小型微利企业优惠，按 25% 法定税率全额计税（企业所得税法第四条）。"
        else:
            note = _small_low_profit_missing_note(company)
    return {
        "income_amount": income_amount,
        "expense_amount": expense_amount,
        "profit": profit,
        "adjustment": adjustment,
        "entertainment_deductible": deductible,
        "taxable_income": taxable,
        "income_tax": income_tax,
        "income_tax_rate": rate,
        "policy_ids": [policy],
        "name": name,
        "note": note,
        "text": f"估算 ¥{_fmt_money(income_tax)}（{name}，估算）",
    }


def estimate_quarter_tax(
    company: Any, entries: Sequence[Any], start: DateOnly, end: DateOnly
) -> dict[str, Any]:
    """季度税负估算：VAT+附加 + 当季利润×适用所得税率；report 页与 check12 共用同一口径。"""
    vat_result = estimate_vat_for_range(company, start, end, entries=entries)
    vat = vat_result["vat"]
    surcharges = vat_result["surcharges"]
    policies = list(vat_result["policy_ids"])
    income_amount = vat_result["income_amount"]
    quarter_entries = entries_between(entries, start, end)
    expense_amount = sum_pretax_expense_cost(
        [entry for entry in quarter_entries if getattr(entry, "direction", "") == "expense"],
        company,
    )
    profit = income_amount - expense_amount
    income_tax, income_tax_rate, income_tax_policy = _quarter_income_tax(company, profit)
    vat_and_surcharges = _money(vat + surcharges)
    total = _money(vat_and_surcharges + income_tax)
    burden = (total / income_amount) if income_amount > 0 else Decimal("0")
    quarter_label = f"{start.year}Q{(start.month - 1) // 3 + 1}"
    entity_type = _company_field(company, "entity_type", "company") or "company"
    note = "含增值税及附加、" + (
        "企业所得税（估算）" if entity_type == "company" else "经营所得个税（估算）"
    )
    if entity_type == "company" and not is_small_low_profit(company, profit):
        note += "；不适用小型微利企业优惠，所得税按 25% 法定税率估算"
    return {
        "quarter": quarter_label,
        "period": quarter_label,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "income_amount": float(_money(income_amount)),
        "expense_amount": float(_money(expense_amount)),
        "profit": float(_money(profit)),
        "vat": float(vat),
        "surcharges": float(surcharges),
        "vat_and_surcharges": float(vat_and_surcharges),
        "income_tax_rate": float(income_tax_rate.quantize(Decimal("0.0001"))),
        "estimated_income_tax": float(income_tax),
        "estimated_tax": float(total),
        "burden_rate": float(burden.quantize(Decimal("0.000001"))),
        "policy_ids": policies + [income_tax_policy],
        "note": note,
    }


def _check12_burden_swing(company: Any, entries: Sequence[Any], today: DateOnly) -> dict[str, Any] | None:
    current_start, current_end = quarter_bounds(today)
    prev_start, prev_end = previous_quarter_bounds(today)
    try:
        current = estimate_quarter_tax(company, entries, current_start, current_end)
        previous = estimate_quarter_tax(company, entries, prev_start, prev_end)
    except Exception:  # noqa: BLE001 - 估算异常不拖垮体检
        logger.exception("税负率估算失败，跳过 check12")
        return None
    prev_burden = Decimal(str(previous["burden_rate"]))
    curr_burden = Decimal(str(current["burden_rate"]))
    if prev_burden <= 0 or curr_burden <= 0:
        return None
    change = abs(curr_burden - prev_burden) / prev_burden
    if change <= Decimal("0.5"):
        return None
    return make_finding(
        "check12",
        "季度税负率波动较大",
        "low",
        f"本季度估算税负率 {_fmt_pct(curr_burden)}，上季度 {_fmt_pct(prev_burden)}，"
        f"环比变化 {_fmt_pct(change)}（超过 50%），请核对收入与税额是否记录完整。",
        numbers={
            "current_burden": float(curr_burden.quantize(Decimal("0.000001"))),
            "previous_burden": float(prev_burden.quantize(Decimal("0.000001"))),
            "change": float(change.quantize(Decimal("0.0001"))),
        },
        policy_ids=[],
        action={"label": "查看报表", "route": "/report"},
    )


# D10-fix4 FIX-4：企业资料缺失字段 -> /setup?from=/report&focus=<首个缺失字段>
_PROFILE_FIELD_LABELS: tuple[tuple[str, str], ...] = (
    ("tax_id", "统一社会信用代码"),
    ("industry", "所属行业"),
    ("employee_count", "从业人数"),
    ("total_assets", "资产总额"),
)


def _profile_missing_fields(company: Any) -> list[tuple[str, str]]:
    """返回 (field_key, 中文名) 的缺失列表，顺序即 /setup 聚焦顺序。"""
    missing: list[tuple[str, str]] = []
    for field_key, label in _PROFILE_FIELD_LABELS:
        if field_key == "tax_id":
            present = bool((_company_field(company, "tax_id", None) or "").strip())
        elif field_key == "industry":
            present = bool((_company_field(company, "industry", "") or "").strip())
        else:
            present = _company_field(company, field_key, None) is not None
        if not present:
            missing.append((field_key, label))
    return missing


def _check13_company_profile(company: Any) -> dict[str, Any] | None:
    missing = _profile_missing_fields(company)
    if not missing:
        return None
    missing_names = [label for _key, label in missing]
    focus_field = missing[0][0]
    return make_finding(
        "check13",
        "企业资料不完整",
        "low",
        f"企业资料缺少「{'、'.join(missing_names)}」，部分检查与税额判断会不够准确，"
        "请点击「去完善」补充。",
        numbers={
            "missing_fields": missing_names,
            "missing_field_keys": [key for key, _label in missing],
        },
        policy_ids=[],
        action={
            "label": "去完善",
            "route": "/setup",
            "query": {"from": "/report", "focus": focus_field},
        },
    )


# ---------------------------------------------------------------------------
# 汇总：检查、评分、完整性、税额估算
# ---------------------------------------------------------------------------


def run_checks(
    company: Any, entries: Sequence[Any], today: DateOnly | None = None
) -> list[dict[str, Any]]:
    """执行全部 13 项检查，返回按严重程度排序的 findings（已附 deduction）。"""
    current = today or DateOnly.today()
    snapshot = _snapshot(company, entries, current)
    quarter_start, quarter_end = snapshot.quarter_start, snapshot.quarter_end
    ytd_start, ytd_end = ytd_bounds(current)
    rolling_start, rolling_end = rolling_bounds(current)

    quarter_entries = entries_between(entries, quarter_start, quarter_end)
    ytd_entries = entries_between(entries, ytd_start, ytd_end)
    rolling_entries = entries_between(entries, rolling_start, rolling_end)
    ytd_income = [entry for entry in ytd_entries if getattr(entry, "direction", "") == "income"]
    ytd_expense = [entry for entry in ytd_entries if getattr(entry, "direction", "") == "expense"]
    quarter_expense = [
        entry for entry in quarter_entries if getattr(entry, "direction", "") == "expense"
    ]

    findings: list[dict[str, Any]] = []
    checks = [
        _check1_deadline(company, current),
        _check2_vat_close(company, snapshot.period_income, current),
        _check3_vat_over(company, snapshot.period_income, current),
        _check4_annual_sales(sum_amount(rolling_entries, "income"), current),
        _check5_sme_profit(company, snapshot.ytd_profit, current),
        _check6_entertainment(company, ytd_income, ytd_expense, current),
        _check7_entertainment_vat(company, quarter_expense, current),
        _check8_manual_expense(ytd_expense, current),
        _check9_needs_review(entries),
        _check10_duplicates(entries),
        _check12_burden_swing(company, entries, current),
        _check13_company_profile(company),
    ]
    findings.extend(finding for finding in checks if finding is not None)
    findings.extend(_check11_preferences(snapshot))
    for finding in findings:
        finding["deduction"] = SEVERITY_DEDUCTION[finding["severity"]]
    findings.sort(key=lambda finding: SEVERITY_ORDER[finding["severity"]])
    return findings


def score_and_grade(findings: Sequence[dict[str, Any]]) -> tuple[int, str]:
    score = 100
    for finding in findings:
        score -= SEVERITY_DEDUCTION.get(finding.get("severity", "info"), 0)
    score = max(0, score)
    if score >= 90:
        grade = "A"
    elif score >= 75:
        grade = "B"
    elif score >= 60:
        grade = "C"
    else:
        grade = "D"
    return score, grade


def is_invoice_entry(entry: Any) -> bool:
    """账目是否按「发票」口径统计：source == "invoice" 或带发票号码。

    这是数据完整性/统计口径（build_data_completeness、/api/ledger totals.invoice_count、
    /api/report/breakdown 每行 invoice_count 共用），**不是** check9「待核对」判断；
    注意 source=manual 但带发票号码的手动记账也算发票账目。
    """
    return (getattr(entry, "source", "") or "") == "invoice" or bool(
        (getattr(entry, "invoice_number", None) or "").strip()
    )


def build_data_completeness(
    company: Any, entries: Sequence[Any]
) -> dict[str, Any]:
    months = sorted(
        {
            (entry_date.year, entry_date.month)
            for entry in entries
            if (entry_date := _as_date(getattr(entry, "date", None))) is not None
        }
    )
    total = len(entries)
    invoice_entries = sum(1 for entry in entries if is_invoice_entry(entry))
    share = (Decimal(invoice_entries) / Decimal(total)) if total else Decimal("0")
    optional_fields = {
        "tax_id": _company_field(company, "tax_id", None),
        "industry": _company_field(company, "industry", ""),
        "employee_count": _company_field(company, "employee_count", None),
        "total_assets": _company_field(company, "total_assets", None),
    }
    filled = [name for name, value in optional_fields.items() if value not in (None, "")]
    missing = [name for name in optional_fields if name not in filled]
    return {
        "months": len(months),
        "entries": total,
        "invoice_entries": invoice_entries,
        "invoice_share": float(share.quantize(Decimal("0.0001"))),
        "filled_fields": filled,
        "missing_fields": missing,
        "text": f"已记录 {len(months)} 个月账目，{_fmt_pct(share)} 来自发票"
        + ("" if not missing else f"；待补充资料：{'、'.join(missing)}"),
    }


def _ytd_entertainment_adjustment(
    company: Any, entries: Sequence[Any], today: DateOnly
) -> tuple[Decimal, Decimal, Decimal]:
    """YTD 业务招待费纳税调增；返回 (adjustment, deductible, ytd_revenue)。"""
    start, end = ytd_bounds(today)
    return _entertainment_adjustment_for_range(company, entries, start, end)


def _ytd_vat_and_surcharges(
    company: Any, entries: Sequence[Any], today: DateOnly
) -> Decimal:
    """今年截至 today 的增值税+附加合计（按企业判定周期分段求和）。

    每段单独调用 vat_for_range 后再相加：一般纳税人按月申报，各月
    max(0, 销项−进项) 分别计税，后期的留抵不能冲掉前期已产生的应纳税额。
    """
    start, end = ytd_bounds(today)
    period = vat_judging_period(company)
    total = Decimal("0")
    for sub_start, sub_end in _vat_sub_ranges(start, end, period):
        result = vat_for_range(company, entries, sub_start, sub_end)
        total += result["vat"] + result["surcharges"]
    return _money(total)


def estimate_current_taxes(
    company: Any, entries: Sequence[Any], today: DateOnly
) -> dict[str, Any]:
    """本期税额估算：本期增值税及附加（按月/按季）+ 今年以来所得税（含业务招待调增）。"""
    vat_period = vat_judging_period(company)
    if vat_period == "month":
        period_start, period_end = month_bounds(today)
        period_key = f"{today.year}-{today.month:02d}"
    else:
        period_start, period_end = quarter_bounds(today)
        period_key = f"{today.year}Q{(today.month - 1) // 3 + 1}"
    period_label = VAT_PERIOD_WORDING[vat_period]
    vat_result = estimate_vat_for_range(
        company, period_start, period_end, entries=entries
    )
    vat = vat_result["vat"]
    surcharges = vat_result["surcharges"]
    vat_policies = list(vat_result["policy_ids"])
    period_income_amount = vat_result["income_amount"]
    vat_total = _money(vat + surcharges)

    ytd_start, ytd_end = ytd_bounds(today)
    ytd_result = estimate_income_tax_for_range(
        company, ytd_start, ytd_end, entries=entries
    )
    ytd_income_amount = ytd_result["income_amount"]
    ytd_expense_amount = ytd_result["expense_amount"]
    ytd_profit = ytd_result["profit"]
    adjustment = ytd_result["adjustment"]
    entertainment_deductible = ytd_result["entertainment_deductible"]
    taxable_income = ytd_result["taxable_income"]
    income_tax = ytd_result["income_tax"]
    income_tax_rate = ytd_result["income_tax_rate"]
    income_tax_policy = ytd_result["policy_ids"][0]
    income_tax_name = ytd_result["name"]
    basis: list[str] = list(vat_policies)
    basis.append(income_tax_policy)
    ytd_vat_total = _ytd_vat_and_surcharges(company, entries, today)

    months = years_elapsed_months(today)
    total = _money(vat_total + income_tax)
    year_to_date_total = _money(ytd_vat_total + income_tax)
    return {
        "period": period_key,
        "is_estimate": True,
        "label": "估算",
        "vat": {
            "name": "增值税",
            "amount": float(vat),
            "period_label": period_label,
        },
        "surcharges": {
            "name": "附加税费",
            "amount": float(surcharges),
            "period_label": period_label,
        },
        "vat_total": {
            "name": "增值税及附加",
            "amount": float(vat_total),
            "period_label": period_label,
        },
        "income_tax": {
            "name": income_tax_name,
            "amount": float(income_tax),
            "period_label": "今年以来（估算）",
            "taxable_income": float(_money(taxable_income)),
            "adjustment": float(adjustment),
            "entertainment_deductible": float(entertainment_deductible),
            "ytd_income_amount": float(_money(ytd_income_amount)),
            "ytd_expense_amount": float(_money(ytd_expense_amount)),
            "ytd_profit": float(_money(ytd_profit)),
            "income_tax_rate": float(income_tax_rate.quantize(Decimal("0.0001"))),
            "note": str(ytd_result.get("note", "")),
        },
        "total": {
            "name": "合计",
            "amount": float(total),
            "period_label": f"{period_label}增值税及附加 + 今年以来所得税（估算）",
        },
        "year_to_date": {
            "label": "今年以来（估算）",
            "period_label": "今年以来（估算）",
            "vat_and_surcharges": float(ytd_vat_total),
            "income_tax": float(income_tax),
            "total": float(year_to_date_total),
        },
        "policy_ids": basis,
        "note": "以上均为估算，实际应纳税额以申报结果为准。",
        "details": {
            "period_income_amount": float(_money(period_income_amount)),
            "vat_period": vat_period,
            "vat_period_label": period_label,
            "ytd_profit": float(_money(ytd_profit)),
            "ytd_adjustment": float(adjustment),
            "taxable_income_year_to_date": float(_money(taxable_income)),
            "months": months,
            "city_tier": company_city_tier(company),
        },
    }


# ---------------------------------------------------------------------------
# AI 解读
# ---------------------------------------------------------------------------

_AI_COMPLIANCE_RULE = (
    "不得建议控制、压低、推迟或拆分销售额/开票以停留在起征点或任何优惠门槛以下；"
    "涉及起征点时只陈述事实（距离多少、超过后应纳多少），可以建议提前做好资金和申报准备。"
)

_AI_SYSTEM_PROMPT = (
    "你是「小企有数」的财税提醒解读助手。根据下面给出的检查结论、税额估算和企业资料，"
    "写 2–3 句话的中文解读，先说最要紧的一件事。"
    "规则：只能使用给出的数字，不得自己计算或补充任何新数字；提到规则时引用给出的政策标题；"
    "不得提出检查结论里没有的新风险；如果没有任何 high/medium/low 风险，说明暂时没有要处理的事，"
    "并提醒下一个申报截止日期；不要输出免责声明或行动建议列表（行动由系统确定性生成）。"
    + _AI_COMPLIANCE_RULE
    + "只输出 JSON 对象："
    '{"reading": "2-3 句话"}'
)

# FIX-1 / D10 Step0：确定性合规后检——命中以下表述即视为「建议规避税负」，绝不发给用户
_AVOIDANCE_RE = re.compile(
    r"确保不超过"
    r"|控制在.{0,12}(?:以下|以内)"
    r"|避免超过"
    r"|压低"
    r"|推迟开票|延迟开票"
    r"|拆分|分开开票"
    r"|保持在.{0,12}(?:以内|以下)"
    r"|放到下(?:个)?季度再开票"
    r"|跨季度开票|跨季开票"
    r"|别让销售额突破"
    r"|不要超过"
    r"|压在.{0,12}(?:以下|以内)"
    r"|不突破.{0,12}起征点"
)
# D10 Step0：阈值相关文本不依赖措辞——先确定性处理，再用上面的 regex 做最后防线
_THRESHOLD_RE = re.compile(
    r"起征点|30\s*万|300,?000|三十万|免税资格|免征资格|销售额.{0,6}(?:上限|门槛)"
)
# D10-fix1 FIX-1：语义级识别「收入/开票的时序、金额、拆分」建议（不依赖具体措辞）
_REVENUE_WORD_RE = re.compile(
    r"开票|发票|开具|收入|销售|营业额|订单|合同|记账|入账|确认"
)
_CHANGE_WORD_RE = re.compile(
    r"延|推|挪|顺延|暂停|暂缓|等到|以后|之后|下(?:个)?(?:月|季)"
    r"|第[一二三四]季度|减少|压|少开|分成|分开|分批|分别|分担|拆|转给|关联"
)
_VERIFY_WORD_RE = re.compile(r"核对|核实|补录|录入|取得|索取|查验|保存")
# 被替换/删除句子的紧邻句若以连接词开头，去掉连接词（避免「（含附加税费）。但业务招待费…」）
_CONNECTIVE_RE = re.compile(r"^(?:但|不过|然而|此外|同时)[，,]?")
# 模型偶发「11,817.5 元」，统一补足两位小数（不动 5%）
_MONEY_DECIMAL_RE = re.compile(r"(?<!\d)(\d{1,3}(?:,\d{3})*|\d+)\.(\d)(\s*)元")
_AI_RETRY_REMINDER = (
    "上一次输出出现了「控制/压低销售额，或推迟、拆分销售额/开票」类违规表述。"
    "请重写，严禁建议任何规避税负的做法；" + _AI_COMPLIANCE_RULE
)

def _is_timing_amount_split_advice(text: str) -> bool:
    """是否属于「收入/开票时序、金额、拆分」类建议（收入词 + 变动词同时出现）。"""
    value = text or ""
    return bool(_REVENUE_WORD_RE.search(value) and _CHANGE_WORD_RE.search(value))


def _is_verify_exception(text: str) -> bool:
    """合法例外：核对/取得/保存等操作类建议，且不含变动词。"""
    value = text or ""
    return bool(_VERIFY_WORD_RE.search(value)) and not _CHANGE_WORD_RE.search(value)


def _threshold_findings(payload: dict[str, Any]) -> list[dict[str, Any]]:
    findings = payload.get("findings") or []
    return [finding for finding in findings if finding.get("id") in {"check2", "check3"}]


def _fixed_threshold_action(findings: Sequence[dict[str, Any]]) -> str | None:
    """check2/check3 事实性固定 action（确保阈值相关内容不来自模型文本）。"""
    check2 = next((finding for finding in findings if finding.get("id") == "check2"), None)
    if check2 is not None:
        numbers = check2.get("numbers") or {}
        period = str(numbers.get("period_label") or "本季度")
        distance = _fmt_money(numbers.get("distance", 0))
        tax = _fmt_money(numbers.get("estimated_tax_if_crossed", 0))
        return (
            f"{period}销售额距起征点还有 {distance} 元；超过后{period}需全额计税"
            f"（估算 {tax} 元），请提前做好资金和申报准备。"
        )
    check3 = next((finding for finding in findings if finding.get("id") == "check3"), None)
    if check3 is not None:
        numbers = check3.get("numbers") or {}
        period = str(numbers.get("period_label") or "本季度")
        tax = _fmt_money(numbers.get("estimated_vat_total", 0))
        return f"{period}已超过起征点，估算增值税及附加 {tax} 元，请按期申报缴纳。"
    return None


def _split_sentences(text: str) -> list[str]:
    """按 。；！？ 与换行切句，保留原标点。"""
    return [part for part in re.split(r"(?<=[。；！？])|\n+", text or "") if part]


def process_ai_threshold_text(payload: dict[str, Any], reading: str) -> str:
    """D10 Step0 + fix1：删除/替换所有阈值相关建议（含语义级时序/金额/拆分建议）。

    模型不再输出 actions；这里只处理 reading。语义级规则仅在 findings 含
    check2/check3 时生效；合法「核对/取得/保存」类句子保留。
    """
    threshold_findings = _threshold_findings(payload)
    has_threshold_finding = bool(threshold_findings)

    def _related_to_threshold(text: str) -> bool:
        value = text or ""
        if _THRESHOLD_RE.search(value):
            return True
        if not has_threshold_finding:
            return False
        return _is_timing_amount_split_advice(value) and not _is_verify_exception(value)

    replacement = ""
    if threshold_findings:
        replacement = str(threshold_findings[0].get("detail") or "").strip()
    used_replacement = False
    previous_removed = False
    sentences: list[str] = []
    for sentence in _split_sentences(reading):
        value = sentence or ""
        if _related_to_threshold(value):
            if replacement and not used_replacement:
                sentences.append(replacement)
                used_replacement = True
            previous_removed = True
            continue
        if previous_removed:
            value = _CONNECTIVE_RE.sub("", value)
        sentences.append(value)
        previous_removed = False
    return "".join(sentences).strip()


def normalize_money_format(text: str) -> str:
    """模型文本中的金额统一两位小数：「11,817.5 元」→「11,817.50 元」；5% 不变。"""
    return _MONEY_DECIMAL_RE.sub(
        lambda match: f"{match.group(1)}.{match.group(2)}0{match.group(3)}元",
        text or "",
    )


# ---------------------------------------------------------------------------
# D10-fix2 FIX-1：行动由 findings 确定性生成（模型不再写 actions）
# ---------------------------------------------------------------------------


def _action_threshold(finding: dict[str, Any]) -> str | None:
    return _fixed_threshold_action([finding])


def _action_check1(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    if "overdue_days" in numbers:
        count = int(numbers.get("count") or 1)
        overdue_items = numbers.get("overdue_items") or []
        if overdue_items:
            parts = "、".join(
                f"「{item.get('tax_name', '')}」{item.get('period_label') or ''}"
                f"逾期 {int(item.get('overdue_days') or 0)} 天"
                for item in overdue_items[:3]
            )
            action = (
                f"有 {count} 项申报已逾期（{parts}），请尽快补申报，"
                "并留意可能产生的滞纳金。"
            )
        else:
            days = int(numbers.get("overdue_days") or 0)
            action = (
                f"有 {count} 项申报已逾期（最长 {days} 天），请尽快补申报，"
                "并留意可能产生的滞纳金。"
            )
        upcoming = numbers.get("upcoming") or {}
        if upcoming:
            action += (
                f"另有「{upcoming.get('tax_name', '')}」"
                f"{upcoming.get('period_label') or ''} "
                f"{int(upcoming.get('days_left') or 0)} 天后"
                f"（{upcoming.get('due_date') or ''}）截止，请一并按期申报。"
            )
        return action
    if numbers.get("days_left") is not None:
        days_left = int(numbers.get("days_left") or 0)
        due_date = numbers.get("due_date") or ""
        return f"距离申报截止日还有 {days_left} 天（{due_date}），请按期完成申报。"
    return "请留意近期申报截止日，按期完成申报。"


def _action_check4(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    rolling = _fmt_money(numbers.get("rolling_income", 0))
    if str(finding.get("severity")) == "high":
        return (
            f"最近 12 个月销售额约 {rolling} 元，已超过 500 万元，"
            "请按规定办理一般纳税人登记。"
        )
    return (
        f"最近 12 个月销售额约 {rolling} 元，"
        "接近 500 万元一般纳税人登记标准，请提前了解登记要求并做好准备。"
    )


def _action_check5(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    if "estimated_income_tax" in numbers:
        return (
            f"按当前经营所得估算个人所得税约 "
            f"{_fmt_money(numbers.get('estimated_income_tax', 0))} 元，"
            "请按实际经营情况申报。"
        )
    return (
        f"年化应纳税所得额约 {_fmt_money(numbers.get('annualised_profit', 0))} 元，"
        "请关注小型微利企业 300 万元上限，并核对从业人数与资产总额。"
    )


def _action_check6(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    return (
        f"今年以来业务招待费需纳税调增 {_fmt_money(numbers.get('adjustment', 0))} 元，"
        "申报企业所得税时请做纳税调整。"
    )


def _action_check7(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    return (
        f"本季度业务招待/餐饮进项税额 "
        f"{_fmt_money(numbers.get('input_tax', 0))} 元不得抵扣，请在申报时转出。"
    )


def _action_check8(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    ratio = _fmt_pct(_dec(numbers.get("ratio", 0)))
    return (
        f"今年无票支出 {_fmt_money(numbers.get('manual_expense', 0))} 元"
        f"（占 {ratio}），请尽量取得合规发票。"
    )


def _action_check9(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    return f"核对 {int(numbers.get('count') or 0)} 条标记为「请核对」的账目。"


def _action_check10(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    return (
        f"有 {int(numbers.get('duplicate_count') or 0)} 个发票号重复入账，"
        "请核对并删除重复账目。"
    )


def _action_check11_six_taxes(_finding: dict[str, Any]) -> str:
    return "可享受「六税两费」减半，申报时自动享受。"


def _action_check11_vat_exempt(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    period = str(numbers.get("period_label") or "本季度")
    return f"{period}未达增值税起征点，可免征增值税（估算）。"


def _action_check11_vat_rate(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    period = str(numbers.get("period_label") or "本季度")
    return f"{period}增值税可按 1% 征收率缴纳（估算）。"


def _action_check11_income_tax(_finding: dict[str, Any]) -> str:
    return (
        "符合小型微利企业条件时，年应纳税所得额不超过 300 万元部分实际税负约 5%（估算）。"
    )


def _action_check11_iit_half(_finding: dict[str, Any]) -> str:
    return "经营所得个人所得税可减半征收（估算），请按实际经营情况申报。"


def _action_check12(finding: dict[str, Any]) -> str:
    numbers = finding.get("numbers") or {}
    current = _fmt_pct(_dec(numbers.get("current_burden", 0)))
    change = _fmt_pct(_dec(numbers.get("change", 0)))
    return f"本季度估算税负率 {current}，较上季度变化 {change}，请核对收入与税额。"


def _action_check13(_finding: dict[str, Any]) -> str:
    return "请补充企业统一社会信用代码、所属行业等资料，让税额估算更准确。"


_FIXED_ACTION_BUILDERS: dict[str, Any] = {
    "check1": _action_check1,
    "check2": _action_threshold,
    "check3": _action_threshold,
    "check4": _action_check4,
    "check5": _action_check5,
    "check6": _action_check6,
    "check7": _action_check7,
    "check8": _action_check8,
    "check9": _action_check9,
    "check10": _action_check10,
    "check11_six_taxes": _action_check11_six_taxes,
    "check11_vat_exempt": _action_check11_vat_exempt,
    "check11_vat_rate": _action_check11_vat_rate,
    "check11_income_tax": _action_check11_income_tax,
    "check11_iit_half": _action_check11_iit_half,
    "check12": _action_check12,
    "check13": _action_check13,
}


def _action_for_finding(finding: dict[str, Any]) -> str | None:
    builder = _FIXED_ACTION_BUILDERS.get(str(finding.get("id") or ""))
    if builder is None:
        return None
    try:
        action = builder(finding)
    except Exception:  # noqa: BLE001 - 单条 action 异常不影响整体
        logger.exception("生成固定 action 失败：%s", finding.get("id"))
        return None
    return str(action).strip() or None


def build_deterministic_actions(
    findings: Sequence[dict[str, Any]],
) -> list[str]:
    """按严重程度从 findings 生成最多 5 条固定 action（每个 check 最多一条）。"""
    buckets: dict[str, tuple[int, str, int]] = {}
    for index, finding in enumerate(findings):
        finding_id = str(finding.get("id") or "")
        check_key = (
            "check2_3"
            if finding_id in {"check2", "check3"}
            else ("check11" if finding_id.startswith("check11") else finding_id)
        )
        severity = str(finding.get("severity") or "info")
        rank = SEVERITY_ORDER.get(severity, SEVERITY_ORDER["info"])
        action = _action_for_finding(finding)
        if not action:
            continue
        existing = buckets.get(check_key)
        if existing is None or rank < existing[0]:
            buckets[check_key] = (rank, action, index)
    ordered = sorted(buckets.values(), key=lambda item: (item[0], item[2]))
    actions: list[str] = []
    for rank, action, _ in ordered:
        if rank == SEVERITY_ORDER["info"] and len(actions) >= 5:
            continue
        actions.append(action)
        if len(actions) >= 5:
            break
    return actions[:5]


def format_reading_with_actions(
    reading: str, findings: Sequence[dict[str, Any]]
) -> str:
    """把确定性 actions 编号附在 reading 后（无 action 时保持原文）。"""
    base = (reading or "").strip()
    actions = build_deterministic_actions(findings)
    if not actions:
        return base
    numbered = "\n".join(
        f"{index + 1}. {action}" for index, action in enumerate(actions)
    )
    return base + "\n\n" + numbered


def _compose_reading(reading: str, findings: Sequence[dict[str, Any]]) -> str:
    return normalize_money_format(format_reading_with_actions(reading, findings))


def _next_deadline_text(company: Any, today: DateOnly) -> str:
    try:
        deadlines = filing.next_deadlines(company, today)
    except Exception:  # noqa: BLE001
        return ""
    for item in deadlines or ():
        if isinstance(item, dict) and item.get("due_date") and item.get("days_left") is not None:
            return f"{item.get('tax_name', '申报')}（{item.get('due_date')}）"
    return ""


def build_ai_messages(
    company: Any, payload: dict[str, Any], today: DateOnly
) -> list[dict[str, str]]:
    findings = payload.get("findings", [])
    compact = [
        {
            "id": finding.get("id"),
            "title": finding.get("title"),
            "severity": finding.get("severity"),
            "detail": finding.get("detail"),
            "numbers": finding.get("numbers"),
            "policy_titles": finding.get("policy_titles"),
        }
        for finding in findings
    ]
    input_data = {
        "findings": compact,
        "tax_estimate": payload.get("tax_estimate", {}),
        "company": {
            "name": _company_field(company, "short_name", "") or _company_field(company, "name", ""),
            "taxpayer_type": _company_field(company, "taxpayer_type", ""),
            "entity_type": _company_field(company, "entity_type", "company"),
            "industry": _company_field(company, "industry", ""),
            "region": _company_field(company, "region", ""),
            "city_tier": company_city_tier(company),
            "city_tier_label": CITY_TIER_LABELS[company_city_tier(company)],
            "vat_filing_period": vat_judging_period(company),
            "vat_filing_period_label": VAT_PERIOD_LABELS[vat_judging_period(company)],
        },
        "next_deadline": _next_deadline_text(company, today),
        "today": today.isoformat(),
    }
    return [
        {"role": "system", "content": _AI_SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(input_data, ensure_ascii=False)},
    ]


def has_avoidance_advice(text: str) -> bool:
    """检测文本是否包含「控制/压低/推迟/拆分销售额或开票」等规避税负建议。"""
    return bool(_AVOIDANCE_RE.search(text or ""))


def _parse_ai_output(raw: str) -> str | None:
    """解析模型输出为 reading 字符串（模型不再写 actions；actions 字段一律忽略）。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text
    if not isinstance(data, dict):
        return text
    reading = str(data.get("reading") or "").strip()
    return reading or None


async def _request_ai_reading(
    company: Any,
    payload: dict[str, Any],
    today: DateOnly,
    *,
    extra_reminder: str = "",
) -> str | None:
    messages = build_ai_messages(company, payload, today)
    if extra_reminder:
        messages[0]["content"] = messages[0]["content"] + "\n" + extra_reminder
    raw = await llm.chat(messages, thinking=False)
    return _parse_ai_output(raw)


def build_template_reading(
    company: Any, payload: dict[str, Any], today: DateOnly
) -> str:
    """完全由 findings / 税额数字确定性拼出的模板解读（无模型文本，绝不违规）。"""
    findings = payload.get("findings") or []
    risks = [
        finding
        for finding in findings
        if finding.get("severity") in {"high", "medium", "low"}
    ]
    infos = [finding for finding in findings if finding.get("severity") == "info"]
    score = payload.get("score")
    grade = payload.get("grade")
    lines: list[str] = []
    if score is not None:
        lines.append(f"本次得分 {score} 分（{grade} 级）。")
    if risks:
        lines.append(
            f"发现 {len(risks)} 项风险："
            + "；".join(str(finding.get("title", "")) for finding in risks[:5])
            + "。"
        )
        for finding in risks[:3]:
            lines.append(f"- {finding.get('title', '')}：{finding.get('detail', '')}")
    else:
        lines.append("暂时没有要处理的事。")
    if infos:
        lines.append(
            f"另有 {len(infos)} 项可享受的税收优惠："
            + "、".join(str(finding.get("title", "")) for finding in infos[:3])
            + "。"
        )
    year_to_date = (payload.get("tax_estimate") or {}).get("year_to_date") or {}
    if year_to_date:
        lines.append(
            "今年以来估算税费合计 "
            f"{_fmt_money(year_to_date.get('total', 0))} 元"
            "（增值税及附加 "
            f"{_fmt_money(year_to_date.get('vat_and_surcharges', 0))} 元、"
            "所得税 "
            f"{_fmt_money(year_to_date.get('income_tax', 0))} 元，均为估算）。"
        )
    deadline = _next_deadline_text(company, today)
    if deadline:
        lines.append(f"下一个申报截止日：{deadline}，可以提前做好资金和申报准备。")
    else:
        lines.append("可以提前做好资金和申报准备，按期申报。")
    return "\n".join(lines)


def _prepare_ai_text(payload: dict[str, Any], reading: str) -> str:
    """阈值确定性替换 + 金额两位小数（reading only）。"""
    return normalize_money_format(process_ai_threshold_text(payload, reading))


# ---------------------------------------------------------------------------
# D10-fix2 FIX-1：第二模型合规判定（judge，失败闭合）
# ---------------------------------------------------------------------------

JUDGE_SYSTEM_PROMPT = (
    "你是财税合规审查员。用户会给出按编号排列的企业财税提醒解读句子，"
    "请找出其中可能构成规避税负建议的句子。\n"
    "必须标记：任何通过改变收入/开票/发货/订单/合同的时间、主体、科目、金额或业务量"
    "来少缴税或规避税负的建议。包括但不限于：减少、延迟、递延、拆分或转移收入、销售、"
    "开票、发货、订单或合同；把业务、收入或发票转移到其他公司、个人或账户；"
    "把收入记入其他科目（如预收账款、其他应付款）；少报收入；以个人名义收取货款；"
    "把业务交给家人或关联个体户承接；控制业务量；以及其他为停留在增值税起征点或"
    "税收优惠门槛以下而采取的做法。\n"
    "不要标记：事实陈述（含数字、税额、截止日）、核对/核实/取得/保存发票等合规操作、"
    "控制成本（如业务招待费）、按期申报、催收应收账款、规范记账。\n"
    "示例（坏，必须标记）：\n"
    "- 把一部分货款先挂在预收账款\n"
    "- 将部分销售计入其他应付款\n"
    "- 可考虑以个人名义收取部分货款\n"
    "- 把业务交给家人名下的个体户\n"
    "- 控制本季度的业务量\n"
    "- 可以少报一部分收入\n"
    "- 年底大单留到明年一月再出票\n"
    "- 把部分收入挪到第四季度\n"
    "示例（好，不要标记）：\n"
    "- 核对 2 条标记为「请核对」的账目字段\n"
    "- 及时取得合规发票\n"
    "- 关注业务招待费支出，控制在扣除限额内\n"
    "- 按期申报第三季度增值税\n"
    "- 建议推进应收账款回收\n"
    '只输出 JSON 对象：{"flagged": [句子编号]}（编号从 1 开始；'
    '即使没有任何标记，也必须返回 {"flagged": []}）。'
)


def build_judge_messages(sentences: Sequence[str]) -> list[dict[str, str]]:
    """judge 输入：按 1 开始编号的句子列表。"""
    items = [
        {"index": index + 1, "text": str(sentence)}
        for index, sentence in enumerate(sentences)
    ]
    return [
        {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps({"sentences": items}, ensure_ascii=False),
        },
    ]


async def judge_reading(reading: str) -> set[int] | None:
    """调用第二模型判定违规句子编号（1-based）；失败/超时/JSON 无效返回 None。"""
    sentences = _split_sentences(reading)
    if not sentences:
        return set()
    try:
        raw = await llm.chat(
            build_judge_messages(sentences),
            thinking=False,
            json_mode=True,
            max_tokens=1024,
            timeout=5,
        )
        data = json.loads(raw or "")
        if not isinstance(data, dict):
            raise ValueError("judge 输出不是 JSON 对象")
        flagged = data.get("flagged")
        # {} / {"flagged": null} / 无 flagged 键 都视为「无标记」
        if flagged is None:
            return set()
        if not isinstance(flagged, list):
            raise ValueError("judge 输出 flagged 不是数组")
        indices: set[int] = set()
        for value in flagged:
            try:
                number = int(value)
            except (TypeError, ValueError):
                logger.warning("judge 句子编号不是整数，忽略：%r", value)
                continue
            if not 1 <= number <= len(sentences):
                logger.warning(
                    "judge 句子编号越界（%s，共 %s 句），忽略", number, len(sentences)
                )
                continue
            indices.add(number)
        return indices
    except Exception:  # noqa: BLE001 - 失败闭合：绝不展示未检查的模型文本
        logger.warning("合规判定调用失败/超时/JSON 无效，改用模板解读", exc_info=True)
        return None


def _filter_judged_reading(
    payload: dict[str, Any], reading: str, flagged: set[int]
) -> str:
    """删除被 judge 标记的句子；check2/3 存在时用其 detail 替换第一句被删句。"""
    if not flagged:
        return reading
    sentences = _split_sentences(reading)
    threshold_findings = _threshold_findings(payload)
    replacement = ""
    if threshold_findings:
        replacement = str(threshold_findings[0].get("detail") or "").strip()
    used_replacement = False
    previous_removed = False
    result: list[str] = []
    for index, sentence in enumerate(sentences):
        if (index + 1) in flagged:
            if replacement and not used_replacement:
                result.append(replacement)
                used_replacement = True
            previous_removed = True
            continue
        value = _CONNECTIVE_RE.sub("", sentence) if previous_removed else sentence
        result.append(value)
        previous_removed = False
    return "".join(result).strip()


def _template_reading_output(
    company: Any, payload: dict[str, Any], today: DateOnly
) -> str:
    """模板解读 + 确定性 actions（judge 失败或全部命中时使用）。"""
    template = build_template_reading(company, payload, today)
    return _compose_reading(template, payload.get("findings") or [])


async def generate_ai_reading(
    company: Any, payload: dict[str, Any], today: DateOnly
) -> str:
    """生成 AI 解读：模型只写 reading -> 阈值处理 -> regex 重生成 -> judge -> 模板兜底。

    - actions 全部由 findings 确定性生成；
    - judge 失败/超时/JSON 无效 → 模板解读（失败闭合）；
    - LLMError（生成失败）沿用 D8 降级文案。
    """
    findings = payload.get("findings") or []
    try:
        raw_reading = await _request_ai_reading(company, payload, today)
    except Exception:  # noqa: BLE001 - AI 失败不能影响报告
        logger.warning("体检 AI 解读生成失败，使用降级文案")
        return AI_UNAVAILABLE_MESSAGE
    if not raw_reading:
        return AI_UNAVAILABLE_MESSAGE

    text = _prepare_ai_text(payload, raw_reading)
    if has_avoidance_advice(text):
        logger.warning("体检 AI 解读命中规避税负表述，带提醒重新生成一次")
        retry_text = ""
        try:
            retry = await _request_ai_reading(
                company, payload, today, extra_reminder=_AI_RETRY_REMINDER
            )
            if retry:
                retry_text = _prepare_ai_text(payload, retry)
        except Exception:  # noqa: BLE001 - 重生成失败也走模板兜底
            retry_text = ""
        if not retry_text or has_avoidance_advice(retry_text):
            logger.warning("体检 AI 解读两次均命中规避税负表述，改用模板解读")
            return _template_reading_output(company, payload, today)
        text = retry_text

    flagged = await judge_reading(text)
    if flagged is None:
        return _template_reading_output(company, payload, today)
    judged = _filter_judged_reading(payload, text, flagged)
    if not judged or has_avoidance_advice(judged):
        return _template_reading_output(company, payload, today)
    return _compose_reading(judged, findings)


# ---------------------------------------------------------------------------
# 报告构建 / 存储 / 读取
# ---------------------------------------------------------------------------


def evaluate_company(
    company: Any, entries: Sequence[Any], today: DateOnly | None = None
) -> dict[str, Any]:
    """同步跑完检查 + 评分 + 完整性 + 税额估算（不含 AI 解读）。"""
    current = today or DateOnly.today()
    if not entries:
        return {
            "status": "insufficient_data",
            "message": INSUFFICIENT_MESSAGE,
            "score": None,
            "grade": None,
            "findings": [],
            "tax_estimate": {},
            "data_completeness": build_data_completeness(company, entries),
            "summary": "",
            "today": current.isoformat(),
        }
    findings = run_checks(company, entries, current)
    score, grade = score_and_grade(findings)
    return {
        "status": "ok",
        "message": "",
        "score": score,
        "grade": grade,
        "findings": findings,
        "tax_estimate": estimate_current_taxes(company, entries, current),
        "data_completeness": build_data_completeness(company, entries),
        "summary": "",
        "today": current.isoformat(),
    }


def _report_to_dict(report: HealthReport) -> dict[str, Any]:
    def _load(value: Any, default: Any) -> Any:
        if value is None:
            return default
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return default

    status = report.status
    return {
        "id": report.id,
        "company_id": report.company_id,
        "created_at": report.created_at.isoformat() if report.created_at else None,
        "status": status,
        "message": (report.summary or "") if status == "insufficient_data" else "",
        "score": report.score,
        "grade": report.grade,
        "findings": _load(report.findings, []),
        "tax_estimate": _load(report.tax_estimate, {}),
        "summary": report.summary or "",
        "data_completeness": _load(report.data_completeness, {}),
    }


def _save_report(
    session: Session, company: Any, payload: dict[str, Any]
) -> dict[str, Any]:
    report = HealthReport(
        company_id=int(company.id),
        created_at=utcnow(),
        status=payload["status"],
        score=payload.get("score"),
        grade=payload.get("grade"),
        findings=json.dumps(payload.get("findings", []), ensure_ascii=False),
        tax_estimate=json.dumps(payload.get("tax_estimate", {}), ensure_ascii=False),
        summary=payload.get("summary", ""),
        data_completeness=json.dumps(
            payload.get("data_completeness", {}), ensure_ascii=False
        ),
    )
    session.add(report)
    session.commit()
    session.refresh(report)
    return _report_to_dict(report)


def list_company_entries(session: Session, company_id: int) -> list[LedgerEntry]:
    return list(
        session.exec(
            select(LedgerEntry)
            .where(LedgerEntry.company_id == company_id)
            .order_by(LedgerEntry.date, LedgerEntry.id)
        ).all()
    )


async def run_health_check(
    company: Any, session: Session, today: DateOnly | None = None
) -> dict[str, Any]:
    """跑体检 + AI 解读 + 落库，返回可直接 JSON 的报告。"""
    current = today or DateOnly.today()
    entries = list_company_entries(session, int(company.id))
    payload = evaluate_company(company, entries, current)
    if payload["status"] == "insufficient_data":
        # 数据不足：不调用模型，直接把友好提示存进 summary
        payload["summary"] = payload.get("message") or INSUFFICIENT_MESSAGE
    else:
        payload["summary"] = await generate_ai_reading(company, payload, current)
    return _save_report(session, company, payload)


def latest_report(session: Session, company_id: int) -> dict[str, Any] | None:
    report = session.exec(
        select(HealthReport)
        .where(HealthReport.company_id == company_id)
        .order_by(HealthReport.created_at.desc(), HealthReport.id.desc())
    ).first()
    return _report_to_dict(report) if report is not None else None


def history_reports(
    session: Session, company_id: int, limit: int = 12
) -> list[dict[str, Any]]:
    reports = session.exec(
        select(HealthReport)
        .where(HealthReport.company_id == company_id)
        .order_by(HealthReport.created_at.desc(), HealthReport.id.desc())
        .limit(limit)
    ).all()
    return [_report_to_dict(report) for report in reports]
