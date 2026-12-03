"""D10 申报日历测试：calendar_items / 年度项 / 已申报 / ICS / 估算复用 / 公司隔离。"""

from __future__ import annotations

import calendar
import importlib.util
from datetime import date as DateOnly
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from app.services.legal import LEGAL_VERSION
from app.db import engine
from app.models import Company, FilingRecord, LedgerEntry, User
from app.services import filing, health_check

BACKEND_DIR = Path(__file__).resolve().parent.parent
PASSWORD = "password123"
TODAY = DateOnly(2026, 10, 18)

# JSON 中 2026 年各申报截止日（knowledge/data/filing_deadlines.json）
EXPECTED_DEADLINE_DAYS = {
    1: 20,
    2: 24,
    3: 16,
    4: 20,
    5: 22,
    6: 15,
    7: 15,
    8: 17,
    9: 15,
    10: 26,
    11: 16,
    12: 15,
}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def make_company(**overrides) -> SimpleNamespace:
    values = {
        "id": 0,
        "user_id": 0,
        "name": "杭州测试申报有限公司",
        "short_name": "测试申报",
        "taxpayer_type": "small",
        "industry": "批发零售",
        "region": "浙江省杭州市",
        "tax_id": "91330100MA2DEMO123",
        "entity_type": "company",
        "employee_count": 12,
        "total_assets": Decimal("800000.00"),
        # 测试默认：入驻日期足够早（2025-01-01），避免依赖真实运行日期
        "created_at": datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def set_company_created_at(username: str, created_at: datetime) -> None:
    """把测试公司的入驻时间固定到指定时刻（D10-fix2：逾期门槛依赖 created_at）。"""
    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == username)).first()
        assert user is not None, username
        company = session.exec(select(Company).where(Company.user_id == user.id)).first()
        assert company is not None, username
        company.created_at = created_at
        session.add(company)
        session.commit()


def register_company(client, username: str, **overrides) -> dict[str, str]:
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    payload = {
        "name": "测试申报有限公司",
        "short_name": "测试申报",
        "taxpayer_type": "small",
        "industry": "批发零售",
        "region": "浙江省杭州市",
        "tax_id": "91330100MA2DEMO123",
        "entity_type": "company",
        "employee_count": 12,
        "total_assets": 800000,
    }
    payload.update(overrides)
    saved = client.put("/api/company", json=payload, headers=headers)
    assert saved.status_code == 200, saved.text
    # 固定入驻日期，避免测试结果随真实运行日期变化（入驻前历史申报不算逾期）
    set_company_created_at(username, datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc))
    return headers


def register_without_company(client, username: str) -> dict[str, str]:
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def load_company_model(username: str) -> Company:
    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == username)).first()
        assert user is not None
        company = session.exec(select(Company).where(Company.user_id == user.id)).first()
        assert company is not None
        session.expunge(company)
        return company


def load_entries(company_id: int) -> list[LedgerEntry]:
    with Session(engine) as session:
        entries = health_check.list_company_entries(session, company_id)
        for entry in entries:
            session.expunge(entry)
        return entries


def load_seed_module():
    path = BACKEND_DIR / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_for_filing_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def seed_demo(client, today: DateOnly = TODAY) -> tuple[Company, list[LedgerEntry]]:
    seed = load_seed_module()
    seed.seed_demo("demo-pass-123", today=today)
    company = load_company_model("demo")
    return company, load_entries(int(company.id))


def login(client, username: str = "demo", password: str = "demo-pass-123") -> dict[str, str]:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def items_by_key(items) -> dict[str, dict]:
    return {item["key"]: item for item in items}


# ---------------------------------------------------------------------------
# calendar_items：月度事项 / 税种 / kind / key
# ---------------------------------------------------------------------------


def test_calendar_items_october_2026_small_scale():
    company = make_company()
    items = filing.calendar_items(company, 2026, 10, today=TODAY)
    by_key = items_by_key(items)

    assert set(by_key) == {
        "vat:2026Q3",
        "eit_prepay:2026Q3",
        "iit_withhold:2026-09",
    }
    for item in items:
        assert item["due_date"] == DateOnly(2026, 10, 26)
        assert item["days_left"] == 8
        assert item["policy_id"] == "filing-calendar-2026"
        assert item["filed"] is False
        assert item["filed_at"] is None
    assert by_key["vat:2026Q3"]["period_label"] == "2026年第3季度"
    assert by_key["vat:2026Q3"]["kind"] == "quarterly"
    assert by_key["eit_prepay:2026Q3"]["kind"] == "quarterly"
    assert by_key["iit_withhold:2026-09"]["kind"] == "monthly"
    assert by_key["iit_withhold:2026-09"]["period_label"] == "2026年9月"


