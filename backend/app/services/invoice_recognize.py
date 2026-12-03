"""发票识别：视觉/结构化识别 → Python 归一化 → 确定性校验 → 方向/重复/分类/风险提示。

依赖并行实现的 app.services.invoice_parse（解析层）：
- parse_invoice_file(data, filename="") -> ParsedInvoice（含页面图/文字层/预览图）
- InvoiceParseError(message)：上传安全/解析失败时抛出中文提示

本模块不修改解析层；所有金额/税率/日期在这里归一化，并用 Decimal 做确定性校验。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date as DateOnly
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from app.config import BACKEND_DIR, settings
from app.models import Company, InvoiceFile, LedgerEntry
from app.services import invoice_parse, llm, reimbursement, retrieval
from app.services.categories import EXPENSE_CATEGORIES, income_categories_for
from app.services.tax_id import tax_id_checksum_ok

logger = logging.getLogger(__name__)

# 上传文件存放目录：运行时读 settings.uploads_dir（env UPLOADS_DIR 可覆盖）。
# UPLOADS_DIR 常量保留给既有测试 monkeypatch 到 tmp_path。
UPLOADS_DIR = settings.uploads_dir
_DEFAULT_UPLOADS_DIR = UPLOADS_DIR


def _uploads_dir() -> Path:
    """测试若 monkeypatch 了模块常量则优先用它；否则读 settings（支持 env 覆盖）。"""
    if Path(UPLOADS_DIR) != Path(_DEFAULT_UPLOADS_DIR):
        return Path(UPLOADS_DIR)
    return Path(settings.uploads_dir)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "pdf", "ofd", "xml", "bin"}

# 支出分类（兼容旧代码/测试的 CATEGORIES 名称；真实列表见 categories.py）
CATEGORIES: tuple[str, ...] = EXPENSE_CATEGORIES
RISK_CATEGORIES = {"业务招待", "餐饮"}

# ---------------------------------------------------------------------------
# D13 FIX-1：旅客运输电子客票（铁路 / 航空）的确定性税额规则
# ---------------------------------------------------------------------------

TICKET_RAIL = "rail_ticket"
TICKET_AIR = "air_itinerary"

# ---------------------------------------------------------------------------
# D31：报销明细建议（仅在 company.reimbursement_detail_enabled 且支出方向时）
# ---------------------------------------------------------------------------

EXPENSE_GROUP_OPTIONS = ("管理费用", "销售费用")
DEFAULT_EXPENSE_GROUP = "管理费用"
# 关键词 -> 默认费用大类下的相对路径；按优先级从上到下匹配
EXPENSE_DETAIL_KEYWORD_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("酒店", "住宿"), "差旅费/住宿费"),
    (("出租", "网约车", "打车", "停车", "过路"), "差旅费/交通费"),
    (("话费", "流量"), "通讯费"),
    (("宽带",), "网络费"),
    (("云",), "技术服务费"),
    (("物业",), "物业管理费"),
    (("房租", "租赁"), "租赁费"),
    (("水费", "电费"), "水电费"),
    (("快递", "物流", "运费"), "运输费"),
    (("广告", "推广"), "广告费"),
    (("会议", "会务"), "会议费"),
    (("审计",), "审计费"),
    (("律师", "诉讼"), "诉讼费"),
    (("培训",), "职工培训费"),
    (("维修",), "修理费"),
    (("保洁",), "清洁费"),
    (("文具", "办公用品", "耗材"), "办公费"),
    (("礼品", "宴请", "招待"), "招待费"),
    (("餐饮服务", "餐费"), "差旅费/餐饮费"),
)
MEAL_DETAIL_REMINDER = "请确认是出差餐费还是业务招待"


def is_expense_detail_enabled(company: Any) -> bool:
    return bool(getattr(company, "reimbursement_detail_enabled", False))


def _expense_detail_group(company: Any) -> str:
    group = clean_text(getattr(company, "default_expense_group", ""))
    return group if group in EXPENSE_GROUP_OPTIONS else DEFAULT_EXPENSE_GROUP


def _expense_detail_search_text(fields: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in fields.get("items") or []:
        if isinstance(item, dict):
            parts.append(clean_text(item.get("name")))
    parts.append(clean_text(fields.get("seller_name")))
    return " ".join(part for part in parts if part)


def ticket_expense_detail(ticket_type: str | None, group: str) -> str:
    """客票优先规则：铁路 -> 车船费；航空 -> 机票费。"""
    if ticket_type == TICKET_RAIL:
        return f"{group}/差旅费/车船费"
    if ticket_type == TICKET_AIR:
        return f"{group}/差旅费/机票费"
    return ""


def suggest_expense_detail(
    fields: dict[str, Any],
    company: Any,
    *,
    ticket_type: str | None = None,
) -> dict[str, Any]:
    """按固定规则给出报销明细建议（不调用模型）。

    返回 {"detail": 建议路径或 "", "category": 映射的 ALGO-4 分类或 None}。
    规则：客票优先；其次发票明细名称 + 销售方关键词；否则无建议。
    """
    group = _expense_detail_group(company)
    detail = ticket_expense_detail(ticket_type, group)
    if not detail:
        text = _expense_detail_search_text(fields)
        for keywords, relative in EXPENSE_DETAIL_KEYWORD_RULES:
            if any(keyword in text for keyword in keywords):
                detail = f"{group}/{relative}"
                break
    if not detail:
        return {"detail": "", "category": None}
    category = reimbursement.category_for_detail(detail)
    if not category:
        return {"detail": "", "category": None}
    return {"detail": detail, "category": category}


def apply_expense_detail_suggestion(
    fields: dict[str, Any],
    field_status: dict[str, dict[str, Any]],
    company: Any,
    *,
    ticket_type: str | None = None,
) -> None:
    """写入 fields['expense_detail'] 与 field_status['expense_detail']（仅启用且支出方向时调用）。"""
    if not is_expense_detail_enabled(company):
        return
    suggestion = suggest_expense_detail(fields, company, ticket_type=ticket_type)
    detail = suggestion["detail"]
    fields["expense_detail"] = detail
    if not detail:
        field_status["expense_detail"] = {
            "status": "ok",
            "reason": None,
            "suggestion": "",
        }
        return

    original_category = clean_text(fields.get("category"))
    mapped = suggestion["category"]
    reasons: list[str] = []
    if mapped:
        fields["category"] = mapped
        if original_category and original_category != mapped:
            reasons.append(f"按报销明细归为 {mapped}，原建议 {original_category}")
    if mapped == "餐饮":
        reasons.append(MEAL_DETAIL_REMINDER)
    field_status["expense_detail"] = {
        "status": "check" if reasons else "ok",
        "reason": "；".join(reasons) if reasons else None,
        "suggestion": detail,
    }
RAIL_INVOICE_LABEL = "电子发票（铁路电子客票）"
AIR_INVOICE_LABEL = "电子发票（航空运输电子客票行程单）"
RAIL_SELLER_LABEL = "铁路运输企业（12306）"
RAIL_TAX_RATE = Decimal("0.09")
RAIL_TAX_NOTE = (
    "铁路电子客票票面不列税额，按票价÷(1+9%)×9%计算"
    "（财政部 税务总局公告2026年第13号）"
)
PASSENGER_TRANSPORT_TIP = (
    "可抵扣进项限本单位员工因公出差；为客户等外部人员购买的车票不能抵扣"
)

# 识别字段（顺序即前端字段顺序）
FIELD_NAMES: tuple[str, ...] = (
    "invoice_number",
    "invoice_type",
    "date",
    "seller_name",
    "seller_tax_id",
    "buyer_name",
    "buyer_tax_id",
    "items",
    "amount",
    "tax_amount",
    "total",
    "total_in_words",
    "category",
)

_TAX_ID_PATTERN = re.compile(r"^[0-9A-Z]{18}$")
_MONEY_CENT = Decimal("0.01")
_TAX_RATE_QUANT = Decimal("0.0001")
_AMOUNT_TOLERANCE = Decimal("0.01")

_SYSTEM_PROMPT = (
    "你是发票识别助手。读取用户提供的发票图片或文字，严格输出一个 JSON 对象，不要输出其他内容。"
    "金额单位是元、必须用数字（不要带货币符号或千分位逗号）；税率用小数表示（例如 6% 写成 0.06，"
    "免税写 0）；日期用 YYYY-MM-DD。无法确认的字段填 null。"
    "JSON 字段：invoice_number（发票号码）、invoice_type（发票类型）、date（开票日期）、"
    "seller_name / seller_tax_id（销售方名称/税号）、buyer_name / buyer_tax_id（购买方名称/税号）、"
    "items（明细数组，每项 {name, amount, tax_rate, tax_amount}）、"
    "amount（合计金额/不含税）、tax_amount（合计税额）、total（价税合计）、total_in_words（价税合计大写）、"
    "category（分类：收入分类由系统按企业行业确定；支出从以下类别中选一个："
    + "、".join(EXPENSE_CATEGORIES)
    + "）。分类要结合发票明细与销售方判断：击球、招待、宴请、娱乐、餐饮类消费不要选「其他」。"
)


@dataclass
class RecognitionResult:
    """识别结果（API 直接返回的字段集合）。"""

    fields: dict[str, Any]
    field_status: dict[str, dict[str, Any]]
    direction: str | None
    warnings: list[str] = field(default_factory=list)
    risk_tips: list[dict[str, Any]] = field(default_factory=list)
    duplicate: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 归一化（纯函数，便于单测）
# ---------------------------------------------------------------------------


def clean_text(value: Any) -> str:
    """转成去首尾空白的字符串；None / 非法值返回空串。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    return str(value).strip()


