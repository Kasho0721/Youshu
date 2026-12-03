"""D21：小规模纳税人按月/按季申报的增值税口径测试（虚构数据）。"""

from __future__ import annotations

from datetime import date as DateOnly
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services import filing, health_check, prompts, tax_calc
from app.services.legal import LEGAL_VERSION
from app.services.vat_period import vat_judging_period

PASSWORD = "password123"
TODAY = DateOnly(2026, 10, 18)


def make_company(**overrides) -> SimpleNamespace:
    values = {
        "id": 900,
        "user_id": 900,
        "name": "杭州测试申报有限公司",
        "short_name": "测试申报",
        "taxpayer_type": "small",
        "vat_filing_period": "quarter",
        "city_tier": "urban",
        "industry": "批发零售",
        "region": "浙江省杭州市",
        "tax_id": "91330100MA2DEMO123",
        "entity_type": "company",
        "employee_count": 12,
        "total_assets": Decimal("800000.00"),
        "created_at": datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def income(
    amount,
    day: int,
    *,
    month: int = 10,
    category: str = "产品收入",
    tax_amount="0",
):
    return SimpleNamespace(
        direction="income",
        date=DateOnly(2026, month, day),
        amount=Decimal(str(amount)),
        tax_amount=Decimal(str(tax_amount)),
        total=Decimal(str(amount)) + Decimal(str(tax_amount)),
        category=category,
        source="invoice",
        invoice_number=None,
        needs_review=False,
    )


def expense(amount, day: int, *, month: int = 10, tax_amount="0"):
    return SimpleNamespace(
        direction="expense",
        date=DateOnly(2026, month, day),
        amount=Decimal(str(amount)),
        tax_amount=Decimal(str(tax_amount)),
        total=Decimal(str(amount)) + Decimal(str(tax_amount)),
        category="采购成本",
        source="invoice",
        invoice_number=None,
        needs_review=False,
    )


def by_id(findings) -> dict[str, dict]:
    return {finding["id"]: finding for finding in findings}


def company_payload(**overrides) -> dict:
    payload = {
        "name": "杭州测试科技有限公司",
        "short_name": "测试科技",
        "taxpayer_type": "small",
        "industry": "批发零售",
        "region": "浙江省杭州市",
        "city_tier": "urban",
        "vat_filing_period": "quarter",
        "entity_type": "company",
        "employee_count": 12,
        "total_assets": 800000,
    }
    payload.update(overrides)
    return payload


def register_without_company(client, username: str) -> dict[str, str]:
    response = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "password": PASSWORD,
            "agree": True,
            "terms_version": LEGAL_VERSION,
        },
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_vat_judging_period_rules():
    assert vat_judging_period(make_company(taxpayer_type="general", vat_filing_period="quarter")) == "month"
    assert vat_judging_period(make_company(vat_filing_period="")) == "quarter"
    assert vat_judging_period(make_company(vat_filing_period="month")) == "month"


def test_vat_for_range_monthly_vs_quarterly():
    entries = [
        income(120000, 5, month=7),
        income(80000, 5, month=8),
        income(50000, 5, month=9),
    ]
    start, end = DateOnly(2026, 7, 1), DateOnly(2026, 9, 30)

    monthly = health_check.vat_for_range(make_company(vat_filing_period="month"), entries, start, end)
    assert monthly["vat"] == pytest.approx(1200.0)
    assert monthly["surcharges"] == pytest.approx(72.0)
    assert monthly["total"] == pytest.approx(1272.0)
    assert [unit["income_amount"] for unit in monthly["units"]] == [
        120000.0,
        80000.0,
        50000.0,
    ]

    quarterly = health_check.vat_for_range(
        make_company(vat_filing_period="quarter"), entries, start, end
    )
    assert quarterly["total"] == pytest.approx(0.0)
    assert len(quarterly["units"]) == 1

    exactly = [income(100000, 5, month=7)]
    month_only = health_check.vat_for_range(
        make_company(vat_filing_period="month"),
        exactly,
        DateOnly(2026, 7, 1),
        DateOnly(2026, 7, 31),
    )
    assert month_only["total"] == pytest.approx(1060.0)


def test_vat_for_range_general_taxpayer_unaffected():
    general = make_company(taxpayer_type="general", vat_filing_period="quarter")
    entry_income = SimpleNamespace(
        direction="income",
        date=DateOnly(2026, 7, 5),
        amount=Decimal("120000"),
        tax_amount=Decimal("15600"),
        total=Decimal("135600"),
        category="产品收入",
        source="invoice",
        invoice_number=None,
        needs_review=False,
    )
    entry_expense = SimpleNamespace(
        direction="expense",
        date=DateOnly(2026, 7, 6),
        amount=Decimal("10000"),
        tax_amount=Decimal("1300"),
        total=Decimal("11300"),
        category="办公用品",
        source="invoice",
        invoice_number=None,
        needs_review=False,
    )
    result = health_check.vat_for_range(
        general,
        [entry_income, entry_expense],
        DateOnly(2026, 7, 1),
        DateOnly(2026, 7, 31),
    )
    assert result["vat"] == pytest.approx(14300.0)
    assert result["period"] == "month"