def test_calendar_items_general_taxpayer_vat_is_monthly():
    company = make_company(taxpayer_type="general")
    by_key = items_by_key(filing.calendar_items(company, 2026, 10, today=TODAY))

    assert "vat:2026-09" in by_key
    assert "vat:2026Q3" not in by_key
    assert by_key["vat:2026-09"]["kind"] == "monthly"
    assert by_key["vat:2026-09"]["due_date"] == DateOnly(2026, 10, 26)


def test_calendar_items_full_year_2026_dates_match_json():
    company = make_company()
    for month, day in EXPECTED_DEADLINE_DAYS.items():
        items = filing.calendar_items(
            company, 2026, month, today=DateOnly(2026, month, 1)
        )
        periodic = [item for item in items if item["kind"] != "annual"]
        assert periodic, month
        expected = DateOnly(2026, month, day)
        assert all(item["due_date"] == expected for item in periodic), month


def test_calendar_items_uncovered_year_returns_none_and_note():
    company = make_company()
    items = filing.calendar_items(company, 2027, 3, today=DateOnly(2027, 3, 10))
    assert items
    periodic = [item for item in items if item["kind"] != "annual"]
    assert periodic
    for item in periodic:
        assert item["due_date"] is None
        assert item["days_left"] is None
        assert "2027 年申报期限待税务总局公布" in item["note"]
        assert "15 日" in item["note"]
    month_note = filing.calendar_month_note(2027)
    assert month_note is not None
    assert "2027 年申报期限待税务总局公布" in month_note
    assert "15 日" in month_note
    assert filing.calendar_month_note(2026) is None


# ---------------------------------------------------------------------------
# 年度汇算项
# ---------------------------------------------------------------------------


def test_annual_company_settlement_due_may_31():
    company = make_company(entity_type="company")
    by_key = items_by_key(filing.calendar_items(company, 2026, 5, today=TODAY))
    assert "eit_annual:2025" in by_key
    annual = by_key["eit_annual:2025"]
    assert annual["kind"] == "annual"
    assert annual["due_date"] == DateOnly(2026, 5, 31)
    assert annual["period_label"] == "2025年度"
    assert "如遇节假日以税务机关公告为准" in annual["note"]
    assert "iit_annual:2025" not in by_key


def test_annual_individual_business_settlement_due_march_31():
    company = make_company(entity_type="individual_business")
    by_key = items_by_key(filing.calendar_items(company, 2026, 3, today=TODAY))
    assert "iit_annual:2025" in by_key
    annual = by_key["iit_annual:2025"]
    assert annual["due_date"] == DateOnly(2026, 3, 31)
    assert annual["kind"] == "annual"
    # 个体户不申报企业所得税预缴
    may_keys = set(items_by_key(filing.calendar_items(company, 2026, 5)))
    assert "eit_prepay:2026Q2" not in may_keys
    assert "eit_annual:2025" not in may_keys


# ---------------------------------------------------------------------------
# key 校验
# ---------------------------------------------------------------------------


def test_key_applies_validates_company_type_and_key_format():
    company = make_company()
    assert filing.key_applies(company, "vat:2026Q3", TODAY)
    assert filing.key_applies(company, "eit_prepay:2026Q3", TODAY)
    assert not filing.key_applies(company, "vat:2026-09", TODAY)  # 小规模无月度 VAT
    assert filing.key_applies(company, "eit_annual:2025", TODAY)  # 公司年度汇算（5 月）
    assert not filing.key_applies(company, "iit_annual:2025", TODAY)  # 公司无经营所得汇算
    assert not filing.key_applies(company, "bogus:key", TODAY)
    assert not filing.key_applies(company, "vat:2026Q5", TODAY)

    individual = make_company(entity_type="individual_business")
    assert filing.key_applies(individual, "iit_annual:2025", TODAY)
    assert not filing.key_applies(individual, "eit_prepay:2026Q3", TODAY)


# ---------------------------------------------------------------------------
# 已申报：API 流程 / next_deadlines / 撤销
# ---------------------------------------------------------------------------