def normalize_tax_id(value: Any) -> str:
    """税号：去空白、转大写。"""
    return re.sub(r"\s+", "", clean_text(value)).upper()


def _to_decimal(value: Any) -> Decimal | None:
    """把 "¥2,270.00" / 2270 / "2270元" 等转成 Decimal；无法解析返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except InvalidOperation:  # pragma: no cover - str(float) 不会失败
            return None
    text = clean_text(value)
    if not text:
        return None
    for symbol in ("¥", "￥", "元", ",", "，", " "):
        text = text.replace(symbol, "")
    if text in {"-", "—", "/"}:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def round_money(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(_MONEY_CENT, rounding=ROUND_HALF_UP)


def _json_money(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def normalize_tax_rate(value: Any) -> tuple[float, bool]:
    """税率归一化：6 / "6" / "6%" / 0.06 → 0.06；免税/免征/不征税 → (0.0, True)。"""
    text = clean_text(value)
    if not text:
        return 0.0, False
    if any(word in text for word in ("免税", "免征", "不征税", "零税率")):
        return 0.0, True
    has_percent = "%" in text or "％" in text
    cleaned = text.replace("%", "").replace("％", "")
    number = _to_decimal(cleaned)
    if number is None:
        return 0.0, False
    if has_percent or number >= 1:
        # 6 或 6% 都表示 6 个百分点；0.06 已经是小数形式
        number = number / Decimal("100")
    number = number.quantize(_TAX_RATE_QUANT, rounding=ROUND_HALF_UP)
    return float(number), False


def normalize_date(value: Any) -> str | None:
    """日期归一化：2026年10月17日 / 2026/10/17 / 2026.10.17 / 20261017 → 2026-10-17。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, DateOnly):
        return value.strftime("%Y-%m-%d")
    text = clean_text(value)
    if not text:
        return None
    text = text.split(" ")[0].split("T")[0]
    text = (
        text.replace("年", "-")
        .replace("月", "-")
        .replace("日", "")
        .replace("/", "-")
        .replace(".", "-")
    )
    text = text.strip("-")
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match is None:
        match = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    try:
        return DateOnly(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def normalize_category(value: Any) -> str:
    text = clean_text(value)
    if text in EXPENSE_CATEGORIES:
        return text
    for category in EXPENSE_CATEGORIES:
        if category != "其他" and category in text:
            return category
    return "其他"


# 模型分类缺失 / 不在 11 类 / 等于「其他」时，用明细、销售方等文本做确定性兜底。
# 顺序即优先级（业务招待优先于餐饮，避免「餐饮招待」被误判）。
_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("业务招待", ("高尔夫", "击球", "招待", "宴请", "交际", "礼品", "娱乐")),
    ("餐饮", ("餐费", "餐饮", "用餐", "饭")),
    ("办公用品", ("办公用品", "文具", "耗材")),
    ("差旅交通", ("差旅", "机票", "火车", "住宿", "酒店")),
    ("通讯网络", ("通讯", "话费", "流量", "宽带")),
    ("房租物业", ("房租", "物业")),
    ("水电", ("水电", "电费", "水费")),
    ("咨询服务", ("咨询", "顾问")),
    ("软件/信息服务采购", ("软件", "技术服务", "云服务", "信息技术")),
    ("采购成本", ("采购", "原材料", "货物", "设备")),
)


def infer_category_from_text(*texts: Any) -> str:
    """按关键词确定性推断分类（模型没给出可信分类时使用）；无命中返回「其他」。"""
    haystack = " ".join(clean_text(text) for text in texts if text)
    if not haystack:
        return "其他"
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(keyword in haystack for keyword in keywords):
            return category
    return "其他"


