"""D8-B 体检/报告 API + 月度/申报 API + 种子脚本测试（mock LLM，不访问网络）。"""

from __future__ import annotations

import calendar
import importlib.util
from datetime import date as DateOnly
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlmodel import Session, select

from app.services.legal import LEGAL_VERSION
from app.db import engine
from app.models import Company, User
from app.services import filing, health_check, llm

PASSWORD = "password123"
BACKEND_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def register_company(
    client, username="report_user", taxpayer_type: str = "small"
) -> dict[str, str]:
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json={
            "name": "测试报表有限公司",
            "short_name": "报表测试",
            "taxpayer_type": taxpayer_type,
            "industry": "批发零售",
            "region": "浙江省杭州市",
            "tax_id": "91330100MA2REPORT1",
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def register_without_company(client, username="report_no_company") -> dict[str, str]:
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _shift_month(offset: int) -> tuple[int, int]:
    today = DateOnly.today()
    index = today.year * 12 + (today.month - 1) + offset
    return index // 12, index % 12 + 1


def first_of_month(offset: int = 0) -> DateOnly:
    year, month = _shift_month(offset)
    return DateOnly(year, month, 1)


def month_label(offset: int = 0) -> str:
    year, month = _shift_month(offset)
    return f"{year}-{month:02d}"


def add_entry(
    client,
    headers,
    *,
    direction: str = "expense",
    date: DateOnly | None = None,
    amount: float = 0,
    category: str = "办公用品",
    tax_rate: float = 0,
    tax_amount: float = 0,
    total: float | None = None,
    source: str = "manual",
    needs_review: bool = False,
    invoice_number: str | None = None,
) -> dict:
    payload = {
        "direction": direction,
        "date": (date or first_of_month()).isoformat(),
        "counterparty_name": "测试对手方",
        "item_summary": "测试摘要",
        "amount": amount,
        "tax_rate": tax_rate,
        "tax_amount": tax_amount,
        "total": amount + tax_amount if total is None else total,
        "category": category,
        "source": source,
        "invoice_number": invoice_number,
        "needs_review": needs_review,
        "review_notes": "字段待核对" if needs_review else "",
    }
    response = client.post("/api/ledger", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def mock_ai_reading(monkeypatch, text: str = "暂时没有要处理的事，请按时申报。"):
    captured: list[dict] = []

    async def fake_chat(messages, **kwargs):
        system = str(messages[0].get("content", "")) if messages else ""
        if health_check.JUDGE_SYSTEM_PROMPT in system:
            return '{"flagged": []}'
        captured.append({"messages": messages, "kwargs": kwargs})
        return '{"reading": "' + text + '", "actions": ["模型行动不再被采用"]}'

    monkeypatch.setattr(llm, "chat", fake_chat)
    return captured


def mock_filing(monkeypatch):
    # 截止日相对今天生成：/api/filing/upcoming 走 upcoming_items，过期项会被过滤掉。
    due = DateOnly.today() + timedelta(days=8)
    fake_items = [
        {
            "key": "vat:2026Q3",
            "tax_name": "增值税及附加税费",
            "period_label": "2026年第3季度",
            "due_date": due,
            "days_left": 8,
            "kind": "quarterly",
            "policy_id": f"filing-calendar-{due.year}",
            "note": "",
        }
    ]
    monkeypatch.setattr(
        filing, "_next_deadline_items", lambda company, today: list(fake_items)
    )
    monkeypatch.setattr(filing, "overdue_items", lambda company, today: [])
    return fake_items


# ---------------------------------------------------------------------------
# GET /api/report/monthly
# ---------------------------------------------------------------------------


def test_monthly_report_structure_and_totals(client):
    headers = register_company(client, "report_monthly")
    add_entry(
        client,
        headers,
        direction="income",
        date=first_of_month(),
        amount=1000,
        category="产品收入",
        source="invoice",
    )
    add_entry(
        client,
        headers,
        date=first_of_month(),
        amount=400,
        category="办公用品",
    )
    add_entry(
        client,
        headers,
        direction="income",
        date=first_of_month(-1),
        amount=500,
        category="产品收入",
        source="invoice",
    )

    response = client.get("/api/report/monthly?months=6", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()

    assert len(body["months"]) == 6
    assert body["months"][-1]["month"] == month_label(0)
    assert body["months"][-1]["income"] == pytest.approx(1000.0)
    assert body["months"][-1]["expense"] == pytest.approx(400.0)
    assert body["months"][-2]["month"] == month_label(-1)
    assert body["months"][-2]["income"] == pytest.approx(500.0)

    assert body["totals"]["income"] == pytest.approx(1500.0)
    assert body["totals"]["expense"] == pytest.approx(400.0)
    assert body["totals"]["profit"] == pytest.approx(1100.0)
    assert body["range"] == {"start": month_label(-5), "end": month_label(0)}

    latest_categories = body["expense_by_category"]["latest_month"]
    assert latest_categories[0]["category"] == "办公用品"
    assert latest_categories[0]["amount"] == pytest.approx(400.0)
    assert body["expense_by_category"]["range"]
    assert body["tax_burden"]
    assert {"quarter", "income_amount", "estimated_tax", "burden_rate"} <= set(
        body["tax_burden"][0]
    )
    # FIX-5：季度税负率含增值税及附加 + 所得税，并带说明
    assert {
        "vat_and_surcharges",
        "estimated_income_tax",
        "income_tax_rate",
        "profit",
    } <= set(body["tax_burden"][0])
    assert body["tax_burden_note"] == "含增值税及附加、企业所得税（估算）"


def test_monthly_report_is_isolated_by_company(client):
    owner = register_company(client, "report_iso_owner")
    stranger = register_company(client, "report_iso_stranger")
    add_entry(
        client,
        owner,
        direction="income",
        amount=1000,
        category="产品收入",
    )
    body = client.get("/api/report/monthly?months=6", headers=stranger).json()
    assert body["totals"]["income"] == pytest.approx(0.0)
    assert body["totals"]["expense"] == pytest.approx(0.0)


def test_filing_upcoming_passthrough(client, monkeypatch):
    headers = register_company(client, "report_filing")
    expected = mock_filing(monkeypatch)

    response = client.get("/api/filing/upcoming", headers=headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["items"]) == 1
    # /api/filing/upcoming 由 routers/filing.py 提供，经 upcoming_items 透传 key/kind/policy_id
    item = body["items"][0]
    assert item["tax_name"] == "增值税及附加税费"
    assert item["period_label"] == "2026年第3季度"
    assert item["due_date"] == expected[0]["due_date"].isoformat()
    assert item["days_left"] == 8
    assert item["key"] == "vat:2026Q3"
    assert item["kind"] == "quarterly"
    assert item["policy_id"] == expected[0]["policy_id"]
    assert expected  # 确认使用的就是 mock 数据


# ---------------------------------------------------------------------------
# 体检 API
# ---------------------------------------------------------------------------


def _prepare_health_entries(client, headers):
    add_entry(
        client,
        headers,
        direction="income",
        amount=100000,
        category="产品收入",
        source="invoice",
    )
    add_entry(client, headers, amount=20000, category="业务招待", source="invoice")
    add_entry(client, headers, amount=5000, source="manual", needs_review=True)


def test_health_check_run_latest_history_flow(client, monkeypatch):
    headers = register_company(client, "health_flow")
    _prepare_health_entries(client, headers)
    mock_filing(monkeypatch)
    mock_ai_reading(monkeypatch)

    first = client.post("/api/health-check/run", headers=headers)
    assert first.status_code == 200, first.text
    report = first.json()
    assert report["status"] == "ok"
    assert isinstance(report["score"], int) and 0 <= report["score"] <= 100
    assert report["grade"] in {"A", "B", "C", "D"}
    assert isinstance(report["findings"], list)
    assert report["tax_estimate"]["is_estimate"] is True
    assert "暂时没有要处理的事，请按时申报。" in report["summary"]
    assert report["data_completeness"]["months"] >= 1
    assert report["created_at"]

    latest = client.get("/api/health-check/latest", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["id"] == report["id"]

    history = client.get("/api/health-check/history?limit=12", headers=headers)
    assert history.status_code == 200
    items = history.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == report["id"]
    assert items[0]["score"] == report["score"]
    assert items[0]["grade"] == report["grade"]

    second = client.post("/api/health-check/run", headers=headers)
    assert second.status_code == 200
    history = client.get("/api/health-check/history?limit=12", headers=headers).json()
    assert [item["id"] for item in history["items"]][0] == second.json()["id"]
    assert len(history["items"]) == 2


def test_health_latest_before_first_run_returns_404(client):
    headers = register_company(client, "health_empty")
    response = client.get("/api/health-check/latest", headers=headers)
    assert response.status_code == 404
    assert response.json()["detail"] == "还没有提醒，请先生成一次"


def test_health_check_insufficient_data(client, monkeypatch):
    headers = register_company(client, "health_insufficient")
    mock_filing(monkeypatch)
    mock_ai_reading(monkeypatch)

    response = client.post("/api/health-check/run", headers=headers)

    assert response.status_code == 200, response.text
    report = response.json()
    assert report["status"] == "insufficient_data"
    assert report["score"] is None
    assert report["grade"] is None
    assert report["message"] == report["summary"] == "账还太少，先记几笔再看"


def test_health_check_ai_failure_still_stores_report(client, monkeypatch):
    headers = register_company(client, "health_ai_fail")
    _prepare_health_entries(client, headers)
    mock_filing(monkeypatch)

    async def failing_chat(*args, **kwargs):
        raise llm.LLMError("AI 暂时繁忙，请稍后重试")

    monkeypatch.setattr(llm, "chat", failing_chat)

    response = client.post("/api/health-check/run", headers=headers)

    assert response.status_code == 200, response.text
    report = response.json()
    assert report["summary"] == health_check.AI_UNAVAILABLE_MESSAGE
    latest = client.get("/api/health-check/latest", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["id"] == report["id"]


def test_health_check_is_isolated_by_company(client, monkeypatch):
    owner = register_company(client, "health_iso_owner")
    stranger = register_company(client, "health_iso_stranger")
    _prepare_health_entries(client, owner)
    mock_filing(monkeypatch)
    mock_ai_reading(monkeypatch)

    owner_report = client.post("/api/health-check/run", headers=owner)
    assert owner_report.status_code == 200
    assert client.get("/api/health-check/latest", headers=stranger).status_code == 404

    stranger_report = client.post("/api/health-check/run", headers=stranger)
    assert stranger_report.status_code == 200
    assert stranger_report.json()["status"] == "insufficient_data"
    # 各自只能看到自己的报告
    assert client.get("/api/health-check/latest", headers=owner).json()["id"] == owner_report.json()["id"]
    assert client.get("/api/health-check/latest", headers=stranger).json()["id"] == stranger_report.json()["id"]


# ---------------------------------------------------------------------------
# 鉴权 / 公司校验
# ---------------------------------------------------------------------------


def test_new_endpoints_require_login(client):
    assert client.post("/api/health-check/run").status_code == 401
    assert client.get("/api/health-check/latest").status_code == 401
    assert client.get("/api/health-check/history").status_code == 401
    assert client.get("/api/report/monthly").status_code == 401
    assert client.get("/api/filing/upcoming").status_code == 401


def test_new_endpoints_require_company(client):
    headers = register_without_company(client, "health_no_company")
    for method, path in (
        ("post", "/api/health-check/run"),
        ("get", "/api/health-check/latest"),
        ("get", "/api/health-check/history"),
        ("get", "/api/report/monthly"),
        ("get", "/api/filing/upcoming"),
    ):
        response = getattr(client, method)(path, headers=headers)
        assert response.status_code == 400, (path, response.text)
        if path.startswith("/api/health-check/"):
            assert response.json()["detail"] == "请先完善企业资料"
        else:
            assert "企业资料" in response.json()["detail"]


# ---------------------------------------------------------------------------
# seed_demo 脚本
# ---------------------------------------------------------------------------


def _load_seed_module():
    path = BACKEND_DIR / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_for_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _load_demo(client) -> tuple[Company, list[LedgerEntry]]:
    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == "demo")).first()
        assert user is not None
        company = session.exec(select(Company).where(Company.user_id == user.id)).first()
        assert company is not None
        entries = health_check.list_company_entries(session, int(company.id))
        session.expunge(company)
        for entry in entries:
            session.expunge(entry)
        return company, entries


def test_seed_demo_scores_81_b_then_73_c(client):
    seed = _load_seed_module()
    result = seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))
    assert result["entry_count"] > 0

    company, entries = _load_demo(client)
    # D13-B FIX-2 前提：seed 的 tax_amount=0 且 total==amount，成本口径变化不影响 demo
    assert all(Decimal(str(entry.tax_amount)) == Decimal("0") for entry in entries)
    assert all(Decimal(str(entry.total)) == Decimal(str(entry.amount)) for entry in entries)
    payload_18 = health_check.evaluate_company(company, entries, DateOnly(2026, 10, 18))
    assert payload_18["status"] == "ok"
    assert payload_18["score"] == 81
    assert payload_18["grade"] == "B"
    findings = {finding["id"]: finding for finding in payload_18["findings"]}
    assert findings["check2"]["severity"] == "medium"
    assert findings["check6"]["severity"] == "medium"
    assert findings["check9"]["severity"] == "low"
    assert "check1" not in findings
    assert all(finding["severity"] != "high" for finding in payload_18["findings"])
    assert any(finding["id"].startswith("check11") for finding in payload_18["findings"])
    # D15-B FIX-4：demo（12 人/80 万资产）符合小型微利企业条件，应出现 5% 税负说明
    assert "check11_income_tax" in findings
    assert payload_18["data_completeness"]["months"] == 6
    assert "check12" not in findings  # FIX-5 新口径下 demo 不应误触发税负波动

    # FIX-2：YTD 所得税含业务招待调增 = (730000-510000+16350)*5% = 11,817.50
    estimate = payload_18["tax_estimate"]
    assert estimate["income_tax"]["amount"] == pytest.approx(11817.5)
    assert estimate["income_tax"]["income_tax_rate"] == pytest.approx(0.05)
    assert estimate["income_tax"]["period_label"] == "今年以来（估算）"
    assert estimate["income_tax"]["adjustment"] == pytest.approx(16350.0)
    assert estimate["year_to_date"]["income_tax"] == pytest.approx(11817.5)
    assert estimate["year_to_date"]["total"] == pytest.approx(
        estimate["year_to_date"]["vat_and_surcharges"]
        + estimate["year_to_date"]["income_tax"]
    )

    # FIX-3：只生成 2026-10-18 及以前数据；10 月支出 110,000；YTD 支出 510,000
    assert all(entry.date <= DateOnly(2026, 10, 18) for entry in entries)
    october_expense = sum(
        (
            Decimal(str(entry.amount))
            for entry in entries
            if entry.direction == "expense"
            and entry.date.year == 2026
            and entry.date.month == 10
        ),
        Decimal("0"),
    )
    assert october_expense == Decimal("110000.00")
    ytd_expense = sum(
        (
            Decimal(str(entry.amount))
            for entry in entries
            if entry.direction == "expense"
        ),
        Decimal("0"),
    )
    assert ytd_expense == Decimal("510000.00")

    # FIX-5：demo 各季度税负率（VAT+附加+所得税）不再全为 0，check12 复用同一 helper
    quarter_burdens = []
    for start_month in (1, 4, 7, 10):
        start = DateOnly(2026, start_month, 1)
        _, end = health_check.quarter_bounds(start)
        quarter_burdens.append(
            health_check.estimate_quarter_tax(company, entries, start, end)
        )
    assert any(item["burden_rate"] > 0 for item in quarter_burdens)
    q4 = quarter_burdens[-1]
    assert q4["quarter"] == "2026Q4"
    assert q4["burden_rate"] > 0
    assert q4["estimated_income_tax"] > 0
    assert q4["vat_and_surcharges"] == pytest.approx(0.0)  # 未达起征点
    # 与 check12 同口径：== _check12 比较的 burden 字段
    for item in quarter_burdens:
        assert {"vat_and_surcharges", "estimated_income_tax", "burden_rate"} <= set(item)

    payload_20 = health_check.evaluate_company(company, entries, DateOnly(2026, 10, 20))
    assert payload_20["score"] == 73
    assert payload_20["grade"] == "C"
    findings_20 = {finding["id"]: finding for finding in payload_20["findings"]}
    assert findings_20["check1"]["severity"] == "medium"

    # 幂等：重复 seed 只重置 demo 账号，不重复建数据
    seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))
    with Session(engine) as session:
        users = session.exec(select(User).where(User.username == "demo")).all()
        assert len(users) == 1
    company2, entries2 = _load_demo(client)
    assert len(entries2) == len(entries)
    payload_again = health_check.evaluate_company(
        company2, entries2, DateOnly(2026, 10, 18)
    )
    assert payload_again["score"] == 81