def test_mark_filed_api_flow_and_upcoming(client, monkeypatch):
    # 固定「今天」：断言依赖 2026 年 10 月的申报节点
    monkeypatch.setattr("app.routers.filing._today", lambda: TODAY)
    headers = register_company(client, "filing_flow")

    calendar_resp = client.get("/api/filing/calendar?year=2026&month=10", headers=headers)
    assert calendar_resp.status_code == 200, calendar_resp.text
    body = calendar_resp.json()
    assert body["year"] == 2026 and body["month"] == 10
    assert len(body["items"]) == 3
    assert body["month_note"] is None

    marked = client.post(
        "/api/filing/vat:2026Q3/filed", json={"note": "已申报"}, headers=headers
    )
    assert marked.status_code == 200, marked.text
    marked_body = marked.json()
    assert marked_body["key"] == "vat:2026Q3"
    assert marked_body["filed"] is True
    assert marked_body["filed_at"]
    assert marked_body["note"] == "已申报"

    refreshed = items_by_key(
        client.get("/api/filing/calendar?year=2026&month=10", headers=headers).json()["items"]
    )
    assert refreshed["vat:2026Q3"]["filed"] is True
    assert refreshed["vat:2026Q3"]["filed_at"]

    upcoming = client.get("/api/filing/upcoming?days=30", headers=headers)
    assert upcoming.status_code == 200
    upcoming_keys = {item["key"] for item in upcoming.json()["items"]}
    assert "vat:2026Q3" not in upcoming_keys
    assert {"eit_prepay:2026Q3", "iit_withhold:2026-09"} <= upcoming_keys

    removed = client.delete("/api/filing/vat:2026Q3/filed", headers=headers)
    assert removed.status_code == 200
    assert removed.json() == {"key": "vat:2026Q3", "filed": False}
    restored = {item["key"] for item in client.get("/api/filing/upcoming?days=30", headers=headers).json()["items"]}
    assert "vat:2026Q3" in restored

    assert client.delete("/api/filing/vat:2026Q3/filed", headers=headers).status_code == 404
    assert client.post("/api/filing/bogus:key/filed", json={}, headers=headers).status_code == 404


def test_cross_company_key_not_applicable_returns_404(client):
    register_company(client, "filing_small", taxpayer_type="small")
    general_headers = register_company(client, "filing_general", taxpayer_type="general")

    # 一般纳税人没有季度 VAT 事项 -> 404
    response = client.post("/api/filing/vat:2026Q3/filed", json={}, headers=general_headers)
    assert response.status_code == 404
    assert response.json()["detail"] == "申报事项不存在"


def test_next_deadlines_skips_filed_items(client):
    headers = register_company(client, "filing_next")
    company = load_company_model("filing_next")

    base = filing.next_deadlines(company, TODAY)
    assert len(base) == 3
    assert set(base[0]) == {"tax_name", "period_label", "due_date", "days_left", "note"}

    before = filing.upcoming_items(company, TODAY, days=30)
    assert {item["key"] for item in before} == {
        "vat:2026Q3",
        "eit_prepay:2026Q3",
        "iit_withhold:2026-09",
    }

    client.post("/api/filing/eit_prepay:2026Q3/filed", json={}, headers=headers)
    after = {item["key"] for item in filing.upcoming_items(company, TODAY, days=30)}
    assert "eit_prepay:2026Q3" not in after
    assert {"vat:2026Q3", "iit_withhold:2026-09"} <= after
    # 已申报后 EIT walk-forward 到下一期（2027 年 1 月数据未覆盖 -> note 项）
    assert "eit_prepay:2026Q4" in after

    client.delete("/api/filing/eit_prepay:2026Q3/filed", headers=headers)
    restored = {item["key"] for item in filing.upcoming_items(company, TODAY, days=30)}
    assert "eit_prepay:2026Q3" in restored
    assert "eit_prepay:2026Q4" not in restored


# ---------------------------------------------------------------------------
# 体检 check 1：三件全部已申报后不再告警
# ---------------------------------------------------------------------------


def test_health_check1_skips_filed_items(client):
    seed = load_seed_module()
    seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 20))
    company = load_company_model("demo")
    entries = load_entries(int(company.id))
    headers = login(client)

    before = health_check.evaluate_company(company, entries, DateOnly(2026, 10, 20))
    assert before["score"] == 73
    before_findings = {finding["id"]: finding for finding in before["findings"]}
    assert before_findings["check1"]["severity"] == "medium"

    for key in ("vat:2026Q3", "eit_prepay:2026Q3", "iit_withhold:2026-09"):
        response = client.post(f"/api/filing/{key}/filed", json={}, headers=headers)
        assert response.status_code == 200, response.text

    after = health_check.evaluate_company(company, entries, DateOnly(2026, 10, 20))
    assert after["score"] == 81
    assert after["grade"] == "B"
    after_findings = {finding["id"]: finding for finding in after["findings"]}
    assert "check1" not in after_findings