def normalize_fields(raw: dict[str, Any] | None) -> dict[str, Any]:
    """把模型/XML 的原始字段归一化成 API 输出字段。"""
    data = raw if isinstance(raw, dict) else {}
    items_raw = data.get("items") if isinstance(data.get("items"), list) else []
    items: list[dict[str, Any]] = []
    any_exempt = False
    for item in items_raw:
        if not isinstance(item, dict):
            continue
        tax_rate, exempt = normalize_tax_rate(item.get("tax_rate"))
        any_exempt = any_exempt or exempt
        items.append(
            {
                "name": clean_text(item.get("name")),
                "amount": _json_money(round_money(_to_decimal(item.get("amount")))),
                "tax_rate": tax_rate,
                "tax_amount": _json_money(
                    round_money(_to_decimal(item.get("tax_amount")))
                ),
                "tax_exempt": exempt,
            }
        )
    # 分类兜底：模型给出有效非「其他」分类则保留；否则按明细/销售方等文本确定性推断
    category = normalize_category(data.get("category"))
    if category == "其他":
        category = infer_category_from_text(
            data.get("seller_name"),
            data.get("item_summary"),
            *(item["name"] for item in items),
        )

    return {
        "invoice_number": re.sub(r"\s+", "", clean_text(data.get("invoice_number"))),
        "invoice_type": clean_text(data.get("invoice_type")),
        "date": normalize_date(data.get("date")),
        "seller_name": clean_text(data.get("seller_name")),
        "seller_tax_id": normalize_tax_id(data.get("seller_tax_id")),
        "buyer_name": clean_text(data.get("buyer_name")),
        "buyer_tax_id": normalize_tax_id(data.get("buyer_tax_id")),
        "items": items,
        "amount": _json_money(round_money(_to_decimal(data.get("amount")))),
        "tax_amount": _json_money(round_money(_to_decimal(data.get("tax_amount")))),
        "total": _json_money(round_money(_to_decimal(data.get("total")))),
        "total_in_words": clean_text(data.get("total_in_words")),
        "category": category,
        # 汇总的免税标记（明细中有免税项或合计税额为 0 且模型标注免税）
        "tax_exempt": bool(any_exempt or data.get("tax_exempt") is True),
    }


# ---------------------------------------------------------------------------
# D13 FIX-1：客票识别辅助（纯函数，便于单测）
# ---------------------------------------------------------------------------

_RAIL_FARE_RE = re.compile(
    r"票价[^0-9]{0,8}([0-9][0-9,，]*(?:\.[0-9]{1,2})?)"
)
_RAIL_ROUTE_RE = re.compile(
    r"([\u4e00-\u9fa5]{1,8}站)\s*[—–\-至到]\s*([\u4e00-\u9fa5]{1,8}站)"
)
_AIR_RATE_RE = re.compile(
    r"(?:增值税税率|税率)[^0-9%％]{0,8}([0-9]+(?:\.[0-9]+)?)\s*[%％]"
)
_ANY_RATE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*[%％]")
_AIR_TAX_RE = re.compile(
    r"(?:增值税税额|税额)[^0-9]{0,8}[¥￥]?\s*([0-9][0-9,，]*(?:\.[0-9]{1,2})?)"
)
_AIR_AMOUNT_RE = re.compile(
    r"(?:票价|不含税金额|金额)[^0-9]{0,8}[¥￥]?\s*"
    r"([0-9][0-9,，]*(?:\.[0-9]{1,2})?)"
)


def _parsed_text(parsed: invoice_parse.ParsedInvoice) -> str:
    """PDF/OFD 的文字层（有 coord_text 时一并拼接）。"""
    return "\n".join(
        part for part in (parsed.text_layer, parsed.coord_text) if part
    )


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def detect_ticket_type(
    fields: dict[str, Any], parsed: invoice_parse.ParsedInvoice
) -> str:
    """从 invoice_type 或 PDF/OFD 文字层识别铁路/航空客票；其他返回空串。"""
    invoice_type = _compact_text(fields.get("invoice_type") or "")
    text = _compact_text(_parsed_text(parsed))
    if _compact_text(RAIL_INVOICE_LABEL) in invoice_type or _compact_text(
        RAIL_INVOICE_LABEL
    ) in text:
        return TICKET_RAIL
    if _compact_text(AIR_INVOICE_LABEL) in invoice_type or _compact_text(
        AIR_INVOICE_LABEL
    ) in text:
        return TICKET_AIR
    return ""


def _first_decimal(pattern: re.Pattern[str], text: str) -> Decimal | None:
    match = pattern.search(text or "")
    if match is None:
        return None
    return round_money(_to_decimal(match.group(1)))


def _extract_rail_route(text: str) -> tuple[str, str] | None:
    match = _RAIL_ROUTE_RE.search(text or "")
    if match is None:
        return None
    return match.group(1), match.group(2)


def _model_tax_rate(raw: dict[str, Any] | None) -> float | None:
    """模型给出的非零税率（顶层或明细）；免税/0 不算「给了税率」。"""
    if not isinstance(raw, dict):
        return None
    candidates: list[Any] = [raw.get("tax_rate")]
    items = raw.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                candidates.append(item.get("tax_rate"))
    for candidate in candidates:
        rate, exempt = normalize_tax_rate(candidate)
        if exempt:
            continue
        if rate > 0:
            return float(rate)
    return None


def _apply_rail_ticket(
    fields: dict[str, Any], parsed: invoice_parse.ParsedInvoice
) -> dict[str, Any]:
    """铁路电子客票：票价含税，按 票价÷1.09×9% 计算，忽略模型税额。"""
    text = _parsed_text(parsed)
    fare = _first_decimal(_RAIL_FARE_RE, text)
    if fare is None:
        fare = _dec(fields.get("total"))
    if fare is None:
        return fields

    total = round_money(fare)
    if total is None:
        return fields
    tax_amount = round_money(total / (Decimal("1") + RAIL_TAX_RATE) * RAIL_TAX_RATE)
    if tax_amount is None:
        return fields
    amount = round_money(total - tax_amount)
    if amount is None:
        return fields

    route = _extract_rail_route(text)
    item_name = "铁路旅客运输服务"
    if route is not None:
        item_name = f"{item_name}（{route[0]}—{route[1]}）"

    updated = dict(fields)
    updated.update(
        {
            "invoice_type": fields.get("invoice_type") or RAIL_INVOICE_LABEL,
            "seller_name": RAIL_SELLER_LABEL,
            "seller_tax_id": "",
            "amount": _json_money(amount),
            "tax_amount": _json_money(tax_amount),
            "tax_rate": float(RAIL_TAX_RATE),
            "total": _json_money(total),
            "items": [
                {
                    "name": item_name,
                    "amount": _json_money(amount),
                    "tax_rate": float(RAIL_TAX_RATE),
                    "tax_amount": _json_money(tax_amount),
                    "tax_exempt": False,
                }
            ],
            "category": "差旅交通",
        }
    )
    return updated


