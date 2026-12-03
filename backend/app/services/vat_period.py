"""增值税申报周期（按月/按季）的唯一判定入口。

- 一般纳税人固定按月；
- 小规模纳税人按 `Company.vat_filing_period`（默认 quarter）。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

VAT_FILING_PERIODS = ("quarter", "month")

VAT_PERIOD_LABELS = {
    "quarter": "按季",
    "month": "按月",
}

# 体检/估算文案里的期间词
VAT_PERIOD_WORDING = {
    "quarter": "本季度",
    "month": "本月",
}

VAT_PERIOD_EXEMPT_TEXT = {
    "quarter": "该季度免征",
    "month": "该月免征",
}

# 小规模纳税人起征点（D21：按季 30 万 / 按月 10 万）
VAT_THRESHOLDS = {
    "quarter": Decimal("300000"),
    "month": Decimal("100000"),
}

# 「接近起征点」阈值（90%）
VAT_CLOSE_THRESHOLDS = {
    "quarter": Decimal("270000"),
    "month": Decimal("90000"),
}


def vat_judging_period(company: Any) -> str:
    """返回企业增值税的判定周期：month 或 quarter。"""
    if getattr(company, "taxpayer_type", "small") != "small":
        return "month"
    value = (getattr(company, "vat_filing_period", "") or "").strip()
    return "month" if value == "month" else "quarter"