# ---------------------------------------------------------------------------
# ICS
# ---------------------------------------------------------------------------


def test_ics_structure_and_one_event_per_unfiled_item(client, monkeypatch):
    # 固定「今天」：断言依赖 2026 年 10 月的申报节点
    monkeypatch.setattr("app.routers.filing._today", lambda: TODAY)
    headers = register_company(client, "filing_ics")
    company = load_company_model("filing_ics")

    response = client.get("/api/filing/ics?months=2", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/calendar")
    assert response.headers["content-disposition"].endswith(
        'filename="xiaoqiyoushu-filing.ics"'
    )
    text = response.text

    assert text.startswith("BEGIN:VCALENDAR\r\n")
    assert text.rstrip().endswith("END:VCALENDAR")
    assert "VERSION:2.0" in text

    today = TODAY
    expected_items = []
    seen = set()
    for month in (today.month, today.month % 12 + 1):
        year = today.year + (1 if today.month == 12 and month == 1 else 0)
        for item in filing.calendar_items(company, year, month, today=today):
            if item["filed"] or item["due_date"] is None or item["key"] in seen:
                continue
            seen.add(item["key"])
            expected_items.append(item)
    assert text.count("BEGIN:VEVENT") == len(expected_items) == text.count("END:VEVENT")
    assert text.count("BEGIN:VALARM") == len(expected_items)
    assert "TRIGGER:-P3D" in text
    assert "DTSTART;VALUE=DATE:20261026" in text
    assert "UID:vat:2026Q3@xiaoqiyoushu" in text

    # 已申报项从 .ics 中移除
    client.post("/api/filing/vat:2026Q3/filed", json={}, headers=headers)
    after = client.get("/api/filing/ics?months=2", headers=headers).text
    assert "UID:vat:2026Q3@xiaoqiyoushu" not in after
    assert after.count("BEGIN:VEVENT") == len(expected_items) - 1


def test_ics_escapes_commas_semicolons_and_newlines():
    assert filing.escape_ics_text("a,b;c\nd") == "a\\,b\\;c\\nd"
    assert filing.escape_ics_text("申报;估算") == "申报\\;估算"
    # 换行转义为 \n 字面量
    assert filing.escape_ics_text("第一行\n第二行") == "第一行\\n第二行"


# ---------------------------------------------------------------------------
# 估算：复用 health_check 口径 + 所申报期间
# ---------------------------------------------------------------------------


def test_demo_october_estimates_use_period_data(client):
    company, entries = seed_demo(client)
    by_key = items_by_key(filing.calendar_items(company, 2026, 10, today=TODAY))

    assert by_key["vat:2026Q3"]["estimate"] == "该季度免征"
    assert by_key["iit_withhold:2026-09"]["estimate"] == "按实际工资申报"
    assert by_key["eit_prepay:2026Q3"]["estimate"].startswith("1–9月累计，估算 ¥")

    # 独立按 seed 行手算 1–9 月企业所得税预缴
    jan_sep = [entry for entry in entries if entry.date <= DateOnly(2026, 9, 30)]
    income = sum(Decimal(str(entry.amount)) for entry in jan_sep if entry.direction == "income")
    expense = sum(Decimal(str(entry.amount)) for entry in jan_sep if entry.direction == "expense")
    entertainment = sum(
        Decimal(str(entry.amount))
        for entry in jan_sep
        if entry.direction == "expense" and entry.category == "业务招待"
    )
    deduction = min(entertainment * Decimal("0.6"), income * Decimal("0.005"))
    adjustment = entertainment - deduction
    taxable = income - expense + adjustment
    expected_tax = taxable * Decimal("0.05")
    assert expected_tax == Decimal("3387.50")
    assert by_key["eit_prepay:2026Q3"]["estimate"] == "1–9月累计，估算 ¥3,387.50"


def test_adding_october_entry_changes_ytd_but_not_q3_prepay(client):
    company, entries = seed_demo(client)
    before_ytd = health_check.estimate_current_taxes(company, entries, TODAY)
    before_prepay = items_by_key(
        filing.calendar_items(company, 2026, 10, today=TODAY)
    )["eit_prepay:2026Q3"]["estimate"]
    assert before_ytd["income_tax"]["amount"] == pytest.approx(11817.5)

    extra = LedgerEntry(
        company_id=int(company.id),
        direction="expense",
        date=DateOnly(2026, 10, 16),
        amount=Decimal("1000.00"),
        category="其他",
        source="manual",
    )
    with Session(engine) as session:
        session.add(extra)
        session.commit()
        session.refresh(extra)

    new_entries = load_entries(int(company.id))
    after_ytd = health_check.estimate_current_taxes(company, new_entries, TODAY)
    after_prepay = items_by_key(
        filing.calendar_items(company, 2026, 10, today=TODAY)
    )["eit_prepay:2026Q3"]["estimate"]

    # 10 月账目影响 YTD 所得税估算（减少 1000 × 5% = 50）
    assert after_ytd["income_tax"]["amount"] == pytest.approx(11767.5)
    assert after_ytd["income_tax"]["amount"] < before_ytd["income_tax"]["amount"]
    # 但 10-26 申报的是 Q3，估算只取 1–9 月数据，不受 10 月账目影响
    assert after_prepay == before_prepay == "1–9月累计，估算 ¥3,387.50"


# ---------------------------------------------------------------------------
# 鉴权 / 公司校验
# ---------------------------------------------------------------------------


def test_calendar_endpoints_require_login_and_company(client):
    for method, path in (
        ("get", "/api/filing/calendar"),
        ("get", "/api/filing/upcoming"),
        ("get", "/api/filing/ics"),
        ("post", "/api/filing/vat:2026Q3/filed"),
        ("delete", "/api/filing/vat:2026Q3/filed"),
    ):
        assert getattr(client, method)(path).status_code == 401, path

    headers = register_without_company(client, "filing_no_company")
    for method, path in (
        ("get", "/api/filing/calendar"),
        ("get", "/api/filing/upcoming"),
        ("get", "/api/filing/ics"),
        ("post", "/api/filing/vat:2026Q3/filed"),
        ("delete", "/api/filing/vat:2026Q3/filed"),
    ):
        response = getattr(client, method)(path, headers=headers)
        assert response.status_code == 400, (path, response.text)


def test_calendar_rejects_invalid_month(client):
    headers = register_company(client, "filing_bad_month")
    assert client.get("/api/filing/calendar?month=13", headers=headers).status_code == 422
    assert client.get("/api/filing/calendar?month=0", headers=headers).status_code == 422


# ---------------------------------------------------------------------------
# D10-fix1 FIX-2：已申报后 walk-forward（跳过已申报到下一期）
# ---------------------------------------------------------------------------


def _findings_by_id(findings) -> dict[str, dict]:
    return {finding["id"]: finding for finding in findings}


def test_walk_forward_after_all_filed(client):
    headers = register_company(client, "filing_walk")
    company = load_company_model("filing_walk")
    today = DateOnly(2026, 10, 20)
    for key in ("vat:2026Q3", "eit_prepay:2026Q3", "iit_withhold:2026-09"):
        response = client.post(f"/api/filing/{key}/filed", json={}, headers=headers)
        assert response.status_code == 200, response.text

    upcoming = {item["key"]: item for item in filing.upcoming_items(company, today, 30)}
    assert "iit_withhold:2026-09" not in upcoming
    assert "iit_withhold:2026-10" in upcoming
    payroll = upcoming["iit_withhold:2026-10"]
    assert payroll["due_date"] == DateOnly(2026, 11, 16)
    assert payroll["days_left"] == (DateOnly(2026, 11, 16) - today).days
    assert payroll["kind"] == "monthly"

    base = filing.next_deadlines(company, today)
    by_tax = {item["tax_name"]: item for item in base}
    assert by_tax["工资薪金个税代扣"]["due_date"] == DateOnly(2026, 11, 16)
    # VAT / EIT 走到 Q4（2027 年 1 月数据未覆盖 -> due_date=None + note）
    none_items = [item for item in base if item["due_date"] is None]
    assert {item["tax_name"] for item in none_items} == {
        "增值税及附加税费",
        "企业所得税预缴",
    }
    assert all(item["period_label"] is None for item in none_items)
    assert all("2027" in item["note"] or "更新申报日历" in item["note"] for item in none_items)

    raw_items = {item["key"]: item for item in filing._next_deadline_items(company, today)}
    assert "vat:2026Q4" in raw_items
    assert raw_items["vat:2026Q4"]["due_date"] is None
    assert raw_items["vat:2026Q4"]["kind"] == "quarterly"
    assert "eit_prepay:2026Q4" in raw_items


# ---------------------------------------------------------------------------
# D10-fix1 FIX-3：年度汇算进入提醒 / check1
# ---------------------------------------------------------------------------


def test_annual_settlement_in_reminders_and_check1(client):
    headers = register_company(client, "filing_annual")
    company = load_company_model("filing_annual")

    today = DateOnly(2026, 5, 10)
    upcoming = {item["key"]: item for item in filing.upcoming_items(company, today, 30)}
    assert "eit_annual:2025" in upcoming
    annual = upcoming["eit_annual:2025"]
    assert annual["due_date"] == DateOnly(2026, 5, 31)
    assert annual["days_left"] == 21
    assert annual["kind"] == "annual"
    assert "节假日" in annual["note"]

    # 05-26：公司 2025-01-01 入驻，已有逾期申报 -> check1 逾期优先 high，
    # 同时 detail 提及 05-31 年度汇算临近项（D10-fix3 FIX-1）
    day_before = DateOnly(2026, 5, 26)
    findings = _findings_by_id(health_check.run_checks(company, [], day_before))
    assert "check1" in findings
    assert findings["check1"]["severity"] == "high"
    assert findings["check1"]["title"] == "有申报已逾期"
    assert "企业所得税汇算清缴" in findings["check1"]["detail"]

    # 标记已申报 -> 年度项从提醒中消失
    response = client.post(
        "/api/filing/eit_annual:2025/filed", json={}, headers=headers
    )
    assert response.status_code == 200, response.text
    after = {item["key"] for item in filing.upcoming_items(company, day_before, 30)}
    assert "eit_annual:2025" not in after


# ---------------------------------------------------------------------------
# D10-fix1 FIX-4：逾期提醒
# ---------------------------------------------------------------------------


def test_overdue_reminders_and_check1(client):
    headers = register_company(client, "filing_overdue")
    company = load_company_model("filing_overdue")
    today = DateOnly(2026, 10, 27)

    upcoming = filing.upcoming_items(company, today, 30)
    overdue = [item for item in upcoming if item["overdue"]]
    assert len(overdue) == 3
    assert {item["key"] for item in overdue} == {
        "vat:2026Q3",
        "eit_prepay:2026Q3",
        "iit_withhold:2026-09",
    }
    assert all(item["days_left"] == -1 for item in overdue)
    assert all(item["due_date"] == DateOnly(2026, 10, 26) for item in overdue)

    findings = _findings_by_id(health_check.run_checks(company, [], today))
    check1 = findings["check1"]
    assert check1["title"] == "有申报已逾期"
    assert check1["severity"] == "high"
    assert check1["numbers"]["count"] == 3

    for key in ("vat:2026Q3", "eit_prepay:2026Q3", "iit_withhold:2026-09"):
        response = client.post(f"/api/filing/{key}/filed", json={}, headers=headers)
        assert response.status_code == 200, response.text

    after_upcoming = filing.upcoming_items(company, today, 30)
    assert not [item for item in after_upcoming if item["overdue"]]
    after_findings = _findings_by_id(health_check.run_checks(company, [], today))
    assert "check1" not in after_findings


# ---------------------------------------------------------------------------
# D10-fix1 FIX-5：ICS 75 octets 折行
# ---------------------------------------------------------------------------


def test_ics_lines_are_folded_to_75_octets(client):
    register_company(client, "filing_fold")
    company = load_company_model("filing_fold")

    text = filing.build_ics(company, DateOnly(2026, 10, 18), months=2)
    raw_lines = text.split("\r\n")
    assert all(len(line.encode("utf-8")) <= 75 for line in raw_lines)
    assert text.endswith("\r\n")
    assert text.count("BEGIN:VEVENT") == text.count("END:VEVENT")

    # 去折行后应还原完整文本（逻辑行）
    unfolded = text.replace("\r\n ", "")
    logical_lines = unfolded.split("\r\n")
    assert any(
        line.startswith("DESCRIPTION:")
        and "申报期间：2026年第3季度" in line
        and "如遇节假日以税务机关公告为准" in line
        for line in logical_lines
    )
    assert any(line.startswith("UID:vat:2026Q3@xiaoqiyoushu") for line in logical_lines)


def test_fold_ics_line_property():
    long_line = (
        "DESCRIPTION:"
        + "申报期间：2026年第3季度；估算：该季度免征；如遇节假日以税务机关公告为准"
        + "；备注：请以税务机关公告为准，如有疑问请咨询主管税务机关。"
    )
    folded = filing.fold_ics_line(long_line)
    parts = folded.split("\r\n")
    assert len(parts) > 1
    assert all(len(part.encode("utf-8")) <= 75 for part in parts)
    assert all(part.startswith(" ") for part in parts[1:])
    # 去掉续行标记后与原文完全一致
    assert "".join([parts[0]] + [part[1:] for part in parts[1:]]) == long_line


# ---------------------------------------------------------------------------
# D10-fix2 FIX-2：逾期仅限入驻后 + 日历中性态 + seed 入驻日期
# ---------------------------------------------------------------------------

_FIX2_PRE_CREATION_KEYS = {"vat:2026Q3", "eit_prepay:2026Q3", "iit_withhold:2026-09"}


def test_company_created_date_semantics():
    assert filing.company_created_date(
        SimpleNamespace(created_at=datetime(2026, 10, 1, 9, 0))
    ) == DateOnly(2026, 10, 1)
    assert filing.company_created_date(SimpleNamespace()) == DateOnly.max
    assert filing.company_created_date(SimpleNamespace(created_at=None)) == DateOnly.max
    # aware UTC 时间按本地日期换算；naive 时间按本地墙钟日期
    aware = datetime(2026, 9, 30, 20, 0, tzinfo=timezone.utc)
    assert filing.company_created_date(SimpleNamespace(created_at=aware)) == aware.astimezone().date()


def test_company_created_oct_1_has_no_overdue_on_oct_18(client):
    register_company(client, "fix2_created_early")
    set_company_created_at(
        "fix2_created_early", datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
    )
    company = load_company_model("fix2_created_early")

    assert filing.overdue_items(company, DateOnly(2026, 10, 18)) == []
    # 10-26 的未来项正常提醒（不再是逾期）
    upcoming = filing.upcoming_items(company, DateOnly(2026, 10, 18), 30)
    assert _FIX2_PRE_CREATION_KEYS <= {item["key"] for item in upcoming}
    assert all(item["overdue"] is False for item in upcoming)
    assert filing.next_deadlines(company, DateOnly(2026, 10, 18))

    # 10-27：三条 Q3 申报逾期
    overdue = filing.overdue_items(company, DateOnly(2026, 10, 27))
    assert {item["key"] for item in overdue} == _FIX2_PRE_CREATION_KEYS
    assert all(item["overdue"] is True for item in overdue)


def test_company_created_oct_27_has_no_overdue_on_oct_28(client):
    register_company(client, "fix2_created_late")
    set_company_created_at(
        "fix2_created_late", datetime(2026, 10, 27, 9, 0, tzinfo=timezone.utc)
    )
    company = load_company_model("fix2_created_late")

    assert filing.overdue_items(company, DateOnly(2026, 10, 28)) == []
    upcoming = filing.upcoming_items(company, DateOnly(2026, 10, 28), 60)
    upcoming_keys = {item["key"] for item in upcoming}
    assert all(item["overdue"] is False for item in upcoming)
    # 入驻前的未申报项不进入 upcoming 提醒
    assert _FIX2_PRE_CREATION_KEYS.isdisjoint(upcoming_keys)
    # 入驻后的未来项正常（下月工资个税 11-16）
    assert "iit_withhold:2026-10" in upcoming_keys


def test_calendar_items_recorded_neutral_flag_and_mark_filed(client):
    headers = register_company(client, "fix2_recorded")
    set_company_created_at(
        "fix2_recorded", datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
    )
    company = load_company_model("fix2_recorded")
    today = DateOnly(2026, 10, 27)

    # 入驻后的申报期：recorded=True（红色「已逾期」语义仍然适用）
    october = items_by_key(filing.calendar_items(company, 2026, 10, today=today))
    assert october
    assert all(item["recorded"] is True for item in october.values())

    # 入驻前的年度汇算：未申报 -> recorded=False（前端灰色「未在本应用记录」）
    may = items_by_key(filing.calendar_items(company, 2026, 5, today=today))
    annual = may["eit_annual:2025"]
    assert annual["recorded"] is False
    assert annual["filed"] is False

    # 仍可标记已申报；已申报项 recorded 保持 True
    marked = client.post("/api/filing/eit_annual:2025/filed", json={}, headers=headers)
    assert marked.status_code == 200, marked.text
    annual_after = items_by_key(
        filing.calendar_items(company, 2026, 5, today=today)
    )["eit_annual:2025"]
    assert annual_after["filed"] is True
    assert annual_after["recorded"] is True

    # 撤销标记后回到中性态 False
    removed = client.delete("/api/filing/eit_annual:2025/filed", headers=headers)
    assert removed.status_code == 200
    annual_restored = items_by_key(
        filing.calendar_items(company, 2026, 5, today=today)
    )["eit_annual:2025"]
    assert annual_restored["filed"] is False
    assert annual_restored["recorded"] is False


def test_seed_demo_company_created_at_first_ledger_date(client):
    company, entries = seed_demo(client, today=DateOnly(2026, 10, 18))
    assert entries
    assert company.created_at is not None
    assert filing.company_created_date(company) == DateOnly(2026, 5, 10)
    # 首笔台账日期即入驻日期，避免 5 月误报 Q1 逾期
    first_entry_date = min(entry.date for entry in entries)
    assert first_entry_date == DateOnly(2026, 5, 10)


def test_seed_demo_overdue_behavior_by_reference_date(client):
    company, _ = seed_demo(client, today=DateOnly(2026, 10, 18))
    assert filing.overdue_items(company, DateOnly(2026, 10, 18)) == []
    assert filing.overdue_items(company, DateOnly(2026, 10, 20)) == []
    # 10-27 未申报：仍有 3 条逾期
    overdue = filing.overdue_items(company, DateOnly(2026, 10, 27))
    assert {item["key"] for item in overdue} == _FIX2_PRE_CREATION_KEYS


# ---------------------------------------------------------------------------
# D10-fix4 FIX-1 / FIX-2 / FIX-3：跨年政策、未公布月份规则、数据完整性
# ---------------------------------------------------------------------------


def _write_policy(tmp_path: Path, year: int) -> None:
    (tmp_path / f"filing-calendar-{year}.md").write_text(
        f"---\nid: filing-calendar-{year}\ntitle: 测试\n---\n",
        encoding="utf-8",
    )


def test_policy_id_falls_back_to_latest_existing_year(monkeypatch, tmp_path):
    _write_policy(tmp_path, 2026)
    monkeypatch.setattr(filing, "KNOWLEDGE_DIR", tmp_path)

    # 只有 2026 政策时，2027 的回退到最新已有年份
    assert filing.policy_id_for(2027) == "filing-calendar-2026"
    assert filing.policy_id_for(2026) == "filing-calendar-2026"

    company = make_company()
    items_2027 = filing.calendar_items(company, 2027, 1, today=DateOnly(2027, 1, 5))
    assert items_2027
    assert all(item["policy_id"] == "filing-calendar-2026" for item in items_2027)


def test_policy_id_uses_year_specific_file_when_present(monkeypatch, tmp_path):
    _write_policy(tmp_path, 2026)
    _write_policy(tmp_path, 2027)
    monkeypatch.setattr(filing, "KNOWLEDGE_DIR", tmp_path)

    assert filing.policy_id_for(2027) == "filing-calendar-2027"
    assert filing.policy_id_for(2026) == "filing-calendar-2026"

    company = make_company()
    items_2027 = filing.calendar_items(company, 2027, 1, today=DateOnly(2027, 1, 5))
    assert items_2027
    assert all(item["policy_id"] == "filing-calendar-2027" for item in items_2027)

    items_2026 = filing.calendar_items(company, 2026, 10, today=DateOnly(2026, 10, 18))
    assert items_2026
    assert all(item["policy_id"] == "filing-calendar-2026" for item in items_2026)


def test_policy_id_never_returns_missing_file(monkeypatch, tmp_path):
    monkeypatch.setattr(filing, "KNOWLEDGE_DIR", tmp_path)
    with pytest.raises(RuntimeError):
        filing.policy_id_for(2026)


def test_january_2027_unpublished_note_has_legal_rule():
    company = make_company()
    items = filing.calendar_items(company, 2027, 1, today=DateOnly(2027, 1, 5))
    assert items
    for item in items:
        assert item["due_date"] is None
        assert "待税务总局公布" in item["note"]
        assert "15 日" in item["note"]

    month_note = filing.calendar_month_note(2027)
    assert month_note is not None
    assert "待税务总局公布" in month_note and "15 日" in month_note

    upcoming = filing.upcoming_items(
        make_company(id=0, created_at=DateOnly(2026, 1, 1)),
        DateOnly(2027, 1, 5),
        30,
    )
    note_items = [item for item in upcoming if item["due_date"] is None]
    assert note_items
    assert all("15 日" in item["note"] for item in note_items)


def test_filing_deadlines_json_has_all_12_months_for_every_year():
    data = filing._load_deadline_data()
    deadlines = data.get("deadlines")
    assert isinstance(deadlines, dict) and deadlines
    for year, months in deadlines.items():
        assert set(months) == {str(month) for month in range(1, 13)}, year
        for month, raw in months.items():
            parsed = DateOnly.fromisoformat(raw)
            assert parsed.year == int(year)
            assert parsed.month == int(month)