def test_seed_demo_requires_password():
    seed = _load_seed_module()
    with pytest.raises(ValueError):
        seed.seed_demo("")


def test_seed_today_flag_parsing_and_filtering(client):
    """FIX-3：--today 只生成该日期及以前的数据；10 月支出 110,000。"""
    seed = _load_seed_module()
    assert seed._parse_args(["--today", "2026-10-18"]).today == "2026-10-18"
    assert seed._resolve_today("2026-10-18") == DateOnly(2026, 10, 18)
    assert seed._resolve_today(None) == DateOnly.today()
    with pytest.raises(SystemExit):
        seed._resolve_today("2026/10/18")

    seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))
    _, entries = _load_demo(client)
    assert entries
    assert all(entry.date <= DateOnly(2026, 10, 18) for entry in entries)
    october_expense = sum(
        (
            Decimal(str(entry.amount))
            for entry in entries
            if entry.direction == "expense"
            and entry.date.year == 2026
            and entry.date.month == 10
        ),
        Decimal("0"),
    )
    assert october_expense == Decimal("110000.00")


def test_seed_with_today_1020_includes_that_day_entry(client):
    """--today 2026-10-20 时应包含 10-20 数据（10 月支出 120,000），体检仍 73/C。"""
    seed = _load_seed_module()
    seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 20))
    company, entries = _load_demo(client)
    assert any(entry.date == DateOnly(2026, 10, 20) for entry in entries)
    october_expense = sum(
        (
            Decimal(str(entry.amount))
            for entry in entries
            if entry.direction == "expense"
            and entry.date.year == 2026
            and entry.date.month == 10
        ),
        Decimal("0"),
    )
    assert october_expense == Decimal("120000.00")
    payload = health_check.evaluate_company(company, entries, DateOnly(2026, 10, 20))
    assert payload["score"] == 73
    assert payload["grade"] == "C"
    findings = {finding["id"]: finding for finding in payload["findings"]}
    assert findings["check1"]["severity"] == "medium"


