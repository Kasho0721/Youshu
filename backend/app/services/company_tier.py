"""企业所在地类型（城建税档次）的唯一判定入口。

- 存库值优先（`Company.city_tier`）；
- 旧数据没有存库值时，回退到按 `region` 文本推断的旧逻辑，保证历史金额不变。
"""

from __future__ import annotations

from typing import Any

CITY_TIERS = ("urban", "county", "other")

CITY_TIER_LABELS = {
    "urban": "市区",
    "county": "县城、镇",
    "other": "其他地区",
}

CITY_CONSTRUCTION_TAX_RATES = {
    "urban": "7%",
    "county": "5%",
    "other": "1%",
}


def infer_city_tier(region: str | None) -> str:
    """按企业所在地区文本推断城建税档次（仅用于旧数据回退）。"""
    text = (region or "").strip()
    if not text:
        return "urban"
    if any(word in text for word in ("县", "镇")):
        return "county"
    if any(word in text for word in ("市", "区", "杭州")):
        return "urban"
    return "other"


def company_city_tier(company: Any) -> str:
    """企业城建税档次：存库值优先，空值回退到地区文本推断。"""
    stored = (getattr(company, "city_tier", "") or "").strip()
    if stored in CITY_TIERS:
        return stored
    return infer_city_tier(getattr(company, "region", ""))