def _apply_air_itinerary(
    fields: dict[str, Any],
    raw: dict[str, Any] | None,
    parsed: invoice_parse.ParsedInvoice,
) -> tuple[dict[str, Any], bool, bool]:
    """航空电子客票行程单：优先票面税率/税额；缺失则标记核对，不猜。"""
    text = _parsed_text(parsed)
    rate: float | None = None
    rate_match = _AIR_RATE_RE.search(text) or _ANY_RATE_RE.search(text)
    if rate_match is not None:
        rate = normalize_tax_rate(rate_match.group(1))[0]
        if rate <= 0:
            rate = None
    if rate is None:
        rate = _model_tax_rate(raw)

    printed_tax = _first_decimal(_AIR_TAX_RE, text)
    tax = printed_tax if printed_tax is not None else _dec(fields.get("tax_amount"))

    amount = _first_decimal(_AIR_AMOUNT_RE, text)
    if amount is None:
        amount = _dec(fields.get("amount"))
    total = _dec(fields.get("total"))
    if amount is None and total is not None and tax is not None:
        amount = round_money(total - tax)
    if total is None and amount is not None and tax is not None:
        total = round_money(amount + tax)

    updated = dict(fields)
    updated["invoice_type"] = fields.get("invoice_type") or AIR_INVOICE_LABEL
    updated["category"] = "差旅交通"
    if amount is not None:
        updated["amount"] = _json_money(amount)
    if tax is not None:
        updated["tax_amount"] = _json_money(tax)
    if rate is not None:
        updated["tax_rate"] = float(rate)
    if total is not None:
        updated["total"] = _json_money(total)
    if amount is not None or tax is not None:
        updated["items"] = [
            {
                "name": "航空旅客运输服务",
                "amount": _json_money(amount),
                "tax_rate": float(rate) if rate is not None else 0.0,
                "tax_amount": _json_money(tax),
                "tax_exempt": False,
            }
        ]
    return updated, rate is None, tax is None


def _finalize_ticket_status(
    ticket_type: str, status: dict[str, dict[str, Any]]
) -> None:
    """票面本身不列销售方/大写金额，属正常情况，不标请核对。"""
    if ticket_type == TICKET_RAIL:
        status["seller_name"] = {"status": "ok", "reason": None}
        status["seller_tax_id"] = {"status": "ok", "reason": None}
        status["total_in_words"] = {"status": "ok", "reason": None}
    elif ticket_type == TICKET_AIR:
        status["total_in_words"] = {"status": "ok", "reason": None}


def _apply_invented_rate_guard(
    fields: dict[str, Any],
    raw: dict[str, Any] | None,
    parsed: invoice_parse.ParsedInvoice,
    status: dict[str, dict[str, Any]],
) -> None:
    """PDF/OFD 文字层未显示任何税率，但模型给了税率 -> 标tax_rate/tax_amount核对。"""
    if parsed.kind not in {"pdf", "ofd"}:
        return
    text = _parsed_text(parsed)
    if not text.strip():
        return
    compact = _compact_text(text)
    if "%" in compact or "％" in compact or "免税" in compact or "不征税" in compact:
        return
    if _model_tax_rate(raw) is None:
        return
    reason = "票面未显示税率，请核对"
    status["tax_rate"] = {"status": "check", "reason": reason}
    _mark(status, "tax_amount", reason)


def passenger_transport_risk_tip() -> dict[str, Any]:
    """铁路旅客运输抵扣限制（带政策抽屉所需 doc_id/title/source）。"""
    doc = retrieval.get_doc("vat-passenger-transport")
    return {
        "doc_id": "vat-passenger-transport",
        "title": doc.title if doc is not None else "",
        "source": doc.source if doc is not None else "",
        "tip": PASSENGER_TRANSPORT_TIP,
    }


# ---------------------------------------------------------------------------
# 确定性校验
# ---------------------------------------------------------------------------


def _dec(value: Any) -> Decimal | None:
    return round_money(_to_decimal(value))


def _text_key(text: str) -> str:
    """文字层比对用：去掉空白与千分位逗号。"""
    return re.sub(r"[\s,，]", "", text or "")


def _text_contains_amount(text: str, amount: Decimal) -> bool:
    normalized = _text_key(text)
    candidates = {f"{amount:.2f}"}
    if amount == amount.to_integral_value():
        candidates.add(str(int(amount)))
    return any(candidate in normalized for candidate in candidates)


def _mark(
    status: dict[str, dict[str, Any]], name: str, reason: str | None = None
) -> None:
    if name not in FIELD_NAMES:
        return
    if reason is None:
        status.setdefault(name, {"status": "ok", "reason": None})
        return
    current = status.get(name)
    if current is not None and current["status"] == "check":
        return
    status[name] = {"status": "check", "reason": reason}


def _check_text_layer(
    fields: dict[str, Any], status: dict[str, dict[str, Any]], text_layer: str
) -> None:
    """PDF/OFD 文字层精确核对：发票号、双方税号、价税合计必须 verbatim 命中。"""
    if not text_layer.strip():
        return
    normalized_text = _text_key(text_layer)

    invoice_number = fields.get("invoice_number")
    if invoice_number and _text_key(invoice_number) not in normalized_text:
        _mark(status, "invoice_number", "文字层中未找到该发票号码，请核对")
    for name, reason in (
        ("seller_tax_id", "文字层中未找到销售方税号，请核对"),
        ("buyer_tax_id", "文字层中未找到购买方税号，请核对"),
    ):
        value = fields.get(name)
        if value and _text_key(value) not in normalized_text:
            _mark(status, name, reason)
    total = _dec(fields.get("total"))
    if total is not None and not _text_contains_amount(text_layer, total):
        _mark(status, "total", "文字层中未找到价税合计金额，请核对")


def invoice_number_reason(invoice_number: str, invoice_type: str) -> str | None:
    """发票号码位数提示；None 表示无需提示。

    规则（ASCII 数字口径，前端徽标必须与此一致，避免「数字位」说法打架）：
    - 20 位数字：数电票标准号码，任何类型都接受（含「电子发票（普通发票）」
      这类没有「数电」字样的数电票标签）；
    - 8 位数字：旧版普通/专用/增值税发票接受；
    - 其他位数按类型给期望值（数电/未知类型优先 20 位，旧版类型期望 8 位）；
    - 含非 ASCII 数字字符单独提示（全角数字也算非数字，与前端一致）。
    """
    text = clean_text(invoice_number)
    if not text:
        return None
    if any(char < "0" or char > "9" for char in text):
        return "发票号码含非数字字符，请核对"
    if len(text) == 20:
        return None
    digital = "数电" in invoice_type or "全电" in invoice_type
    old_hint = not digital and any(
        word in invoice_type for word in ("普通", "专用", "增值税")
    )
    if len(text) == 8 and old_hint:
        return None
    if old_hint:
        return "普通/专用发票号码应为 8 位数字，请核对"
    return "数电票号码应为 20 位数字，请核对"


