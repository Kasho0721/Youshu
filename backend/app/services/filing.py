"""申报日历：周期/截止日计算、按月的申报事项、已申报记录与 .ics 导出。

数据源：backend/knowledge/data/filing_deadlines.json（税总办征科函〔2025〕64号）。
设计约束：
- 所有日期逻辑都接受注入的 today，便于测试确定性；
- 申报期截止日只来自 JSON；未覆盖年份不猜日期：due_date / days_left 返回 None + note；
- 季度申报在 1 / 4 / 7 / 10 月申报上一季度；月度申报在当月申报上月；
- 估算复用 health_check 的 tax_calc 口径（禁止另写一套）。
"""

from __future__ import annotations

import calendar
import json
import logging
import re
from datetime import date as DateOnly
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from app.config import BACKEND_DIR
from app.db import engine
from app.models import FilingRecord, utcnow
from app.services.vat_period import vat_judging_period

FILING_DEADLINES_PATH = BACKEND_DIR / "knowledge" / "data" / "filing_deadlines.json"
# 政策知识库目录（测试可 monkeypatch 到 tmp_path 验证跨年政策回退）
KNOWLEDGE_DIR = BACKEND_DIR / "knowledge"

MONTHLY = "monthly"
QUARTERLY = "quarterly"
ANNUAL = "annual"

# 首页提醒/check1 的逾期窗口（天）
OVERDUE_DAYS = 60

# 未公布月份只给法定规则，绝不猜日期
_UNPUBLISHED_RULE = "按规定一般为次月 15 日前，遇节假日顺延，具体日期以税务总局公告为准。"
_POLICY_FILE_RE = re.compile(r"filing-calendar-(\d{4})\.md")


def _calendar_policy_years() -> list[int]:
    """知识库中已有的 filing-calendar-{year}.md 年份（升序）。"""
    directory = Path(KNOWLEDGE_DIR)
    if not directory.is_dir():
        return []
    try:
        paths = list(directory.glob("filing-calendar-*.md"))
    except OSError:
        return []
    years: list[int] = []
    for path in paths:
        match = _POLICY_FILE_RE.fullmatch(path.name)
        if match:
            years.append(int(match.group(1)))
    return sorted(years)


def policy_id_for(year: int | None = None) -> str:
    """返回对应年份的申报日历政策 id；该年政策不存在时退回最新已有年份。

    绝不返回知识库中不存在的 policy id（没有任何 filing-calendar-*.md 时抛错）。
    """
    years = _calendar_policy_years()
    if not years:
        raise RuntimeError(
            "知识库缺少 filing-calendar-*.md 政策文件，无法生成申报日历"
        )
    if year is not None and int(year) in years:
        return f"filing-calendar-{int(year)}"
    return f"filing-calendar-{max(years)}"


def unpublished_period_note(year: int) -> str:
    """未公布月份的统一提示：待公布 + 法定申报期限规则。"""
    return f"{year} 年申报期限待税务总局公布。{_UNPUBLISHED_RULE}"

logger = logging.getLogger(__name__)

# 季度申报月份：1 月报上一年 Q4，4 月报 Q1，7 月报 Q2，10 月报 Q3
QUARTERLY_FILING_MONTHS = (1, 4, 7, 10)
_QUARTER_OF_MONTH = {1: 4, 4: 1, 7: 2, 10: 3}
_QUARTER_END_MONTH = {1: 3, 2: 6, 3: 9, 4: 12}
# 季度申报的申报月份：Q1->4 月、Q2->7 月、Q3->10 月、Q4->次年 1 月
_QUARTER_DUE_MONTH = {1: 4, 2: 7, 3: 10}

# 最多向后查找 36 个月（3 年）；超出仍无数据则返回 None
_LOOKAHEAD_MONTHS = 36

_ANNUAL_MONTH = {"eit_annual": 5, "iit_annual": 3}
_ANNUAL_TAX_NAME = {
    "eit_annual": "企业所得税汇算清缴",
    "iit_annual": "经营所得个人所得税汇算清缴",
}