# ---------------------------------------------------------------------------
# D13-B FIX-2：报表/月报的支出与利润使用所得税成本口径
# ---------------------------------------------------------------------------


def test_monthly_report_expense_uses_tax_inclusive_cost(client):
    headers = register_company(client, "report_cost_small")
    add_entry(
        client,
        headers,
        direction="income",
        date=first_of_month(),
        amount=100000,
        category="产品收入",
        source="invoice",
    )
    add_entry(
        client,
        headers,
        date=first_of_month(),
        amount=2141.51,
        tax_amount=128.49,
        total=2270.0,
        category="办公用品",
        source="invoice",
    )

    body = client.get("/api/report/monthly?months=6", headers=headers).json()
    latest = body["months"][-1]
    assert latest["expense"] == pytest.approx(2270.0)
    assert latest["profit"] == pytest.approx(97730.0)
    assert body["totals"]["expense"] == pytest.approx(2270.0)
    assert body["totals"]["profit"] == pytest.approx(97730.0)

    latest_categories = {
        row["category"]: row["amount"]
        for row in body["expense_by_category"]["latest_month"]
    }
    assert latest_categories["办公用品"] == pytest.approx(2270.0)

    quarter = body["tax_burden"][-1]
    assert quarter["expense_amount"] == pytest.approx(2270.0)
    assert quarter["profit"] == pytest.approx(97730.0)