def build_field_status(
    fields: dict[str, Any], parsed: invoice_parse.ParsedInvoice
) -> dict[str, dict[str, Any]]:
    """逐字段生成 ok / check 状态与中文原因。"""
    status: dict[str, dict[str, Any]] = {
        name: {"status": "ok", "reason": None} for name in FIELD_NAMES
    }

    # 必填文本字段
    for name, reason in (
        ("invoice_number", "未识别到发票号码，请核对"),
        ("invoice_type", "未识别到发票类型，请核对"),
        ("seller_name", "未识别到销售方名称，请核对"),
        ("buyer_name", "未识别到购买方名称，请核对"),
        ("total_in_words", "未识别到价税合计大写，请核对"),
    ):
        if not fields.get(name):
            _mark(status, name, reason)

    # 日期
    if fields.get("date") is None:
        _mark(status, "date", "日期格式无法识别，请核对")

    # 税号 18 位；18 位统一社会信用代码再做 GB 32100-2015 校验位检查
    # （仅识别提示，不拦截手动记账/入账）
    for name, label in (("seller_tax_id", "销售方"), ("buyer_tax_id", "购买方")):
        value = fields.get(name) or ""
        if not value:
            _mark(status, name, f"未识别到{label}税号，请核对")
        elif not _TAX_ID_PATTERN.fullmatch(value):
            _mark(status, name, f"{label}税号格式不正确（应为 18 位数字或大写字母），请核对")
        elif not tax_id_checksum_ok(value):
            _mark(status, name, "税号校验位不对，可能有一位识别错了，请核对")

    # 发票号码位数：ASCII 数字口径，数电 20 位 / 旧版普通专用 8 位
    # （与前端徽标共用同一套规则，见 invoice_number_reason）
    number_reason = invoice_number_reason(
        fields.get("invoice_number") or "", fields.get("invoice_type") or ""
    )
    if number_reason is not None:
        _mark(status, "invoice_number", number_reason)

    # 金额存在性
    amount = _dec(fields.get("amount"))
    tax_amount = _dec(fields.get("tax_amount"))
    total = _dec(fields.get("total"))
    if amount is None:
        _mark(status, "amount", "未识别到合计金额，请核对")
    if tax_amount is None:
        _mark(status, "tax_amount", "未识别到合计税额，请核对")
    if total is None:
        _mark(status, "total", "未识别到价税合计，请核对")

    # 金额 + 税额 == 价税合计
    if (
        amount is not None
        and tax_amount is not None
        and total is not None
        and abs(amount + tax_amount - total) > _AMOUNT_TOLERANCE
    ):
        reason = "金额 + 税额 ≠ 价税合计，请核对"
        _mark(status, "amount", reason)
        _mark(status, "tax_amount", reason)
        _mark(status, "total", reason)

    # 明细小计 == 合计金额
    items = fields.get("items") or []
    if not items:
        _mark(status, "items", "未识别到发票明细，请核对")
    else:
        item_amounts = [_dec(item.get("amount")) for item in items]
        if any(value is None for value in item_amounts):
            _mark(status, "items", "明细金额不完整，请核对")
        elif amount is not None and abs(sum(item_amounts) - amount) > _AMOUNT_TOLERANCE:
            _mark(status, "items", "明细金额合计与发票金额不一致，请核对")
            _mark(status, "amount", "明细金额合计与发票金额不一致，请核对")

    # PDF/OFD 文字层精确核对
    text_layer = parsed.text_layer or parsed.coord_text or ""
    _check_text_layer(fields, status, text_layer)
    return status


# ---------------------------------------------------------------------------
# D25/D28：买卖方名称 ↔ 税号互相校验（仅识别建议，不落库、不改 fields 值）
# ---------------------------------------------------------------------------

_PARTY_NAME_PUNCT_RE = re.compile(
    r"[\s\u3000·．.,，、;；:：'\"“”‘’()（）\[\]【】{}<>《》\-—_/\\|]+"
)
_COMPANY_NAME_SUFFIXES = ("有限责任公司", "有限公司", "有限")


def normalize_party_name(value: Any) -> str:
    """名称比较用：全角转半角、去空格/标点、忽略有限公司/有限责任公司后缀差异。"""
    text = unicodedata.normalize("NFKC", clean_text(value))
    text = _PARTY_NAME_PUNCT_RE.sub("", text)
    for suffix in _COMPANY_NAME_SUFFIXES:
        if text.endswith(suffix):
            return text[: -len(suffix)].casefold()
    return text.casefold()


def _normalize_tax_id_match(value: Any) -> str:
    """税号比较用：全角转半角、去空白/标点、转大写（只保留 0-9A-Z）。"""
    text = unicodedata.normalize("NFKC", clean_text(value))
    return re.sub(r"[^0-9A-Z]", "", text.upper())


def _add_party_suggestion(
    status: dict[str, dict[str, Any]], field: str, suggestion: str, note: str
) -> None:
    """给字段加建议：status=check + 中文原因 + suggestion；不改动 fields 值。"""
    entry = status.setdefault(field, {"status": "ok", "reason": None})
    entry["suggestion"] = suggestion
    entry["status"] = "check"
    entry["reason"] = note