_FILING_PERIOD_BY_VAT = {"quarter": QUARTERLY, "month": MONTHLY}


def _filing_vat_period(company: Any) -> str:
    """公司增值税判定周期 → 申报日历的 quarterly/monthly。"""
    return _FILING_PERIOD_BY_VAT[vat_judging_period(company)]


def filing_periods(
    taxpayer_type: str, vat_period: str | None = None
) -> list[dict[str, str]]:
    """返回企业需要关注的申报周期（tax_name + period）。

    - 小规模纳税人增值税及附加税费：跟随 vat_filing_period（默认按季，D21 支持按月）
    - 一般纳税人增值税及附加税费：按月申报
    - 企业所得税预缴：按季申报
    - 工资薪金个税代扣：按月申报
    """
    vat_period = vat_period or (MONTHLY if taxpayer_type == "general" else QUARTERLY)
    return [
        {"tax_name": "增值税及附加税费", "period": vat_period},
        {"tax_name": "企业所得税预缴", "period": QUARTERLY},
        {"tax_name": "工资薪金个税代扣", "period": MONTHLY},
    ]


def _load_deadline_data() -> dict[str, Any]:
    """读取申报截止日 JSON；文件缺失/损坏时返回空字典（调用方给出 None + note）。"""
    try:
        data = json.loads(FILING_DEADLINES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _deadlines_for_year(data: dict[str, Any], year: int) -> dict[str, Any]:
    deadlines = data.get("deadlines")
    if not isinstance(deadlines, dict):
        return {}
    year_data = deadlines.get(str(year))
    return year_data if isinstance(year_data, dict) else {}


def _deadline_date(data: dict[str, Any], year: int, month: int) -> DateOnly | None:
    raw = _deadlines_for_year(data, year).get(str(month))
    if not isinstance(raw, str):
        return None
    try:
        return DateOnly.fromisoformat(raw.strip())
    except ValueError:
        return None


def _next_filing_deadline(
    today: DateOnly, period: str, data: dict[str, Any]
) -> tuple[DateOnly, int, int] | None:
    """从 today 起向后找最近一个未过期的申报截止日。

    返回 (due_date, filing_year, filing_month)；找不到返回 None（数据未覆盖，不猜日期）。
    """
    year, month = today.year, today.month
    for _ in range(_LOOKAHEAD_MONTHS):
        candidate = period == QUARTERLY and month not in QUARTERLY_FILING_MONTHS
        if not candidate:
            due = _deadline_date(data, year, month)
            if due is not None and due >= today:
                return (due, year, month)
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return None


def _previous_filing_deadline(
    today: DateOnly, period: str, data: dict[str, Any]
) -> tuple[DateOnly, int, int] | None:
    """从 today 起向前找最近一个已经过去的申报截止日（用于逾期提醒）。"""
    year, month = today.year, today.month
    for _ in range(_LOOKAHEAD_MONTHS):
        candidate = period == QUARTERLY and month not in QUARTERLY_FILING_MONTHS
        if not candidate:
            due = _deadline_date(data, year, month)
            if due is not None and due < today:
                return (due, year, month)
        if month == 1:
            year, month = year - 1, 12
        else:
            month -= 1
    return None


def _period_label(period: str, filing_year: int, filing_month: int) -> str:
    """申报期标签：月度显示所属月份，季度显示所属季度。"""
    if period == MONTHLY:
        if filing_month == 1:
            label_year, label_month = filing_year - 1, 12
        else:
            label_year, label_month = filing_year, filing_month - 1
        return f"{label_year}年{label_month}月"
    label_year = filing_year - 1 if filing_month == 1 else filing_year
    return f"{label_year}年第{_QUARTER_OF_MONTH[filing_month]}季度"


def _missing_note(today: DateOnly, data: dict[str, Any]) -> str:
    """数据未覆盖时给用户/开发者的中文提示（不猜日期）。"""
    covered_years = []
    deadlines = data.get("deadlines")
    if isinstance(deadlines, dict):
        covered_years = sorted(int(key) for key in deadlines if str(key).isdigit())
    if not covered_years:
        return "申报日历数据缺失，请更新 knowledge/data/filing_deadlines.json 后再查看"
    if today.year not in covered_years:
        return f"申报日历暂无 {today.year} 年数据，请更新申报日历后再查看"
    return f"申报日历数据暂未覆盖 {max(covered_years) + 1} 年，请更新申报日历后再查看"


def company_created_date(company: Any) -> DateOnly:
    """企业在本应用的入驻日期（Company.created_at 的本地日期）。

    语义（D10-fix2 FIX-2）：只有入驻日及以后到期的未申报项才算「逾期」，
    入驻前的历史申报不猜测、不告警。created_at 缺失/异常时保守返回 date.max，
    即任何历史项都不算逾期。
    """
    created_at = getattr(company, "created_at", None)
    if created_at is None:
        return DateOnly.max
    # 注意 datetime 是 date 的子类，必须先判断 datetime
    if isinstance(created_at, datetime):
        try:
            # aware 时间转本地日期；naive 时间按本地墙钟日期（不发生时区平移）
            return created_at.astimezone().date()
        except (OverflowError, OSError, ValueError):
            return DateOnly.max
    if isinstance(created_at, DateOnly):
        return created_at
    return DateOnly.max


# ---------------------------------------------------------------------------
# 已申报记录
# ---------------------------------------------------------------------------


def _filed_map(company_id: int) -> dict[str, FilingRecord]:
    if not company_id:
        return {}
    try:
        with Session(engine) as session:
            records = session.exec(
                select(FilingRecord).where(FilingRecord.company_id == company_id)
            ).all()
    except Exception:  # noqa: BLE001 - 未建表/单测环境下降级为「无已申报记录」
        logger.warning("读取已申报记录失败，按未申报处理", exc_info=True)
        return {}
    return {record.key: record for record in records}


def mark_filed(company: Any, key: str, note: str = "") -> dict[str, Any]:
    """标记已申报（幂等：重复标记只更新 filed_at/note）。"""
    company_id = int(getattr(company, "id"))
    with Session(engine) as session:
        record = session.exec(
            select(FilingRecord).where(
                FilingRecord.company_id == company_id, FilingRecord.key == key
            )
        ).first()
        if record is None:
            record = FilingRecord(
                company_id=company_id, key=key, filed_at=utcnow(), note=(note or "").strip()
            )
        else:
            record.filed_at = utcnow()
            if note:
                record.note = note.strip()
        session.add(record)
        session.commit()
        session.refresh(record)
        return {
            "key": record.key,
            "filed": True,
            "filed_at": record.filed_at.isoformat(),
            "note": record.note,
        }


def unmark_filed(company: Any, key: str) -> bool:
    """撤销已申报；未标记过返回 False。"""
    company_id = int(getattr(company, "id"))
    with Session(engine) as session:
        record = session.exec(
            select(FilingRecord).where(
                FilingRecord.company_id == company_id, FilingRecord.key == key
            )
        ).first()
        if record is None:
            return False
        session.delete(record)
        session.commit()
        return True


# ---------------------------------------------------------------------------
# 按月的申报事项（D10 日历）
# ---------------------------------------------------------------------------


def _month_bounds(year: int, month: int) -> tuple[DateOnly, DateOnly]:
    last_day = calendar.monthrange(year, month)[1]
    return DateOnly(year, month, 1), DateOnly(year, month, last_day)


def _quarter_bounds(year: int, quarter: int) -> tuple[DateOnly, DateOnly]:
    start_month = (quarter - 1) * 3 + 1
    end_month = start_month + 2
    last_day = calendar.monthrange(year, end_month)[1]
    return DateOnly(year, start_month, 1), DateOnly(year, end_month, last_day)


def _fmt_amount(value: Any) -> str:
    return f"{Decimal(str(value)):,.2f}"


def calendar_month_note(year: int) -> str | None:
    """该年申报截止日数据未覆盖时的提示（待公布 + 法定规则）。"""
    data = _load_deadline_data()
    if _deadlines_for_year(data, year):
        return None
    return unpublished_period_note(year)


def _vat_estimate_text(company: Any, start: DateOnly, end: DateOnly) -> str:
    """复用 health_check 的 VAT+附加口径（含「该月/该季度免征」文案）。"""
    from app.services import health_check  # 延迟导入避免循环依赖

    result = health_check.estimate_vat_for_range(company, start, end)
    return str(result.get("text") or "")


def _eit_prepay_estimate_text(company: Any, quarter_end: DateOnly) -> str:
    """企业所得税预缴：1/1 至季度末累计（含业务招待调增）。"""
    from app.services import health_check

    start = DateOnly(quarter_end.year, 1, 1)
    result = health_check.estimate_income_tax_for_range(company, start, quarter_end)
    return f"1–{quarter_end.month}月累计，估算 ¥{_fmt_amount(result['income_tax'])}"


def _key_due_month(key: str) -> tuple[int, int] | None:
    """根据 key 反推申报所属年月（用于校验 key 是否真实存在）。"""
    if ":" not in key:
        return None
    prefix, rest = key.split(":", 1)
    match = re.fullmatch(r"(\d{4})Q([1-4])", rest)
    if match and prefix in {"vat", "eit_prepay"}:
        year, quarter = int(match.group(1)), int(match.group(2))
        if quarter == 4:
            return year + 1, 1
        return year, _QUARTER_DUE_MONTH[quarter]
    match = re.fullmatch(r"(\d{4})-(\d{2})", rest)
    if match and prefix in {"vat", "iit_withhold"}:
        year, month = int(match.group(1)), int(match.group(2))
        if not 1 <= month <= 12:
            return None
        if month == 12:
            return year + 1, 1
        return year, month + 1
    match = re.fullmatch(r"(\d{4})", rest)
    if match and prefix in _ANNUAL_MONTH:
        return int(match.group(1)) + 1, _ANNUAL_MONTH[prefix]
    return None


def key_applies(company: Any, key: str, today: DateOnly | None = None) -> bool:
    """校验 key 是否属于该公司的申报事项（跨公司/非法 key -> False）。"""
    due = _key_due_month(key)
    if due is None:
        return False
    items = calendar_items(company, due[0], due[1], today=today)
    return any(item["key"] == key for item in items)


def calendar_items(
    company: Any, year: int, month: int, *, today: DateOnly | None = None
) -> list[dict[str, Any]]:
    """返回该月到期的全部申报事项（含估算、已申报状态、kind）。"""
    current = today or DateOnly.today()
    data = _load_deadline_data()
    due_date = _deadline_date(data, year, month)
    missing_note = "" if due_date is not None else unpublished_period_note(year)
    policy_id = policy_id_for(year)
    entity_type = getattr(company, "entity_type", "company") or "company"
    vat_period = _filing_vat_period(company)
    filed = _filed_map(int(getattr(company, "id", 0) or 0))
    created_date = company_created_date(company)
    items: list[dict[str, Any]] = []

    def add(
        key: str,
        tax_name: str,
        period_label: str,
        kind: str,
        estimate: str | None = None,
        note: str = "",
        due: DateOnly | None = None,
    ) -> None:
        record = filed.get(key)
        # 年度项用法定固定日期（5/31、3/31），其余用 JSON 截止日；覆盖年份未知时两者都可为 None
        effective_due = due if due is not None else due_date
        # recorded：该申报期是否发生在本应用入驻之后（前端灰色「未在本应用记录」）。
        # 已申报项恒为 True；截止日未知时按可记录处理（True），不误标灰。
        if record is not None:
            recorded = True
        elif effective_due is not None:
            recorded = effective_due >= created_date
        else:
            recorded = True
        items.append(
            {
                "key": key,
                "tax_name": tax_name,
                "period_label": period_label,
                "due_date": effective_due,
                "days_left": (effective_due - current).days if effective_due else None,
                "kind": kind,
                "policy_id": policy_id,
                "estimate": estimate,
                "filed": record is not None,
                "filed_at": record.filed_at.isoformat() if record is not None else None,
                "recorded": recorded,
                "note": note or missing_note,
            }
        )

    # 季度申报：小规模 VAT、企业所得税预缴（仅公司）
    if month in QUARTERLY_FILING_MONTHS:
        label_year = year - 1 if month == 1 else year
        quarter = _QUARTER_OF_MONTH[month]
        period_label = f"{label_year}年第{quarter}季度"
        quarter_start, quarter_end = _quarter_bounds(label_year, quarter)
        if vat_period == QUARTERLY:
            add(
                f"vat:{label_year}Q{quarter}",
                "增值税及附加税费",
                period_label,
                QUARTERLY,
                estimate=_vat_estimate_text(company, quarter_start, quarter_end),
            )
        if entity_type == "company":
            add(
                f"eit_prepay:{label_year}Q{quarter}",
                "企业所得税预缴",
                period_label,
                QUARTERLY,
                estimate=_eit_prepay_estimate_text(company, quarter_end),
            )

    # 增值税按月申报：一般纳税人，以及选择按月申报的小规模纳税人
    if vat_period == MONTHLY:
        period_year, period_month = (year - 1, 12) if month == 1 else (year, month - 1)
        m_start, m_end = _month_bounds(period_year, period_month)
        add(
            f"vat:{period_year}-{period_month:02d}",
            "增值税及附加税费",
            f"{period_year}年{period_month}月",
            MONTHLY,
            estimate=_vat_estimate_text(company, m_start, m_end),
        )

    # 工资薪金个税代扣：每月申报上月
    period_year, period_month = (year - 1, 12) if month == 1 else (year, month - 1)
    add(
        f"iit_withhold:{period_year}-{period_month:02d}",
        "工资薪金个税代扣",
        f"{period_year}年{period_month}月",
        MONTHLY,
        estimate="按实际工资申报",
    )

    # 年度汇算：公司企业所得税 5/31（次年）；个体户经营所得 3/31（次年）
    annual_prefix = None
    if month == 5 and entity_type == "company":
        annual_prefix = "eit_annual"
    elif month == 3 and entity_type == "individual_business":
        annual_prefix = "iit_annual"
    if annual_prefix is not None:
        tax_year = year - 1
        add(
            f"{annual_prefix}:{tax_year}",
            _ANNUAL_TAX_NAME[annual_prefix],
            f"{tax_year}年度",
            ANNUAL,
            note="如遇节假日以税务机关公告为准",
            due=DateOnly(year, month, 31),
        )

    items.sort(
        key=lambda item: (
            item["due_date"] is None,
            item["due_date"] or DateOnly.max,
            item["tax_name"],
        )
    )
    return items


# ---------------------------------------------------------------------------
# 近期申报（首页提醒 / 体检 check 1）
# ---------------------------------------------------------------------------


def _deadline_key(
    tax_name: str, period: str, filing_year: int, filing_month: int
) -> str:
    if period == QUARTERLY:
        label_year = filing_year - 1 if filing_month == 1 else filing_year
        quarter = _QUARTER_OF_MONTH[filing_month]
        prefix = "eit_prepay" if "企业所得税" in tax_name else "vat"
        return f"{prefix}:{label_year}Q{quarter}"
    period_year, period_month = (
        (filing_year - 1, 12) if filing_month == 1 else (filing_year, filing_month - 1)
    )
    prefix = "iit_withhold" if ("个税" in tax_name or "工资" in tax_name) else "vat"
    return f"{prefix}:{period_year}-{period_month:02d}"


def _next_filing_period(
    period: str, filing_year: int, filing_month: int
) -> tuple[int, int]:
    """当前申报期之后的下一个申报期（filing_year, filing_month）。"""
    if period == QUARTERLY:
        for month in QUARTERLY_FILING_MONTHS:
            if month > filing_month:
                return filing_year, month
        return filing_year + 1, 1
    if filing_month == 12:
        return filing_year + 1, 1
    return filing_year, filing_month + 1


def _uncovered_item(
    tax_name: str,
    period: str,
    today: DateOnly,
    last: tuple[DateOnly, int, int] | None,
    data: dict[str, Any],
) -> dict[str, Any]:
    """JSON 未覆盖年份的申报项：due_date/days_left=None + 中文 note。"""
    if last is not None:
        filing_year, filing_month = _next_filing_period(period, last[1], last[2])
    else:
        filing_year, filing_month = today.year, today.month
        for _ in range(13):
            filing_year, filing_month = _next_filing_period(
                period, filing_year, filing_month
            )
            if period != QUARTERLY or filing_month in QUARTERLY_FILING_MONTHS:
                break
    note = (
        _missing_note(today, data)
        if not data
        else unpublished_period_note(filing_year)
    )
    return {
        "key": _deadline_key(tax_name, period, filing_year, filing_month),
        "tax_name": tax_name,
        "period_label": _period_label(period, filing_year, filing_month),
        "due_date": None,
        "days_left": None,
        "kind": period,
        "policy_id": policy_id_for(filing_year),
        "note": note,
    }


def _forward_deadline_item(
    tax_name: str,
    period: str,
    data: dict[str, Any],
    today: DateOnly,
    filed: dict[str, FilingRecord],
) -> tuple[dict[str, Any] | None, tuple[DateOnly, int, int] | None]:
    """从 today 起向后走，返回第一个未申报的申报项；已申报则看下一期。

    返回 (item | None, last_examined)。None 表示后续年份数据未覆盖，由调用方补 note 项。
    """
    instance = _next_filing_deadline(today, period, data)
    last: tuple[DateOnly, int, int] | None = None
    for _ in range(12):
        if instance is None:
            break
        due_date, filing_year, filing_month = instance
        last = instance
        key = _deadline_key(tax_name, period, filing_year, filing_month)
        if key not in filed:
            return (
                {
                    "key": key,
                    "tax_name": tax_name,
                    "period_label": _period_label(
                        period, filing_year, filing_month
                    ),
                    "due_date": due_date,
                    "days_left": (due_date - today).days,
                    "kind": period,
                    "policy_id": policy_id_for(due_date.year),
                    "note": "",
                },
                last,
            )
        instance = _next_filing_deadline(
            due_date + timedelta(days=1), period, data
        )
    return None, last


def _next_annual_item(
    company: Any, today: DateOnly, filed: dict[str, FilingRecord]
) -> dict[str, Any] | None:
    entity_type = getattr(company, "entity_type", "company") or "company"
    if entity_type == "company":
        prefix, tax_name, month = "eit_annual", "企业所得税汇算清缴", 5
    elif entity_type == "individual_business":
        prefix, tax_name, month = "iit_annual", "经营所得个人所得税汇算清缴", 3
    else:
        return None
    for year in (today.year - 1, today.year, today.year + 1, today.year + 2):
        due = DateOnly(year, month, 31)
        tax_year = year - 1
        key = f"{prefix}:{tax_year}"
        if key in filed:
            continue
        if due < today - timedelta(days=OVERDUE_DAYS):
            continue
        return {
            "key": key,
            "tax_name": tax_name,
            "period_label": f"{tax_year}年度",
            "due_date": due,
            "days_left": (due - today).days,
            "kind": ANNUAL,
            "policy_id": policy_id_for(due.year),
            "note": "如遇节假日以税务机关公告为准",
        }
    return None


def _next_deadline_items(company: Any, today: DateOnly) -> list[dict[str, Any]]:
    """内部实现：带 key/kind 的近期申报项（walk-forward，已申报跳到下一期；含年度项）。"""
    data = _load_deadline_data()
    taxpayer_type = getattr(company, "taxpayer_type", "small")
    filed = _filed_map(int(getattr(company, "id", 0) or 0))
    results: list[dict[str, Any]] = []
    for item in filing_periods(taxpayer_type, _filing_vat_period(company)):
        found, last = _forward_deadline_item(
            item["tax_name"], item["period"], data, today, filed
        )
        if found is not None:
            results.append(found)
        else:
            results.append(
                _uncovered_item(item["tax_name"], item["period"], today, last, data)
            )
    annual = _next_annual_item(company, today, filed)
    if annual is not None:
        results.append(annual)
    results.sort(
        key=lambda item: (
            item["due_date"] is None,
            item["due_date"] or DateOnly.max,
        )
    )
    return results


# 首页/体检沿用的原字段契约（保持向后兼容，不新增字段）
_DEADLINE_PUBLIC_KEYS = ("tax_name", "period_label", "due_date", "days_left", "note")


def next_deadlines(company: Any, today: DateOnly) -> list[dict[str, Any]]:
    """计算公司各税种最近一期申报截止日（已申报跳过），按截止日升序。

    返回项保持既有契约：{tax_name, period_label, due_date, days_left, note}。
    - 年度项仅在 ≤7 天（含逾期）时进入这里，避免首页长期显示年末才到期的提醒；
    - 未覆盖年份 due_date=None、period_label=None、note 说明待公布。
    """
    items: list[dict[str, Any]] = []
    for item in _next_deadline_items(company, today):
        if item["kind"] == ANNUAL:
            days_left = item["days_left"]
            if days_left is None or days_left > 7:
                continue
        base = {key: item[key] for key in _DEADLINE_PUBLIC_KEYS}
        if item["due_date"] is None:
            base["period_label"] = None
        items.append(base)
    return items


def overdue_items(company: Any, today: DateOnly) -> list[dict[str, Any]]:
    """过去 60 天内到期且未申报的事项（已逾期；按逾期天数从多到少）。

    D10-fix2 FIX-2：只有截止日在公司入驻日（含）之后的未申报项才算逾期；
    入驻前的历史申报视为「未在本应用记录」，不告警。
    """
    data = _load_deadline_data()
    taxpayer_type = getattr(company, "taxpayer_type", "small")
    entity_type = getattr(company, "entity_type", "company") or "company"
    filed = _filed_map(int(getattr(company, "id", 0) or 0))
    created_date = company_created_date(company)
    results: list[dict[str, Any]] = []

    def _append_overdue(
        key: str, tax_name: str, kind: str, due: DateOnly, filing_year: int, filing_month: int
    ) -> None:
        days_overdue = (today - due).days
        if due < created_date:
            return  # 入驻前的申报期：不算逾期
        if not 0 < days_overdue <= OVERDUE_DAYS or key in filed:
            return
        if kind == ANNUAL:
            period_label = f"{filing_year - 1}年度"
        else:
            period_label = _period_label(kind, filing_year, filing_month)
        results.append(
            {
                "key": key,
                "tax_name": tax_name,
                "period_label": period_label,
                "due_date": due,
                "days_left": -days_overdue,
                "kind": kind,
                "policy_id": policy_id_for(filing_year),
                "note": "",
                "overdue": True,
                "overdue_days": days_overdue,
            }
        )

    for item in filing_periods(taxpayer_type, _filing_vat_period(company)):
        previous = _previous_filing_deadline(today, item["period"], data)
        if previous is None:
            continue
        due, filing_year, filing_month = previous
        days_overdue = (today - due).days
        if not 0 < days_overdue <= OVERDUE_DAYS:
            continue
        key = _deadline_key(
            item["tax_name"], item["period"], filing_year, filing_month
        )
        upcoming = _next_filing_deadline(today, item["period"], data)
        # 若下一期截止更近，说明正在进入新周期，不再重复提醒上一期
        if upcoming is not None and days_overdue >= (upcoming[0] - today).days:
            continue
        _append_overdue(key, item["tax_name"], item["period"], due, filing_year, filing_month)

    if entity_type == "company":
        prefix, tax_name, month = "eit_annual", "企业所得税汇算清缴", 5
    elif entity_type == "individual_business":
        prefix, tax_name, month = "iit_annual", "经营所得个人所得税汇算清缴", 3
    else:
        prefix = tax_name = ""
        month = 0
    if prefix:
        for year in (today.year, today.year - 1):
            due = DateOnly(year, month, 31)
            if due < today:
                _append_overdue(
                    f"{prefix}:{year - 1}", tax_name, ANNUAL, due, year, month
                )
                break
    results.sort(key=lambda item: (item["due_date"], item["tax_name"]))
    return results


def _next_unfiled_future_items(
    company: Any, today: DateOnly
) -> list[dict[str, Any]]:
    """未来申报项（walk-forward，含年度项与未覆盖年份 note 项）。"""
    return _next_deadline_items(company, today)


def upcoming_items(
    company: Any, today: DateOnly, days: int = 30
) -> list[dict[str, Any]]:
    """首页提醒：逾期（60 天内）在前，其次未来 N 天内到期，最后数据未覆盖的 note 项。"""
    overdue = overdue_items(company, today)
    overdue_prefixes = {item["key"].split(":", 1)[0] for item in overdue}
    created_date = company_created_date(company)
    future: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    for item in _next_unfiled_future_items(company, today):
        prefix = str(item.get("key") or "").split(":", 1)[0]
        if prefix in overdue_prefixes:
            continue
        if item["due_date"] is None:
            notes.append({**item, "overdue": False})
            continue
        if item["due_date"] < created_date:
            continue  # 入驻前的申报期不进入提醒（防御性过滤）
        days_left = item["days_left"]
        if isinstance(days_left, int) and 0 <= days_left <= days:
            future.append({**item, "overdue": False})
    future.sort(key=lambda item: item["due_date"])
    return [{**item, "overdue": True} for item in overdue] + future + notes


# ---------------------------------------------------------------------------
# .ics 导出
# ---------------------------------------------------------------------------


def escape_ics_text(text: str) -> str:
    """RFC5545 文本转义：反斜杠、分号、逗号、换行。"""
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def fold_ics_line(line: str, limit: int = 75) -> str:
    """RFC5545 §3.1：每行 ≤ limit octets，续行以单个空格开头，不切断 UTF-8 字符。"""
    text = line or ""
    if len(text.encode("utf-8")) <= limit:
        return text
    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0
    for char in text:
        char_bytes = len(char.encode("utf-8"))
        prefix_bytes = 1 if chunks else 0  # 续行前缀空格也计入 75 octets
        if current_bytes + char_bytes > limit - prefix_bytes:
            chunks.append("".join(current))
            current = [char]
            current_bytes = char_bytes
        else:
            current.append(char)
            current_bytes += char_bytes
    if current:
        chunks.append("".join(current))
    return "\r\n ".join(chunks)


def _month_iter(year: int, month: int, count: int) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    for _ in range(count):
        months.append((year, month))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return months


def build_ics(
    company: Any, today: DateOnly | None = None, months: int = 3
) -> str:
    """未申报、未来 N 个月到期的申报事项 → iCalendar 文本（全天事件 + 提前 3 天提醒）。"""
    current = today or DateOnly.today()
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for year, month in _month_iter(current.year, current.month, max(int(months), 1)):
        for item in calendar_items(company, year, month, today=current):
            if item["filed"] or item["due_date"] is None or item["key"] in seen:
                continue
            seen.add(item["key"])
            events.append(item)
    events.sort(key=lambda item: (item["due_date"], item["tax_name"]))
    now_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Xiaoqiyoushu//Filing Calendar//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    for item in events:
        due = item["due_date"]
        summary = f"{item['tax_name']}（{item['period_label']}）"
        description_parts = [f"申报期间：{item['period_label']}"]
        if item.get("estimate"):
            description_parts.append(f"估算：{item['estimate']}")
        description_parts.append("如遇节假日以税务机关公告为准")
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{item['key']}@xiaoqiyoushu",
                f"DTSTAMP:{now_utc}",
                f"DTSTART;VALUE=DATE:{due.strftime('%Y%m%d')}",
                f"DTEND;VALUE=DATE:{(due + timedelta(days=1)).strftime('%Y%m%d')}",
                f"SUMMARY:{escape_ics_text(summary)}",
                f"DESCRIPTION:{escape_ics_text('；'.join(description_parts))}",
                "BEGIN:VALARM",
                "TRIGGER:-P3D",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{escape_ics_text('申报截止提醒：' + summary)}",
                "END:VALARM",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    # RFC5545 折行（续行以单个空格开头；不切断 UTF-8 多字节字符）
    folded = [fold_ics_line(line) for line in lines]
    return "\r\n".join(folded) + "\r\n"