def test_ytd_vat_general_taxpayer_keeps_earlier_tax():
    """D21-R1：前期应纳增值税不被后期留抵冲掉（虚构杭州市区一般纳税人）。"""
    general = make_company(taxpayer_type="general")
    entries = [
        income(100000, 15, month=1, tax_amount="13000"),
        expense(200000, 10, month=4, tax_amount="26000"),
    ]
    today = DateOnly(2026, 6, 30)
    assert health_check._ytd_vat_and_surcharges(
        general, entries, today
    ) == pytest.approx(13780.0)

    estimate = health_check.estimate_current_taxes(general, entries, today)
    assert estimate["year_to_date"]["vat_and_surcharges"] == pytest.approx(13780.0)
    assert estimate["year_to_date"]["total"] == pytest.approx(13780.0)


def test_ytd_vat_general_taxpayer_accumulates_month_by_month():
    """一般纳税人按月申报：同一季度内，后一个月的留抵也不冲前一个月的税额。"""
    general = make_company(taxpayer_type="general")
    entries = [
        income(100000, 15, month=1, tax_amount="13000"),
        expense(200000, 10, month=2, tax_amount="26000"),
    ]
    # 整季一次性净额抵扣为 0，按月逐段累加应为 13,780。
    quarter = health_check.vat_for_range(
        general, entries, DateOnly(2026, 1, 1), DateOnly(2026, 3, 31)
    )
    assert quarter["total"] == pytest.approx(0.0)
    assert health_check._ytd_vat_and_surcharges(
        general, entries, DateOnly(2026, 3, 31)
    ) == pytest.approx(13780.0)


def test_ytd_vat_small_scale_follows_judging_period():
    """小规模纳税人 YTD 仍按判定周期分段：按月只对 12 万那个月计税。"""
    entries = [
        income(120000, 5, month=7),
        income(80000, 5, month=8),
        income(50000, 5, month=9),
    ]
    today = DateOnly(2026, 9, 30)
    monthly = make_company(vat_filing_period="month")
    assert health_check._ytd_vat_and_surcharges(
        monthly, entries, today
    ) == pytest.approx(1272.0)
    quarterly = make_company(vat_filing_period="quarter")
    assert health_check._ytd_vat_and_surcharges(
        quarterly, entries, today
    ) == pytest.approx(0.0)


def test_check2_check3_period_for_monthly_and_quarterly():
    monthly = make_company(vat_filing_period="month")
    close = by_id(health_check.run_checks(monthly, [income(95000, 15)], TODAY))["check2"]
    assert close["numbers"]["period"] == "month"
    assert close["numbers"]["period_label"] == "本月"
    assert close["numbers"]["distance"] == pytest.approx(5000.0)
    assert "本月不含税销售额 95,000.00 元" in close["detail"]
    assert "10 万元" in close["detail"]
    action = health_check.build_deterministic_actions([close])[0]
    assert "本月销售额距起征点还有 5,000.00 元" in action
    assert "本季度" not in action

    over = by_id(health_check.run_checks(monthly, [income(100000, 15)], TODAY))["check3"]
    assert over["title"] == "本月销售额已达到增值税起征点"
    assert over["numbers"]["threshold"] == pytest.approx(100000.0)
    assert health_check.build_deterministic_actions([over])[0].startswith("本月已超过起征点")

    quarterly = make_company(vat_filing_period="quarter")
    for amount in (95000, 100000):
        findings = by_id(health_check.run_checks(quarterly, [income(amount, 15)], TODAY))
        assert "check2" not in findings and "check3" not in findings


def test_check11_wording_follows_period():
    monthly = by_id(health_check.run_checks(make_company(vat_filing_period="month"), [income(50000, 15)], TODAY))
    assert monthly["check11_vat_exempt"]["title"] == "本月可免征增值税"
    assert "本月不含税销售额 50,000.00 元" in monthly["check11_vat_exempt"]["detail"]
    assert (
        health_check.build_deterministic_actions([monthly["check11_vat_exempt"]])[0]
        == "本月未达增值税起征点，可免征增值税（估算）。"
    )

    quarterly = by_id(health_check.run_checks(make_company(), [income(50000, 15)], TODAY))
    assert quarterly["check11_vat_exempt"]["title"] == "本季度可免征增值税"


