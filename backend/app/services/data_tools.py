"""只读台账查询工具（D40-2），供财税问答的函数调用使用。

设计原则：
- ``company_id`` 只能由服务端注入，模型参数里没有该字段；所有查询都强制
  ``LedgerEntry.company_id == company_id``，企业之间互相隔离；
- 只读：不新增、不修改、不删除任何记录；
- 查询条件、日期范围、参数类型全部在服务端校验，非法参数抛
  :class:`DataToolError`，message 为可直接展示给模型的中文提示；
- 返回给模型的字段经过白名单裁剪，绝不包含税号、发票号、附件 id、备注、
  报销人、二维码字段等隐私信息；
- 金额统一按 Decimal 四舍五入到 2 位小数、税率保留 4 位小数后再转 float。
"""

from __future__ import annotations

import copy
import math
import re
from datetime import date as DateOnly
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from app.models import Company, LedgerEntry
from app.services import filing, health_check

__all__ = [
    "DATA_TOOLS",
    "DATA_TOOL_NAMES",
    "DataToolError",
    "build_data_tools",
    "execute_data_tool",
]

_MONEY = Decimal("0.01")
_RATE = Decimal("0.0001")
_MAX_RANGE_DAYS = 366
_SUMMARY_GROUP_LIMIT = 10
_DEADLINE_LIMIT = 10
_EMPTY_COUNTERPARTY_KEY = "（未填写）"
_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
_TAX_PERIODS = (
    "this_month",
    "last_month",
    "this_quarter",
    "last_quarter",
    "this_year",
)
_ESTIMATE_NOTE = "以上均为根据已录入台账的估算，实际应纳税额以申报结果为准。"