def _party_history(
    session: Session, company_id: int
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """本企业历史台账的对方单位索引（一次查询；只取判断所需的 4 列）。

    返回 (normalised 名称 -> 税号集合, 税号 -> 最近一条名称)。缺名称或税号的行跳过。
    只 select 需要的列并优先在 SQL 端过滤，避免把全部 LedgerEntry 实体读进内存
    （D25 独立评审第 9 条：历史台账较大时整表实体加载会拖慢批量识别）。
    """
    name_to_tax_ids: dict[str, set[str]] = {}
    tax_to_latest: dict[str, tuple[tuple[DateOnly, int], str]] = {}
    rows = session.exec(
        select(
            LedgerEntry.id,
            LedgerEntry.date,
            LedgerEntry.counterparty_name,
            LedgerEntry.counterparty_tax_id,
        )
        .where(LedgerEntry.company_id == company_id)
        # 名称和税号都必须非空才算历史对方单位（NULL/空串在 SQL 端就过滤掉）
        .where(LedgerEntry.counterparty_name != "")
        .where(LedgerEntry.counterparty_tax_id != "")
    ).all()
    for entry_id, entry_date, raw_name, raw_tax_id in rows:
        name = clean_text(raw_name)
        tax_id = clean_text(raw_tax_id)
        if not name or not tax_id:
            continue
        name_key = normalize_party_name(name)
        tax_key = _normalize_tax_id_match(tax_id)
        if not name_key or not tax_key:
            continue
        name_to_tax_ids.setdefault(name_key, set()).add(tax_key)
        sort_key = (entry_date, int(entry_id or 0))
        current = tax_to_latest.get(tax_key)
        if current is None or sort_key > current[0]:
            tax_to_latest[tax_key] = (sort_key, name)
    return name_to_tax_ids, {
        tax_key: latest[1] for tax_key, latest in tax_to_latest.items()
    }


def _direction_warning_conflicts(warning: str) -> bool:
    """自动方向确定后应丢弃的旧方向警告（自相矛盾）。"""
    return "都不是本企业" in warning or "无法判断收支方向" in warning


def _apply_party_matching(
    fields: dict[str, Any],
    field_status: dict[str, dict[str, Any]],
    company: Company,
    session: Session,
) -> tuple[str | None, bool]:
    """D25 §2：本企业/历史对方单位匹配；返回 (auto_direction, both_sides_ours)。

    只写 field_status 的 suggestion/reason，不改 fields 值；auto_direction 仅在
    名称判断出本企业、且不是买卖双方都为本企业时返回。
    """
    company_name_raw = clean_text(getattr(company, "name", ""))
    company_tax_raw = clean_text(getattr(company, "tax_id", ""))
    company_name = normalize_party_name(company_name_raw)
    company_tax = _normalize_tax_id_match(company_tax_raw)

    side_data: dict[str, dict[str, Any]] = {}
    for side, name_field, tax_field in (
        ("buyer", "buyer_name", "buyer_tax_id"),
        ("seller", "seller_name", "seller_tax_id"),
    ):
        raw_name = clean_text(fields.get(name_field))
        raw_tax = clean_text(fields.get(tax_field))
        name_key = normalize_party_name(raw_name)
        tax_key = _normalize_tax_id_match(raw_tax)
        side_data[side] = {
            "name_field": name_field,
            "tax_field": tax_field,
            "name_key": name_key,
            "tax_key": tax_key,
            "name_match": bool(company_name and name_key == company_name),
            "tax_match": bool(company_tax and tax_key == company_tax),
        }

    buyer_ours = side_data["buyer"]["name_match"] or side_data["buyer"]["tax_match"]
    seller_ours = side_data["seller"]["name_match"] or side_data["seller"]["tax_match"]
    both_ours = bool(buyer_ours and seller_ours)

    # a) 本企业（双向）：税号命中 -> 名称不一致提示；名称命中 -> 税号建议 + 自动方向
    auto_direction: str | None = None
    for side, data in side_data.items():
        if data["tax_match"] and company_name and data["name_key"] != company_name:
            _add_party_suggestion(
                field_status,
                data["name_field"],
                company_name_raw,
                "名称与本企业资料不一致",
            )
        if data["name_match"] and not data["tax_match"]:
            if company_tax_raw:
                _add_party_suggestion(
                    field_status,
                    data["tax_field"],
                    company_tax_raw,
                    "名称是本企业，税号与企业资料不一致，已建议改为企业资料中的税号",
                )
            if not both_ours:
                auto_direction = "expense" if side == "buyer" else "income"

    # b) 历史对方单位（本企业自身那一侧不参与）
    name_to_tax_ids, tax_to_latest = _party_history(session, int(company.id))
    for data in side_data.values():
        if data["name_match"] or data["tax_match"]:
            continue
        name_key = data["name_key"]
        tax_key = data["tax_key"]
        known_name = tax_to_latest.get(tax_key) if tax_key else None
        if known_name and normalize_party_name(known_name) != name_key:
            _add_party_suggestion(
                field_status,
                data["name_field"],
                known_name,
                f"该税号以前对应「{known_name}」，请核对名称",
            )
        known_tax_ids = name_to_tax_ids.get(name_key) if name_key else None
        if known_tax_ids is not None and len(known_tax_ids) == 1:
            known_tax = next(iter(known_tax_ids))
            # D25 独立评审第 4 条：规范后值相同就不再建议（采用也改不了任何东西）
            if tax_key != known_tax:
                _add_party_suggestion(
                    field_status,
                    data["tax_field"],
                    known_tax,
                    f"该名称以前使用税号 {known_tax}，请核对",
                )
    return auto_direction, both_ours


# ---------------------------------------------------------------------------
# 收支方向 / 重复 / 风险提示
# ---------------------------------------------------------------------------


def resolve_direction(
    fields: dict[str, Any], company: Company
) -> tuple[str | None, list[str]]:
    """用公司统一社会信用代码判断进项/销项；返回 (direction, warnings)。"""
    warnings: list[str] = []
    company_tax_id = normalize_tax_id(company.tax_id)
    buyer_tax_id = fields.get("buyer_tax_id") or ""
    seller_tax_id = fields.get("seller_tax_id") or ""

    if not company_tax_id:
        warnings.append(
            "企业资料还没有填写统一社会信用代码，无法判断收支方向，请到「企业设置」补充"
        )
        return None, warnings

    buyer_matches = bool(buyer_tax_id) and buyer_tax_id == company_tax_id
    seller_matches = bool(seller_tax_id) and seller_tax_id == company_tax_id
    if buyer_matches and seller_matches:
        warnings.append("这张发票的购买方和销售方都是本企业，请核对")
        return None, warnings
    if buyer_matches:
        return "expense", warnings
    if seller_matches:
        return "income", warnings
    warnings.append("这张发票的购买方和销售方都不是本企业，请确认")
    return None, warnings


def find_duplicate_invoice(
    session: Session, company_id: int, invoice_number: str | None
) -> LedgerEntry | None:
    """同公司同发票号是否已入账。"""
    number = clean_text(invoice_number)
    if not number:
        return None
    return session.exec(
        select(LedgerEntry).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.invoice_number == number,
        )
    ).first()


def _duplicate_payload(entry: LedgerEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "date": entry.date.isoformat(),
        "total": float(entry.total),
        "category": entry.category,
    }


def risk_tips_for_category(category: str) -> list[dict[str, Any]]:
    """业务招待/餐饮关联知识库政策提示（带 doc_id/title 供前端打开政策抽屉）。"""
    if category not in RISK_CATEGORIES:
        return []
    tips: list[dict[str, Any]] = []
    for doc_id, tip in (
        (
            "eit-expense-deduction",
            "业务招待费按发生额的 60% 扣除，且最高不超过当年销售（营业）收入的 5‰。",
        ),
        (
            "vat-input-nondeductible",
            "一般纳税人用于交际应酬（餐饮、娱乐等）的进项税额不得抵扣。",
        ),
    ):
        doc = retrieval.get_doc(doc_id)
        tips.append(
            {
                "doc_id": doc_id,
                "title": doc.title if doc is not None else "",
                "source": doc.source if doc is not None else "",
                "tip": tip,
            }
        )
    return tips


# ---------------------------------------------------------------------------
# XML（数电票结构化文件）——直接解析，不调模型
# ---------------------------------------------------------------------------

_ITEM_CONTAINER_NAMES = {"Item", "InvoiceItem", "ItemsItem", "GoodsItem"}
_ITEM_NAME_ALIASES = {
    "ItemName",
    "GoodsName",
    "项目名称",
    "货物或应税劳务名称",
    "货物或应税劳务、服务名称",
}

_XML_ALIASES: dict[str, tuple[str, ...]] = {
    "invoice_number": ("InvoiceNumber", "InvoiceNo", "EInvoiceNumber", "发票号码", "数电票号码"),
    "invoice_type": ("InvoiceType", "InvoiceTypeName", "发票类型", "发票种类"),
    "date": ("IssueDate", "IssueTime", "InvoiceDate", "开票日期", "开票时间"),
    "buyer_name": ("BuyerName", "PurchaserName", "购买方名称", "购方名称"),
    "buyer_tax_id": (
        "BuyerTaxID",
        "BuyerTaxId",
        "BuyerId",
        "PurchaserTaxID",
        "购买方纳税人识别号",
        "购买方统一社会信用代码",
        "购方税号",
    ),
    "seller_name": ("SellerName", "销售方名称", "销方名称"),
    "seller_tax_id": (
        "SellerTaxID",
        "SellerTaxId",
        "SellerId",
        "销售方纳税人识别号",
        "销售方统一社会信用代码",
        "销方税号",
    ),
    "amount": ("Amount", "TotalAmount", "合计金额", "金额"),
    "tax_amount": ("TaxAmount", "TotalTax", "合计税额", "税额"),
    "total": (
        "TotalTax-includedAmount",
        "TotalAmountWithTax",
        "价税合计",
        "价税合计（小写）",
        "Total",
        "含税金额",
    ),
    "total_in_words": (
        "TotalTax-includedAmountInWords",
        "TotalInWords",
        "价税合计（大写）",
        "大写金额",
        "AmountInWords",
    ),
    "category": ("Category", "分类"),
}


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _safe_parse_xml(xml_bytes: bytes):
    """用 defusedxml 解析（阻断 XXE / 实体膨胀）；不可用时退回 ElementTree 并显式拒绝 DTD。"""
    try:
        from defusedxml import ElementTree as DefusedET  # type: ignore

        return DefusedET.fromstring(xml_bytes)
    except ImportError:  # pragma: no cover - defusedxml 由依赖提供，此处防御性兜底
        import xml.etree.ElementTree as ET

        lowered = xml_bytes[:4096].lower()
        if b"<!doctype" in lowered or b"<!entity" in lowered:
            raise invoice_parse.InvoiceParseError("发票 XML 含有不安全的实体声明，已拒绝")
        return ET.fromstring(xml_bytes)