def test_estimate_current_taxes_labels_follow_period():
    monthly = make_company(vat_filing_period="month")
    monthly_est = health_check.estimate_current_taxes(monthly, [income(120000, 15)], TODAY)
    assert monthly_est["vat_total"]["period_label"] == "本月"
    assert monthly_est["vat_total"]["amount"] == pytest.approx(1272.0)
    assert monthly_est["total"]["period_label"].startswith("本月增值税及附加")
    assert monthly_est["details"]["vat_period_label"] == "本月"

    quarterly = make_company(vat_filing_period="quarter")
    quarterly_est = health_check.estimate_current_taxes(quarterly, [income(120000, 15)], TODAY)
    assert quarterly_est["vat_total"]["period_label"] == "本季度"
    assert quarterly_est["vat_total"]["amount"] == pytest.approx(0.0)


def test_report_quarter_burden_sums_months_for_monthly_filer():
    entries = [
        income(120000, 5, month=7),
        income(80000, 5, month=8),
        income(50000, 5, month=9),
    ]
    start, end = DateOnly(2026, 7, 1), DateOnly(2026, 9, 30)
    monthly = health_check.estimate_quarter_tax(
        make_company(vat_filing_period="month"), entries, start, end
    )
    quarterly = health_check.estimate_quarter_tax(
        make_company(vat_filing_period="quarter"), entries, start, end
    )
    assert monthly["vat_and_surcharges"] == pytest.approx(1272.0)
    assert quarterly["vat_and_surcharges"] == pytest.approx(0.0)


def test_calendar_monthly_small_scale_has_vat_every_month():
    monthly = make_company(id=901, vat_filing_period="month")
    october = {item["key"]: item for item in filing.calendar_items(monthly, 2026, 10, today=TODAY)}
    assert {"vat:2026-09", "eit_prepay:2026Q3", "iit_withhold:2026-09"} <= set(october)
    vat = october["vat:2026-09"]
    assert vat["kind"] == "monthly"
    assert vat["period_label"] == "2026年9月"
    assert vat["due_date"] == DateOnly(2026, 10, 26)
    assert vat["estimate"] == "该月免征"

    november = {
        item["key"]: item
        for item in filing.calendar_items(monthly, 2026, 11, today=DateOnly(2026, 11, 1))
    }
    assert "vat:2026-10" in november
    assert "eit_prepay:2026Q4" not in november


def test_calendar_quarterly_small_scale_unchanged():
    quarterly = make_company(id=902, vat_filing_period="quarter")
    october = {item["key"] for item in filing.calendar_items(quarterly, 2026, 10, today=TODAY)}
    assert "vat:2026Q3" in october
    assert "vat:2026-09" not in october
    november = {item["key"] for item in filing.calendar_items(quarterly, 2026, 11, today=TODAY)}
    assert not any(key.startswith("vat:") for key in november)


def test_filed_monthly_items_and_check1():
    monthly = make_company(id=903, vat_filing_period="month")
    assert {
        item["key"] for item in filing.upcoming_items(monthly, TODAY, 30)
    } >= {"vat:2026-09", "iit_withhold:2026-09", "eit_prepay:2026Q3"}

    # 逾期：10-27 时 9 月（10-26 截止）尚未申报的小规模按月企业
    overdue = filing.overdue_items(monthly, DateOnly(2026, 10, 27))
    assert any(item["key"] == "vat:2026-09" for item in overdue)

    for key in ("vat:2026-09", "iit_withhold:2026-09", "eit_prepay:2026Q3"):
        filing.mark_filed(monthly, key)

    upcoming = {item["key"] for item in filing.upcoming_items(monthly, TODAY, 30)}
    assert "vat:2026-09" not in upcoming
    assert "vat:2026-10" in upcoming
    assert "check1" not in by_id(health_check.run_checks(monthly, [], TODAY))


def test_ics_contains_monthly_vat_for_small_scale():
    monthly = make_company(id=904, vat_filing_period="month")
    text = filing.build_ics(monthly, TODAY, months=2)
    assert "UID:vat:2026-09@xiaoqiyoushu" in text
    assert "UID:vat:2026-10@xiaoqiyoushu" in text


def test_company_api_vat_filing_period(client):
    headers = register_without_company(client, "vat_period_api")
    saved = client.put(
        "/api/company", json=company_payload(vat_filing_period="month"), headers=headers
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["vat_filing_period"] == "month"
    assert client.get("/api/company", headers=headers).json()["vat_filing_period"] == "month"
    assert client.get("/api/me", headers=headers).json()["company"]["vat_filing_period"] == "month"

    invalid = client.put(
        "/api/company", json=company_payload(vat_filing_period="monthly"), headers=headers
    )
    assert invalid.status_code == 422
    assert "增值税申报周期" in invalid.json()["detail"]

    default = client.put(
        "/api/company", json=company_payload(vat_filing_period="quarter"), headers=headers
    )
    assert default.status_code == 200
    assert default.json()["vat_filing_period"] == "quarter"


def test_prompt_includes_vat_filing_period():
    monthly = make_company(vat_filing_period="month")
    assert "增值税申报周期：按月" in prompts._format_company(monthly)
    general = make_company(taxpayer_type="general", vat_filing_period="quarter")
    assert "增值税申报周期：按月" in prompts._format_company(general)