class DataToolError(Exception):
    """数据查询工具错误（未知工具名 / 参数非法 / 日期非法），message 为中文提示。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# OpenAI tools schema（与 tax_calc.TAX_CALC_TOOLS 同形状）
# 只用 strict 模式支持的子集：type / enum / minimum / maximum / required /
# additionalProperties；不使用 minLength / maxLength / minItems / maxItems。
# ---------------------------------------------------------------------------

DATA_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "query_ledger",
            "description": (
                "查询本企业已录入的台账明细（收入/支出），返回命中条数、金额合计和最新若干条记录。"
                "只读；只能查本企业数据。日期不填时默认本季度。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start": {
                        "type": "string",
                        "description": "开始日期，格式 YYYY-MM-DD；不填时默认本季度第一天。start 和 end 必须同时提供或同时省略。",
                    },
                    "end": {
                        "type": "string",
                        "description": "结束日期，格式 YYYY-MM-DD；不填时默认本季度最后一天。start 和 end 必须同时提供或同时省略。",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["income", "expense"],
                        "description": "收支方向：income=收入，expense=支出；不填则两者都查。",
                    },
                    "category": {
                        "type": "string",
                        "description": "分类名称，包含匹配，例如「招待」可匹配「业务招待费」；不填则不按分类筛选。",
                    },
                    "counterparty": {
                        "type": "string",
                        "description": "对方单位名称，不区分大小写的包含匹配；不填则不按对方筛选。",
                    },
                    "min_total": {
                        "type": "number",
                        "description": "价税合计下限（含），按台账的 total 字段比较。",
                    },
                    "max_total": {
                        "type": "number",
                        "description": "价税合计上限（含），按台账的 total 字段比较。",
                    },
                    "needs_review": {
                        "type": "boolean",
                        "description": "是否只看待核对（true）或已核对（false）的账目；不填则不筛选。",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "description": "返回明细条数上限，默认 10，最多 20；超出范围按 1-20 处理。",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ledger_summary",
            "description": (
                "按分类、对方单位或月份汇总本企业台账，返回命中总条数、价税合计和分组统计。"
                "只读；只能查本企业数据。日期不填时默认本季度。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start": {
                        "type": "string",
                        "description": "开始日期，格式 YYYY-MM-DD；不填时默认本季度第一天。start 和 end 必须同时提供或同时省略。",
                    },
                    "end": {
                        "type": "string",
                        "description": "结束日期，格式 YYYY-MM-DD；不填时默认本季度最后一天。start 和 end 必须同时提供或同时省略。",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["income", "expense"],
                        "description": "统计方向：income=收入，expense=支出（必填）。",
                    },
                    "group_by": {
                        "type": "string",
                        "enum": ["category", "counterparty", "month"],
                        "description": "分组维度：category=分类，counterparty=对方单位，month=月份（必填）。",
                    },
                },
                "required": ["direction", "group_by"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "estimate_tax",
            "description": (
                "按申报期间估算本企业的增值税及附加、企业所得税（或经营所得个人所得税）。"
                "数据取自已录入台账，结果为估算值，不能替代正式申报；只读，只能查本企业数据。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "period": {
                        "type": "string",
                        "enum": list(_TAX_PERIODS),
                        "description": (
                            "估算期间：this_month=本月，last_month=上月，this_quarter=本季度，"
                            "last_quarter=上季度，this_year=本年至今（必填）。"
                            "企业所得税按 1 月 1 日起的累计口径估算。"
                        ),
                    },
                },
                "required": ["period"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "filing_status",
            "description": (
                "查询本企业近期申报截止日、已逾期申报事项和未来 30 天内到期的申报事项。"
                "只读；只能查本企业数据。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

DATA_TOOL_NAMES: tuple[str, ...] = tuple(
    tool["function"]["name"] for tool in DATA_TOOLS
)
_TOOL_PARAMETERS: dict[str, dict[str, Any]] = {
    tool["function"]["name"]: tool["function"]["parameters"] for tool in DATA_TOOLS
}

# D40-4.1：工具 schema 里最多提示 30 个已用分类；零结果 hint 里最多列 15 个
_TOOL_CATEGORY_LIMIT = 30
_HINT_CATEGORY_LIMIT = 15


def _used_categories(
    session: Session,
    company_id: int,
    *,
    start: DateOnly | None = None,
    end: DateOnly | None = None,
    direction: str | None = None,
    limit: int,
) -> list[str]:
    """本企业台账已用分类：非空、去重，按使用次数降序，最多 limit 个。

    传入 start/end/direction 时只看该期间/方向（D40-4.1 的零结果提示）。
    """
    conditions: list[Any] = [LedgerEntry.company_id == company_id]
    if start is not None:
        conditions.append(LedgerEntry.date >= start)
    if end is not None:
        conditions.append(LedgerEntry.date <= end)
    if direction is not None:
        conditions.append(LedgerEntry.direction == direction)

    usage = func.count(LedgerEntry.id)
    rows = session.execute(
        select(LedgerEntry.category, usage)
        .where(*conditions)
        .group_by(LedgerEntry.category)
        .order_by(usage.desc(), LedgerEntry.category.asc())
    ).all()

    categories: list[str] = []
    for raw_category, _count in rows:
        category = str(raw_category or "").strip()
        if not category or category in categories:
            continue
        categories.append(category)
        if len(categories) >= limit:
            break
    return categories


def build_data_tools(session: Session, company_id: int) -> list[dict[str, Any]]:
    """返回 DATA_TOOLS 的深拷贝，并在 query_ledger.category 描述后追加本企业已用分类。

    模块级 ``DATA_TOOLS`` 永远不会被修改；企业没有台账记录时不追加任何内容。
    """
    tools = copy.deepcopy(DATA_TOOLS)
    categories = _used_categories(
        session, company_id, limit=_TOOL_CATEGORY_LIMIT
    )
    if not categories:
        return tools

    for tool in tools:
        function = tool.get("function", {})
        if function.get("name") != "query_ledger":
            continue
        properties = function.get("parameters", {}).get("properties", {})
        category_schema = properties.get("category")
        if isinstance(category_schema, dict):
            category_schema["description"] = (
                f"{category_schema.get('description', '')}"
                f"本企业台账已用分类：{'、'.join(categories)}。"
            )
    return tools


# ---------------------------------------------------------------------------
# 参数校验小工具
# ---------------------------------------------------------------------------


def _dec(value: Any) -> Decimal:
    """把数据库取出的金额/税率安全地转成 Decimal（None/非法值按 0 处理）。"""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _rounded(value: Any, places: Decimal) -> Decimal:
    return _dec(value).quantize(places, rounding=ROUND_HALF_UP)


def _money(value: Any) -> float:
    return float(_rounded(value, _MONEY))


def _rate(value: Any) -> float:
    return float(_rounded(value, _RATE))


def _iso_date(value: Any) -> str:
    """台账日期转 YYYY-MM-DD 字符串（兼容 date / datetime / 字符串）。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, DateOnly):
        return value.isoformat()
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else text