def parse_xml_invoice(xml_bytes: bytes) -> dict[str, Any]:
    """从数电票 XML 中尽力提取结构化字段（标签名兼容英文/中文）。"""
    try:
        root = _safe_parse_xml(xml_bytes)
    except invoice_parse.InvoiceParseError:
        raise
    except Exception as exc:  # noqa: BLE001 - XML 解析失败统一转中文提示
        raise invoice_parse.InvoiceParseError("发票 XML 无法解析，请上传 PDF/OFD 或图片") from exc

    values: dict[str, list[str]] = {}
    for element in root.iter():
        text = (element.text or "").strip()
        if text:
            values.setdefault(_local_name(element.tag), []).append(text)

    def pick(aliases: tuple[str, ...]) -> str | None:
        for alias in aliases:
            hits = values.get(alias)
            if hits:
                return hits[0]
        return None

    raw: dict[str, Any] = {field: pick(aliases) for field, aliases in _XML_ALIASES.items()}

    # 明细：优先找 Item 容器；找不到时按父节点分组退回
    items: list[dict[str, Any]] = []
    for element in root.iter():
        if _local_name(element.tag) not in _ITEM_CONTAINER_NAMES:
            continue
        child_values: dict[str, str] = {}
        for child in element.iter():
            text = (child.text or "").strip()
            name = _local_name(child.tag)
            if text and name not in child_values:
                child_values[name] = text
        item_name = next(
            (child_values[name] for name in _ITEM_NAME_ALIASES if name in child_values),
            "",
        )
        if not item_name and not child_values:
            continue
        items.append(
            {
                "name": item_name,
                "amount": pick_from(child_values, ("Amount", "金额", "ItemAmount")),
                "tax_rate": pick_from(child_values, ("TaxRate", "税率")),
                "tax_amount": pick_from(child_values, ("TaxAmount", "税额")),
            }
        )
    raw["items"] = items

    if not any(raw.get(name) for name in ("invoice_number", "total", "buyer_name", "seller_name")):
        raise invoice_parse.InvoiceParseError("发票 XML 中没有识别到有效字段，请上传 PDF/OFD 或图片")
    return raw


def pick_from(mapping: dict[str, str], aliases: tuple[str, ...]) -> str | None:
    for alias in aliases:
        if mapping.get(alias):
            return mapping[alias]
    return None


# ---------------------------------------------------------------------------
# 模型识别（图片 / PDF / OFD）
# ---------------------------------------------------------------------------


def _build_vision_messages(parsed: invoice_parse.ParsedInvoice) -> list[dict[str, Any]]:
    """构造视觉识别 messages：有页面图发图片；OFD 无图时退化为「文字 + 坐标」。"""
    if parsed.images:
        content: list[dict[str, Any]] = [
            {"type": "text", "text": "请识别这张发票，按系统提示输出 JSON。"}
        ]
        content.extend(llm.image_part(image) for image in parsed.images)
        return [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]
    if parsed.coord_text:
        return [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "以下是从 OFD 提取的文字及其坐标（格式 [x,y] 文字，x 越小越靠左）：\n"
                    + parsed.coord_text
                    + "\n请据此判断购买方（左）与销售方（右），按系统提示输出 JSON。"
                ),
            },
        ]
    raise invoice_parse.InvoiceParseError("无法读取发票内容，请重新上传")


async def _extract_fields(parsed: invoice_parse.ParsedInvoice) -> dict[str, Any]:
    """XML 直接解析；图片/PDF/OFD 交给视觉模型。"""
    if parsed.kind == "xml":
        if not parsed.xml_bytes:
            raise invoice_parse.InvoiceParseError("发票 XML 内容为空，无法解析")
        return parse_xml_invoice(parsed.xml_bytes)
    raw = await llm.chat_json(_build_vision_messages(parsed), timeout=60)
    if not isinstance(raw, dict):
        raise llm.LLMError("AI 返回的数据格式异常，请稍后重试")
    return raw


async def recognize_invoice(
    data: bytes,
    *,
    filename: str,
    company: Company,
    session: Session,
) -> tuple[invoice_parse.ParsedInvoice, RecognitionResult]:
    """解析 + 识别 + 归一化/校验/方向/重复/风险提示。"""
    parsed = invoice_parse.parse_invoice_file(data, filename=filename)
    raw = await _extract_fields(parsed)
    fields = normalize_fields(raw)

    # D13 FIX-1：铁路/航空客票先做确定性税额处理（优先级高于模型税率）
    ticket_type = detect_ticket_type(fields, parsed)
    ticket_warnings: list[str] = []
    air_rate_missing = False
    air_tax_missing = False
    if ticket_type == TICKET_RAIL:
        fields = _apply_rail_ticket(fields, parsed)
        ticket_warnings.append(RAIL_TAX_NOTE)
    elif ticket_type == TICKET_AIR:
        fields, air_rate_missing, air_tax_missing = _apply_air_itinerary(
            fields, raw, parsed
        )

    field_status = build_field_status(fields, parsed)
    if ticket_type == TICKET_RAIL:
        _finalize_ticket_status(ticket_type, field_status)
    elif ticket_type == TICKET_AIR:
        _finalize_ticket_status(ticket_type, field_status)
        if air_rate_missing:
            field_status["tax_rate"] = {
                "status": "check",
                "reason": "票面未显示税率，请核对",
            }
        if air_tax_missing:
            field_status["tax_amount"] = {
                "status": "check",
                "reason": "票面未显示税额，请核对",
            }
    else:
        # 普通发票防模型编造税率：客票已在上面单独处理
        _apply_invented_rate_guard(fields, raw, parsed, field_status)

    # D25/D28：名称↔税号互相校验（仅建议），在决定收支方向之前执行
    auto_direction, both_sides_ours = _apply_party_matching(
        fields, field_status, company, session
    )
    direction, direction_warnings = resolve_direction(fields, company)
    if both_sides_ours:
        # 买卖双方都识别成本企业（名称或税号任一匹配）：不自动选方向，保留警告
        direction = None
        direction_warnings = [
            warning
            for warning in direction_warnings
            if not _direction_warning_conflicts(warning)
        ]
        if not any("购买方和销售方都是本企业" in warning for warning in direction_warnings):
            direction_warnings.append("这张发票的购买方和销售方都是本企业，请核对")
    elif auto_direction is not None and direction is None:
        # 名称明确是本企业、税号误识别：自动按买方=支出 / 卖方=收入；
        # 丢掉与自动方向自相矛盾的旧警告（「都不是本企业」/「无法判断收支方向」）
        direction = auto_direction
        direction_warnings = [
            warning
            for warning in direction_warnings
            if not _direction_warning_conflicts(warning)
        ]
    # D27：收入发票默认取本公司行业收入列表的第一项（如批发零售→商品销售收入、
    # 信息技术→软件服务、未知行业→主营业务收入）；支出继续沿用上面的关键词规则；
    # 方向未知时保留支出分类（用户仍可在表单里改方向并重选分类）。
    if direction == "income":
        fields["category"] = income_categories_for(company)[0]
    elif direction == "expense":
        # D31：启用报销明细时给出明细建议（不额外调用模型）；收入方向不写该字段
        apply_expense_detail_suggestion(
            fields, field_status, company, ticket_type=ticket_type
        )
    warnings = [*direction_warnings, *ticket_warnings]
    duplicate = find_duplicate_invoice(
        session, int(company.id), fields.get("invoice_number")
    )
    if duplicate is not None:
        warnings.append(
            "这张发票已入账（"
            + duplicate.date.isoformat()
            + "，"
            + f"{float(duplicate.total):,.2f}"
            + " 元），如仍需入账请确认覆盖"
        )
    risk_tips = risk_tips_for_category(fields["category"])
    if ticket_type == TICKET_RAIL:
        risk_tips = [*risk_tips, passenger_transport_risk_tip()]
    result = RecognitionResult(
        fields=fields,
        field_status=field_status,
        direction=direction,
        warnings=warnings,
        risk_tips=risk_tips,
        duplicate=_duplicate_payload(duplicate) if duplicate is not None else None,
    )
    return parsed, result