def test_monthly_report_general_taxpayer_cost_by_category(client):
    headers = register_company(
        client, "report_cost_general", taxpayer_type="general"
    )
    add_entry(
        client,
        headers,
        date=first_of_month(),
        amount=2141.51,
        tax_amount=128.49,
        total=2270.0,
        category="办公用品",
        source="invoice",
    )
    add_entry(
        client,
        headers,
        date=first_of_month(),
        amount=2141.51,
        tax_amount=128.49,
        total=2270.0,
        category="业务招待",
        source="invoice",
    )

    body = client.get("/api/report/monthly?months=6", headers=headers).json()
    # 一般纳税人：办公用品按不含税 2,141.51 计成本；业务招待不可抵扣，按含税 2,270.00
    assert body["totals"]["expense"] == pytest.approx(4411.51)
    categories = {
        row["category"]: row["amount"]
        for row in body["expense_by_category"]["latest_month"]
    }
    assert categories["办公用品"] == pytest.approx(2141.51)
    assert categories["业务招待"] == pytest.approx(2270.0)

@pytest.mark.parametrize("taxpayer_type", ["small", "general"])
def test_monthly_tax_burden_excludes_recorded_income_tax(client, taxpayer_type):
    headers = register_company(client, f"report_income_tax_{taxpayer_type}", taxpayer_type)
    add_entry(client, headers, direction="income", amount=300000, category="产品收入")
    add_entry(client, headers, amount=100000, category="采购成本")
    before = client.get("/api/report/monthly?months=1", headers=headers).json()
    add_entry(client, headers, amount=10000, category="企业所得税")
    after = client.get("/api/report/monthly?months=1", headers=headers).json()
    assert after["tax_burden"] == before["tax_burden"]
    assert after["totals"]["expense"] == before["totals"]["expense"] + 10000
    assert after["expense_by_subject"]["range"] != before["expense_by_subject"]["range"]