def _month_key(value: Any) -> str:
    return _iso_date(value)[:7]


def _optional_string(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise DataToolError(f"参数 {key} 必须是字符串")
    # 模型常把「不筛选」写成空字符串：按未提供处理
    return value.strip() or None


def _optional_direction(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if value not in ("income", "expense"):
        raise DataToolError(f"参数 {key} 只能是 income（收入）或 expense（支出）")
    return value


def _required_enum(
    arguments: dict[str, Any], key: str, allowed: tuple[str, ...]
) -> str:
    if key not in arguments or arguments[key] is None:
        raise DataToolError(f"缺少必填参数：{key}")
    value = arguments[key]
    if not isinstance(value, str) or value not in allowed:
        raise DataToolError(f"参数 {key} 只能是：{' / '.join(allowed)}")
    return value


def _optional_number(arguments: dict[str, Any], key: str) -> Decimal | None:
    value = arguments.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise DataToolError(f"参数 {key} 必须是数字")
    if isinstance(value, float) and not math.isfinite(value):
        raise DataToolError(f"参数 {key} 必须是有限数字")
    numeric = _dec(value)
    if not numeric.is_finite():
        raise DataToolError(f"参数 {key} 必须是有限数字")
    return numeric


def _optional_bool(arguments: dict[str, Any], key: str) -> bool | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise DataToolError(f"参数 {key} 必须是布尔值 true/false")
    return value


def _limit(arguments: dict[str, Any]) -> int:
    value = arguments.get("limit")
    if value is None:
        return 10
    if isinstance(value, bool) or not isinstance(value, int):
        # 模型偶尔会把整数写成 5.0：整数值的浮点数可接受，其余按类型错误处理
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise DataToolError("参数 limit 必须是整数")
    return max(1, min(20, int(value)))


def _parse_date(value: Any, key: str) -> DateOnly:
    if not isinstance(value, str) or not _DATE_PATTERN.fullmatch(value):
        raise DataToolError(f"参数 {key} 必须是 YYYY-MM-DD 格式的日期")
    try:
        return DateOnly.fromisoformat(value)
    except ValueError as exc:
        raise DataToolError(f"参数 {key} 不是有效日期") from exc


def _resolve_period(
    arguments: dict[str, Any], today: DateOnly
) -> tuple[DateOnly, DateOnly]:
    """解析查询期间；start/end 都省略时默认 today 所在自然季度。"""
    has_start = "start" in arguments and arguments["start"] is not None
    has_end = "end" in arguments and arguments["end"] is not None
    if not has_start and not has_end:
        start, end = health_check.quarter_bounds(today)
    elif has_start != has_end:
        raise DataToolError("start 和 end 必须同时提供（或同时省略，默认本季度）")
    else:
        start = _parse_date(arguments["start"], "start")
        end = _parse_date(arguments["end"], "end")

    if start > end:
        raise DataToolError("start 不能晚于 end")
    if (end - start).days + 1 > _MAX_RANGE_DAYS:
        raise DataToolError("查询日期范围不能超过 366 天")
    return start, end


# ---------------------------------------------------------------------------
# 公共查询条件 / 返回结构
# ---------------------------------------------------------------------------


def _conditions(
    company_id: int,
    start: DateOnly,
    end: DateOnly,
    *,
    direction: str | None = None,
    category: str | None = None,
    counterparty: str | None = None,
    min_total: Decimal | None = None,
    max_total: Decimal | None = None,
    needs_review: bool | None = None,
) -> list[Any]:
    """构造查询条件；company_id 永远由服务端注入并强制过滤。"""
    conditions: list[Any] = [
        LedgerEntry.company_id == company_id,
        LedgerEntry.date >= start,
        LedgerEntry.date <= end,
    ]
    if direction is not None:
        conditions.append(LedgerEntry.direction == direction)
    if category:
        conditions.append(
            func.lower(LedgerEntry.category).contains(
                category.lower(), autoescape=True
            )
        )
    if counterparty:
        conditions.append(
            func.lower(LedgerEntry.counterparty_name).contains(
                counterparty.lower(), autoescape=True
            )
        )
    if min_total is not None:
        conditions.append(LedgerEntry.total >= min_total)
    if max_total is not None:
        conditions.append(LedgerEntry.total <= max_total)
    if needs_review is not None:
        conditions.append(LedgerEntry.needs_review == needs_review)
    return conditions


def _entry_item(entry: LedgerEntry) -> dict[str, Any]:
    """把台账行裁剪成可安全返回给模型的字段白名单。"""
    return {
        "ref": f"L{entry.id}",
        "date": _iso_date(entry.date),
        "direction": entry.direction,
        "counterparty": entry.counterparty_name or "",
        "summary": (entry.item_summary or "")[:40],
        "category": entry.category or "",
        "amount": _money(entry.amount),
        "tax_rate": _rate(entry.tax_rate),
        "tax_amount": _money(entry.tax_amount),
        "total": _money(entry.total),
        "has_invoice": bool((entry.invoice_number or "").strip()),
        "has_attachment": bool((entry.file_id or "").strip()),
        "needs_review": bool(entry.needs_review),
        "ai_pending": (entry.ai_status or "") in ("pending", "running"),
    }


def _period_dict(start: DateOnly, end: DateOnly) -> dict[str, str]:
    return {"start": start.isoformat(), "end": end.isoformat()}


# ---------------------------------------------------------------------------
# 工具 1：query_ledger
# ---------------------------------------------------------------------------


def _applied_filters(
    *,
    category: str | None,
    counterparty: str | None,
    min_total: Decimal | None,
    max_total: Decimal | None,
    needs_review: bool | None,
) -> dict[str, Any]:
    """零结果时回显「模型实际传了的筛选条件」（不含默认期间与分页）。"""
    filters: dict[str, Any] = {}
    if category is not None:
        filters["category"] = category
    if counterparty is not None:
        filters["counterparty"] = counterparty
    if min_total is not None:
        filters["min_total"] = _money(min_total)
    if max_total is not None:
        filters["max_total"] = _money(max_total)
    if needs_review is not None:
        filters["needs_review"] = needs_review
    return filters


def _zero_result_hint(
    session: Session,
    company_id: int,
    *,
    start: DateOnly,
    end: DateOnly,
    direction: str | None,
) -> str:
    """带条件的查询命中 0 条时提示已有分类（只看同期间 + 同方向，忽略其他筛选）。"""
    categories = _used_categories(
        session,
        company_id,
        start=start,
        end=end,
        direction=direction,
        limit=_HINT_CATEGORY_LIMIT,
    )
    if categories:
        category_text = f"本期间台账已有分类：{'、'.join(categories)}"
        separator = "；"
    else:
        category_text = "本期间没有任何台账记录。"
        separator = ""
    return (
        f"按以上条件未查到记录。{category_text}{separator}"
        "可放宽或去掉 category / counterparty 条件后重新查询。"
        "请勿据此断言金额为 0。"
    )


def _query_ledger(
    arguments: dict[str, Any], *, session: Session, company_id: int, today: DateOnly
) -> dict[str, Any]:
    start, end = _resolve_period(arguments, today)
    direction = _optional_direction(arguments, "direction")
    category = _optional_string(arguments, "category")
    counterparty = _optional_string(arguments, "counterparty")
    min_total = _optional_number(arguments, "min_total")
    max_total = _optional_number(arguments, "max_total")
    needs_review = _optional_bool(arguments, "needs_review")
    limit = _limit(arguments)

    conditions = _conditions(
        company_id,
        start,
        end,
        direction=direction,
        category=category,
        counterparty=counterparty,
        min_total=min_total,
        max_total=max_total,
        needs_review=needs_review,
    )

    total_count = int(
        session.execute(
            select(func.count()).select_from(LedgerEntry).where(*conditions)
        ).scalar_one()
        or 0
    )
    sums = session.execute(
        select(
            func.coalesce(func.sum(LedgerEntry.amount), 0),
            func.coalesce(func.sum(LedgerEntry.tax_amount), 0),
            func.coalesce(func.sum(LedgerEntry.total), 0),
        ).where(*conditions)
    ).one()
    sum_amount, sum_tax_amount, sum_total = (_dec(value) for value in sums)

    entries = session.exec(
        select(LedgerEntry)
        .where(*conditions)
        .order_by(LedgerEntry.date.desc(), LedgerEntry.id.desc())
        .limit(limit)
    ).all()

    result: dict[str, Any] = {
        "period": _period_dict(start, end),
        "total_count": total_count,
        "sum_amount": _money(sum_amount),
        "sum_tax_amount": _money(sum_tax_amount),
        "sum_total": _money(sum_total),
        "truncated": total_count > len(entries),
        "items": [_entry_item(entry) for entry in entries],
    }
    if total_count == 0:
        filters = _applied_filters(
            category=category,
            counterparty=counterparty,
            min_total=min_total,
            max_total=max_total,
            needs_review=needs_review,
        )
        if filters:
            # D40-4.1：模型带条件却查不到时，回显条件并提示可放宽，避免直接答 0 元
            result["filters"] = filters
            result["hint"] = _zero_result_hint(
                session,
                company_id,
                start=start,
                end=end,
                direction=direction,
            )
    return result


# ---------------------------------------------------------------------------
# 工具 2：ledger_summary
# ---------------------------------------------------------------------------


def _summary_key(entry: LedgerEntry, group_by: str) -> str:
    if group_by == "month":
        return _month_key(entry.date)
    if group_by == "counterparty":
        return (entry.counterparty_name or "").strip() or _EMPTY_COUNTERPARTY_KEY
    return entry.category or ""


def _ledger_summary(
    arguments: dict[str, Any], *, session: Session, company_id: int, today: DateOnly
) -> dict[str, Any]:
    start, end = _resolve_period(arguments, today)
    direction = _required_enum(arguments, "direction", ("income", "expense"))
    group_by = _required_enum(
        arguments, "group_by", ("category", "counterparty", "month")
    )

    entries = session.exec(
        select(LedgerEntry).where(
            *_conditions(company_id, start, end, direction=direction)
        )
    ).all()

    buckets: dict[str, dict[str, Any]] = {}
    total_sum = Decimal("0")
    for entry in entries:
        key = _summary_key(entry, group_by)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "key": key,
                "count": 0,
                "sum_amount": Decimal("0"),
                "sum_total": Decimal("0"),
            }
            buckets[key] = bucket
        bucket["count"] += 1
        bucket["sum_amount"] += _dec(entry.amount)
        bucket["sum_total"] += _dec(entry.total)
        total_sum += _dec(entry.total)

    if group_by == "month":
        ordered = [buckets[key] for key in sorted(buckets)]
    else:
        ordered = sorted(
            buckets.values(), key=lambda item: (-item["sum_total"], item["key"])
        )

    if len(ordered) > _SUMMARY_GROUP_LIMIT:
        rest = ordered[_SUMMARY_GROUP_LIMIT:]
        merged = {
            "key": "其他",
            "count": sum(item["count"] for item in rest),
            "sum_amount": sum((item["sum_amount"] for item in rest), Decimal("0")),
            "sum_total": sum((item["sum_total"] for item in rest), Decimal("0")),
        }
        ordered = ordered[:_SUMMARY_GROUP_LIMIT] + [merged]

    return {
        "period": _period_dict(start, end),
        "direction": direction,
        "group_by": group_by,
        "total_count": len(entries),
        "sum_total": _money(total_sum),
        "groups": [
            {
                "key": item["key"],
                "count": int(item["count"]),
                "sum_amount": _money(item["sum_amount"]),
                "sum_total": _money(item["sum_total"]),
            }
            for item in ordered
        ],
    }


# ---------------------------------------------------------------------------
# 工具 3：estimate_tax
# ---------------------------------------------------------------------------


def _load_company(session: Session, company_id: int) -> Company:
    """按服务端注入的 company_id 载入企业；不存在时按空数据处理为错误。"""
    company = session.get(Company, company_id)
    if company is None:
        raise DataToolError("企业资料不存在")
    return company


def _tax_period_bounds(key: str, today: DateOnly) -> tuple[DateOnly, DateOnly]:
    """申报期间 key -> (start, end)；this_year 为年初至今。"""
    if key == "this_month":
        return health_check.month_bounds(today)
    if key == "last_month":
        first_of_this_month = DateOnly(today.year, today.month, 1)
        return health_check.month_bounds(first_of_this_month - timedelta(days=1))
    if key == "this_quarter":
        return health_check.quarter_bounds(today)
    if key == "last_quarter":
        return health_check.previous_quarter_bounds(today)
    return health_check.ytd_bounds(today)


def _vat_payload(result: dict[str, Any]) -> dict[str, Any]:
    """增值税估算白名单：金额转 2 位小数 float，避免 Decimal 进入 JSON。"""
    payload: dict[str, Any] = {}
    for key in ("income_amount", "vat", "surcharges", "total"):
        if key in result:
            payload[key] = _money(result[key])
    if "exempt" in result:
        payload["exempt"] = bool(result["exempt"])
    if "text" in result:
        payload["text"] = str(result["text"])
    return payload


def _income_tax_payload(
    result: dict[str, Any], start: DateOnly, end: DateOnly
) -> dict[str, Any]:
    """所得税估算白名单；只取 health_check 实际返回的字段，缺省不臆造。"""
    payload: dict[str, Any] = {"range": _period_dict(start, end)}
    if "name" in result:
        payload["name"] = str(result["name"])
    for key in (
        "income_amount",
        "expense_amount",
        "profit",
        "adjustment",
        "taxable_income",
    ):
        if key in result:
            payload[key] = _money(result[key])
    if "income_tax_rate" in result:
        payload["income_tax_rate"] = _rate(result["income_tax_rate"])
    if "income_tax" in result:
        payload["income_tax"] = _money(result["income_tax"])
    for key in ("note", "text"):
        if key in result:
            payload[key] = str(result[key])
    return payload


def _policy_ids(*values: Any) -> list[str]:
    """合并政策 id：跳过空值并去重，保留首次出现的顺序。"""
    merged: list[str] = []
    for value in values:
        if not isinstance(value, (list, tuple)):
            continue
        for item in value:
            policy_id = str(item or "").strip()
            if policy_id and policy_id not in merged:
                merged.append(policy_id)
    return merged


def _estimate_tax(
    arguments: dict[str, Any], *, session: Session, company_id: int, today: DateOnly
) -> dict[str, Any]:
    company = _load_company(session, company_id)
    key = _required_enum(arguments, "period", _TAX_PERIODS)
    start, end = _tax_period_bounds(key, today)
    entries = health_check.list_company_entries(session, int(company_id))

    vat_result = health_check.estimate_vat_for_range(
        company, start, end, entries=entries
    )
    income_start = DateOnly(end.year, 1, 1)
    income_result = health_check.estimate_income_tax_for_range(
        company, income_start, end, entries=entries
    )

    return {
        "period": {"key": key, **_period_dict(start, end)},
        "is_estimate": True,
        "vat": _vat_payload(vat_result),
        "income_tax": _income_tax_payload(income_result, income_start, end),
        "policy_ids": _policy_ids(
            vat_result.get("policy_ids"), income_result.get("policy_ids")
        ),
        "note": _ESTIMATE_NOTE,
    }


# ---------------------------------------------------------------------------
# 工具 4：filing_status
# ---------------------------------------------------------------------------


def _deadline_payload(
    item: dict[str, Any], *, include_overdue: bool
) -> dict[str, Any]:
    """申报事项白名单：不返回 key / kind / policy_id 等内部字段。"""
    due_date = item.get("due_date")
    payload: dict[str, Any] = {
        "tax_name": str(item.get("tax_name") or ""),
        "period_label": item.get("period_label"),
        "due_date": _iso_date(due_date) if due_date else None,
    }
    if "days_left" in item:
        payload["days_left"] = item["days_left"]
    if "overdue_days" in item:
        payload["overdue_days"] = item["overdue_days"]
    note = item.get("note")
    if isinstance(note, str) and note.strip():
        payload["note"] = note
    if include_overdue:
        payload["overdue"] = bool(item.get("overdue"))
    return payload


def _filing_status(
    arguments: dict[str, Any], *, session: Session, company_id: int, today: DateOnly
) -> dict[str, Any]:
    company = _load_company(session, company_id)
    return {
        "today": today.isoformat(),
        "next_deadlines": [
            _deadline_payload(item, include_overdue=False)
            for item in filing.next_deadlines(company, today)[:_DEADLINE_LIMIT]
        ],
        "overdue": [
            _deadline_payload(item, include_overdue=False)
            for item in filing.overdue_items(company, today)[:_DEADLINE_LIMIT]
        ],
        "upcoming_30_days": [
            _deadline_payload(item, include_overdue=True)
            for item in filing.upcoming_items(company, today, days=30)[
                :_DEADLINE_LIMIT
            ]
        ],
    }


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def execute_data_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    session: Session,
    company_id: int,
    today: DateOnly,
) -> dict[str, Any]:
    """校验参数并执行只读数据工具；未知工具名 / 参数非法时抛 DataToolError。

    company_id 由服务端注入，模型无法通过 arguments 指定（传入公司 id 等
    未知参数会被直接拒绝）。
    """
    if not isinstance(name, str) or name not in DATA_TOOL_NAMES:
        raise DataToolError(
            f"未知的数据查询工具：{name!r}，可用工具：{', '.join(DATA_TOOL_NAMES)}"
        )
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise DataToolError("工具参数必须是 JSON 对象（dict）")

    allowed = tuple(_TOOL_PARAMETERS[name].get("properties", {}))
    unknown = sorted(key for key in arguments if key not in allowed)
    if unknown:
        raise DataToolError(
            f"工具 {name} 不支持参数：{', '.join(unknown)}；可用参数：{', '.join(allowed)}"
        )

    if name == "query_ledger":
        return _query_ledger(
            arguments, session=session, company_id=company_id, today=today
        )
    if name == "ledger_summary":
        return _ledger_summary(
            arguments, session=session, company_id=company_id, today=today
        )
    if name == "estimate_tax":
        return _estimate_tax(
            arguments, session=session, company_id=company_id, today=today
        )
    return _filing_status(
        arguments, session=session, company_id=company_id, today=today
    )