# ---------------------------------------------------------------------------
# 文件保存 / 预览（stored_path 仅内部使用，绝不返回给前端）
# ---------------------------------------------------------------------------


def _safe_extension(parsed: invoice_parse.ParsedInvoice, filename: str) -> str:
    ext = clean_text(parsed.original_ext).lower().lstrip(".")
    if ext in _ALLOWED_EXTENSIONS:
        return ext
    suffix = Path(clean_text(filename)).suffix.lower().lstrip(".")
    return suffix if suffix in _ALLOWED_EXTENSIONS else "bin"


def save_invoice_file(
    data: bytes,
    parsed: invoice_parse.ParsedInvoice,
    *,
    company_id: int,
    original_name: str = "",
) -> InvoiceFile:
    """保存原文件 + 预览图 sidecar；id 用 uuid，绝不用用户文件名当路径。"""
    directory = _uploads_dir() / str(company_id)
    directory.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex
    stored_path = directory / f"{file_id}.{_safe_extension(parsed, original_name)}"
    stored_path.write_bytes(data)
    if parsed.preview_jpeg:
        Path(str(stored_path) + ".preview.jpg").write_bytes(parsed.preview_jpeg)
    return InvoiceFile(
        id=file_id,
        company_id=int(company_id),
        original_name=clean_text(original_name)[:255],
        stored_path=str(stored_path),
        mime=clean_text(parsed.original_mime) or "application/octet-stream",
        size=len(data),
    )


def preview_path_for(invoice_file: InvoiceFile) -> Path | None:
    """返回预览图路径：优先 sidecar，图片原文件可兜底；其他格式没有则 None。"""
    stored = Path(invoice_file.stored_path)
    sidecar = Path(str(stored) + ".preview.jpg")
    if sidecar.exists():
        return sidecar
    if stored.exists() and (invoice_file.mime or "").startswith("image/"):
        return stored
    return None


# ---------------------------------------------------------------------------
# D14：原件下载文件名 / 文件清理
# ---------------------------------------------------------------------------

_FILENAME_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f\"'\\/:*?<>|]")


def sanitize_original_filename(original_name: str, *, extension: str = "") -> str:
    """清理下载文件名：去目录/引号/CRLF/控制字符；空名用 invoice + 原扩展名。"""
    name = clean_text(original_name).replace("\\", "/")
    name = name.rsplit("/", 1)[-1]
    name = _FILENAME_FORBIDDEN_RE.sub("", name)
    name = name.strip().strip(".").strip()
    if not name:
        ext = clean_text(extension).lower().lstrip(".")
        name = f"invoice.{ext}" if ext else "invoice"
    return name[:255]


def _delete_path(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("删除文件失败：%s", path)


def delete_invoice_file(session: Session, invoice_file: InvoiceFile) -> None:
    """删除原文件 + 预览/缩略图 sidecar + InvoiceFile 行（不 commit，由调用方控制事务）。

    仅用于确认「没有其他 LedgerEntry 引用该 file_id」之后。
    """
    stored = Path(invoice_file.stored_path) if invoice_file.stored_path else None
    if stored is not None:
        _delete_path(stored)
        _delete_path(Path(str(stored) + ".preview.jpg"))
        _delete_path(Path(str(stored) + ".thumb.jpg"))
    session.delete(invoice_file)


def has_other_entry(
    session: Session, file_id: str, exclude_entry_id: int | None = None
) -> bool:
    """是否有账目引用该发票文件（跨公司查询；可排除正在删除的账目）。"""
    statement = select(LedgerEntry.id).where(LedgerEntry.file_id == file_id)
    if exclude_entry_id is not None:
        statement = statement.where(LedgerEntry.id != exclude_entry_id)
    return session.exec(statement).first() is not None


def _as_utc(value: datetime) -> datetime:
    """SQLite 读出的 datetime 可能无时区；统一按 UTC 比较。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def cleanup_unreferenced_files(
    session: Session,
    *,
    days: int = 7,
    now: datetime | None = None,
    dry_run: bool = False,
) -> int:
    """删除超过 N 天且无账目引用的发票文件（含 sidecar + InvoiceFile 行）。

    返回清理数量；dry_run=True 时只统计、不删除。日志只记数量和失败，不记文件名/内容。
    """
    cutoff = _as_utc(now or datetime.now(timezone.utc)) - timedelta(
        days=max(int(days), 0)
    )
    files = list(session.exec(select(InvoiceFile)).all())
    removed = 0
    for invoice_file in files:
        if _as_utc(invoice_file.created_at) >= cutoff:
            continue
        if has_other_entry(session, invoice_file.id):
            continue
        if dry_run:
            removed += 1
            continue
        try:
            delete_invoice_file(session, invoice_file)
            removed += 1
        except Exception:  # noqa: BLE001 - 单个文件失败不能中断整体清理
            logger.warning("清理发票文件失败 file_id=%s", invoice_file.id)
    if removed and not dry_run:
        session.commit()
    logger.info(
        "清理未入账发票文件完成 removed=%s older_than_days=%s dry_run=%s",
        removed,
        days,
        dry_run,
    )
    return removed

