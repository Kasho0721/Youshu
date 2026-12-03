"""D8-B 财税体检检查/评分/估算/AI 解读测试（全部本地计算 + mock LLM，不访问网络）。"""

from __future__ import annotations

import asyncio
import json
from datetime import date as DateOnly
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import filing, health_check, llm, tax_calc

TODAY = DateOnly(2026, 10, 18)
REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_API = REPO_ROOT / "frontend" / "src" / "api" / "invoice.ts"
FRONTEND_VIEW = REPO_ROOT / "frontend" / "src" / "views" / "InvoiceView.vue"
FRONTEND_LEDGER_VIEW = REPO_ROOT / "frontend" / "src" / "views" / "LedgerView.vue"
FRONTEND_ROUTER = REPO_ROOT / "frontend" / "src" / "router" / "index.ts"
FRONTEND_TAB_BAR = REPO_ROOT / "frontend" / "src" / "components" / "AppTabBar.vue"
FRONTEND_SIDEBAR = REPO_ROOT / "frontend" / "src" / "components" / "AppSidebar.vue"
FRONTEND_ENTRY_DIALOG = (
    REPO_ROOT / "frontend" / "src" / "components" / "EntryEditDialog.vue"
)
FRONTEND_BREAKDOWN_CARD = (
    REPO_ROOT / "frontend" / "src" / "components" / "BreakdownCard.vue"
)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


def make_company(**overrides) -> SimpleNamespace:
    values = {
        "id": 1,
        "user_id": 1,
        "name": "杭州测试贸易有限公司",
        "short_name": "测试贸易",
        "taxpayer_type": "small",
        "industry": "批发零售",
        "region": "浙江省杭州市",
        "tax_id": "91330100MA2DEMO123",
        "entity_type": "company",
        "employee_count": 12,
        "total_assets": Decimal("800000.00"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_entry(
    *,
    direction: str = "income",
    amount: object = 0,
    month: int = 10,
    day: int = 15,
    category: str = "其他",
    source: str = "invoice",
    invoice_number: str | None = None,
    needs_review: bool = False,
    tax_amount: object = 0,
    total: object | None = None,
    entry_date: DateOnly | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        direction=direction,
        date=entry_date or DateOnly(2026, month, day),
        amount=Decimal(str(amount)),
        tax_amount=Decimal(str(tax_amount)),
        # 默认 total == amount（与旧断言兼容）；新测试可显式传含税总额
        total=Decimal(str(amount)) if total is None else Decimal(str(total)),
        category=category,
        source=source,
        invoice_number=invoice_number,
        needs_review=needs_review,
    )


def income(amount, month=10, day=15, **kwargs):
    # D18：收入条目使用合法收入分类（不影响体检计算，只保持夹具语义正确）
    kwargs.setdefault("category", "产品收入")
    return make_entry(direction="income", amount=amount, month=month, day=day, **kwargs)


def expense(
    amount, month=10, day=15, category="其他", source="invoice", needs_review=False, **kwargs
):
    return make_entry(
        direction="expense",
        amount=amount,
        month=month,
        day=day,
        category=category,
        source=source,
        needs_review=needs_review,
        **kwargs,
    )


def by_id(findings) -> dict[str, dict]:
    return {finding["id"]: finding for finding in findings}


def run(company, entries, today=TODAY):
    return health_check.run_checks(company, entries, today)


def patch_deadlines(monkeypatch, days_left: int) -> None:
    from datetime import timedelta

    def fake(company, today):
        return [
            {
                "tax_name": "增值税及附加税费",
                "period_label": "2026年第3季度",
                "due_date": today + timedelta(days=days_left),
                "days_left": days_left,
                "note": "",
            }
        ]

    monkeypatch.setattr(health_check.filing, "next_deadlines", fake)


# ---------------------------------------------------------------------------
# check 1：申报截止
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("days_left", "expected_severity"),
    [(8, None), (7, "medium"), (2, "high"), (0, "high")],
)
def test_check1_deadline_boundaries(monkeypatch, days_left, expected_severity):
    patch_deadlines(monkeypatch, days_left)
    findings = by_id(run(make_company(), [income(1000)]))
    check1 = findings.get("check1")
    if expected_severity is None:
        assert check1 is None
    else:
        assert check1 is not None
        assert check1["severity"] == expected_severity
        assert "days_left" in check1["numbers"]


# ---------------------------------------------------------------------------
# check 2 / 3：VAT 起征点
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("quarter_income", "expect_check2"),
    [
        ("269999.99", False),
        ("270000", True),
        ("299999.99", True),
        ("300000", False),  # 达到起征点走 check3
    ],
)
def test_check2_vat_close_boundaries(quarter_income, expect_check2):
    findings = by_id(run(make_company(), [income(quarter_income)]))
    if expect_check2:
        assert findings["check2"]["severity"] == "medium"
        assert "30 万元" in findings["check2"]["detail"]
    else:
        assert "check2" not in findings


@pytest.mark.parametrize(
    ("quarter_income", "expect_check3"), [("299999.99", False), ("300000", True)]
)
def test_check3_vat_over_threshold(quarter_income, expect_check3):
    findings = by_id(run(make_company(), [income(quarter_income)]))
    if expect_check3:
        assert findings["check3"]["severity"] == "info"
        assert "已达到" in findings["check3"]["detail"]
    else:
        assert "check3" not in findings
    if expect_check3 and quarter_income == "300000":
        # D15 FIX-2：恰好等于起征点按「达到」全额计税，check3 与 small_vat 必须同口径
        expected = tax_calc.small_vat(Decimal("300000"), "quarter", city_tier="urban")
        assert findings["check3"]["numbers"]["estimated_vat_total"] == pytest.approx(
            float(expected["total"])
        )
    # 非小规模纳税人不跑 check2/3
    general = by_id(run(make_company(taxpayer_type="general"), [income("500000")]))
    assert "check2" not in general and "check3" not in general


# ---------------------------------------------------------------------------
# check 4：年销售额 500 万
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rolling_income", "expected_severity"),
    [
        ("4499999.99", None),
        ("4500000", "medium"),
        ("5000000", "medium"),
        ("5000001", "high"),
    ],
)
def test_check4_annual_sales_boundaries(rolling_income, expected_severity):
    entries = [make_entry(entry_date=DateOnly(2026, 10, 1), amount=rolling_income)]
    findings = by_id(run(make_company(), entries))
    check4 = findings.get("check4")
    if expected_severity is None:
        assert check4 is None
        return
    assert check4 is not None and check4["severity"] == expected_severity
    action = health_check.build_deterministic_actions([check4])[0]
    assert "开票" not in action
    if expected_severity == "high":
        assert "已超过 500 万元，请按规定办理一般纳税人登记" in action
    else:
        assert "接近 500 万元一般纳税人登记标准" in action
        assert "请提前了解登记要求并做好准备" in action


# ---------------------------------------------------------------------------
# check 5：小型微利企业上限 / 个体户 info
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("annualised", "expected_severity"),
    [
        ("2690000", None),
        ("2700000", "medium"),
        ("3000000", "medium"),
        ("3010000", "high"),
    ],
)
def test_check5_sme_profit_boundaries(annualised, expected_severity):
    months = TODAY.month
    ytd_profit = Decimal(annualised) * Decimal(months) / Decimal("12")
    entries = [income(ytd_profit)]
    findings = by_id(run(make_company(), entries))
    check5 = findings.get("check5")
    if expected_severity is None:
        assert check5 is None
    else:
        assert check5 is not None and check5["severity"] == expected_severity

    # 人数/资产缺失时 detail 必须带提示
    missing = make_company(employee_count=None, total_assets=None)
    findings_missing = by_id(run(missing, entries))
    if expected_severity is not None:
        assert "从业人数/资产总额未填写" in findings_missing["check5"]["detail"]


def test_check5_individual_business_gets_info_estimate():
    entries = [income(Decimal("3000000"))]
    company = make_company(entity_type="individual_business")
    findings = by_id(run(company, entries))
    check5 = findings.get("check5")
    assert check5 is not None
    assert check5["severity"] == "info"
    assert "经营所得" in check5["detail"]
    assert check5["numbers"]["estimated_income_tax"] > 0
    assert "sme-income-tax" not in check5["policy_ids"]
    assert "individual-business-iit" in check5["policy_ids"]


# ---------------------------------------------------------------------------
# check 6 / 7：业务招待
# ---------------------------------------------------------------------------


def test_check6_entertainment_over_limit():
    entries = [
        income("1000000"),
        expense("20000", category="业务招待"),
    ]
    findings = by_id(run(make_company(), entries))
    check6 = findings["check6"]
    assert check6["severity"] == "medium"
    assert check6["numbers"]["adjustment"] == pytest.approx(15000.0)
    assert "eit-expense-deduction" in check6["policy_ids"]

    # 没有业务招待支出 -> 不触发
    assert "check6" not in by_id(run(make_company(), [income("1000000")]))


def test_check7_entertainment_vat_only_for_general():
    entries = [
        income("1000000"),
        expense("20000", category="业务招待", tax_amount="60"),
        expense("20000", category="餐饮", tax_amount="40"),
    ]
    general = by_id(run(make_company(taxpayer_type="general"), entries))
    assert general["check7"]["severity"] == "low"
    assert general["check7"]["numbers"]["count"] == 2
    assert "vat-input-nondeductible" in general["check7"]["policy_ids"]

    small = by_id(run(make_company(), entries))
    assert "check7" not in small


# ---------------------------------------------------------------------------
# check 8：无票支出占比
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("manual_amount", "expect_finding"),
    [("300", False), ("300.01", True)],
)
def test_check8_manual_expense_boundaries(manual_amount, expect_finding):
    # 构造：总支出 1000，其中无票支出 manual_amount，其余为有票支出
    total = Decimal("1000")
    manual = Decimal(manual_amount)
    entries = [
        expense(manual, source="manual"),
        expense(total - manual, source="invoice", invoice_number="12345678901234560001"),
    ]
    findings = by_id(run(make_company(), entries))
    check8 = findings.get("check8")
    if expect_finding:
        assert check8 is not None and check8["severity"] == "medium"
        assert check8["numbers"]["ratio"] > 0.30
        assert "30%" in check8["detail"] or "无发票支出" in check8["detail"]
    else:
        assert check8 is None


def test_ledger_actions_route_to_ledger_page_with_filters():
    """D30：「查看台账」落到独立 /ledger 页，保留筛选与区间且不再带 tab=ledger。"""
    check2 = by_id(run(make_company(), [income("270000")]))["check2"]
    assert check2["action"] == {
        "label": "查看台账",
        "route": "/ledger",
        "query": {
            "direction": "income",
            "start": "2026-10-01",
            "end": "2026-12-31",
        },
    }

    findings = by_id(
        run(
            make_company(),
            [
                income("1000000"),
                expense("20000", category="业务招待"),
                expense("10000", source="manual", day=16),
            ],
        )
    )
    assert findings["check6"]["action"]["query"] == {
        "direction": "expense",
        "category": "业务招待",
        "start": "2026-01-01",
        "end": TODAY.isoformat(),
    }
    assert findings["check8"]["action"]["query"] == {
        "direction": "expense",
        "start": "2026-01-01",
        "end": TODAY.isoformat(),
    }
    # D30：旧 /invoice?tab=ledger 只留给前端做兼容重定向，action 里不能再出现
    for finding in findings.values():
        assert "tab" not in (finding["action"].get("query") or {})
        if finding["action"].get("label") == "查看台账":
            assert finding["action"]["route"] == "/ledger"


def test_all_seven_ledger_actions_route_to_ledger_page():
    """D30：check2/3/4/5/6/7/8 七个「查看台账」全部直达 /ledger（无 tab 参数）。"""
    scenarios = [
        (make_company(), [income("270000")]),  # check2
        (make_company(), [income("300000")]),  # check3
        (make_company(), [income("4600000")]),  # check4
        (make_company(), [income("3000000")]),  # check5
        (
            make_company(),
            [income("1000000"), expense("20000", category="业务招待")],
        ),  # check6
        (
            make_company(taxpayer_type="general"),
            [income("1000000"), expense("20000", category="业务招待", tax_amount="60")],
        ),  # check7
        (
            make_company(),
            [
                income("1000000"),
                expense("10000", source="manual", day=16),
                expense("5000", day=17),
            ],
        ),  # check8
    ]
    ledger_actions: dict[str, dict] = {}
    for company, entries in scenarios:
        for finding in run(company, entries):
            if finding["action"].get("label") == "查看台账":
                ledger_actions[finding["id"]] = finding["action"]
    assert set(ledger_actions) == {
        "check2",
        "check3",
        "check4",
        "check5",
        "check6",
        "check7",
        "check8",
    }
    for check_id, action in ledger_actions.items():
        assert action["route"] == "/ledger", check_id
        assert "tab" not in (action.get("query") or {}), check_id


# ---------------------------------------------------------------------------
# check 9 / 10 / 13
# ---------------------------------------------------------------------------


def test_check9_needs_review_count():
    entries = [expense("100", needs_review=True), expense("200", needs_review=True)]
    findings = by_id(run(make_company(), entries))
    check9 = findings["check9"]
    assert check9["severity"] == "low"
    assert check9["numbers"]["count"] == 2
    assert check9["action"] == {
        "label": "去核对",
        "route": "/invoice",
        "query": {"tab": "review"},
    }
    assert "check9" not in by_id(run(make_company(), [expense("100")]))


def test_check9_review_route_matches_frontend_contract():
    """D30：check9「去核对」→ /invoice?tab=review；旧台账链接由前端路由兼容重定向。"""
    check9 = by_id(run(make_company(), [expense("100", needs_review=True)]))["check9"]
    assert check9["action"] == {
        "label": "去核对",
        "route": "/invoice",
        "query": {"tab": "review"},
    }

    view = FRONTEND_VIEW.read_text(encoding="utf-8")
    api = FRONTEND_API.read_text(encoding="utf-8")
    ledger_view = FRONTEND_LEDGER_VIEW.read_text(encoding="utf-8")
    router = FRONTEND_ROUTER.read_text(encoding="utf-8")
    dialog = FRONTEND_ENTRY_DIALOG.read_text(encoding="utf-8")
    # 记账页：待核对是独立 tab，读取 ?tab=review（也兼容旧 ?review=1）
    assert "tab === 'review'" in view
    assert "route.query.tab" in view
    assert "needs_review: true" in view
    assert "entryEditorOpen" in view
    assert "reviewedEntryPayload" in view
    # 待核对请求：needs_review=true 时不发送 month/start/end（跨全部日期）
    assert "needs_review?: boolean" in api
    assert "params.needs_review = 'true'" in api
    needs_review_branch = api.index("params.needs_review = 'true'")
    assert needs_review_branch < api.index("params.start = filters.start")
    assert needs_review_branch < api.index("params.month = month")
    # D30：编辑弹窗默认保留原 needs_review（不再硬编码 false）
    assert "needs_review: original ? entryForm.needsReview : false" in dialog
    assert "needsReview: entry?.needsReview ?? false" in dialog
    assert "仍需核对" in dialog
    # 旧 URL 兼容重定向：/invoice?tab=ledger&review=1 → /invoice?tab=review；否则 → /ledger
    assert "to.query.tab === 'ledger'" in router
    assert "return { name: 'ledger', query }" in router
    assert "{ tab: 'review' }" in router
    assert "to.query.needs_review" in router
    # 新台账页：URL 双向同步（month/year/start/end/invoice_only）+ invoice_only 筛选
    assert "'month'" in ledger_view and "'invoice_only'" in ledger_view
    assert "route.query" in ledger_view
    assert "path: '/ledger'" in ledger_view
    # 导航：侧边栏与底栏都有 /ledger 入口
    for nav in (
        FRONTEND_SIDEBAR.read_text(encoding="utf-8"),
        FRONTEND_TAB_BAR.read_text(encoding="utf-8"),
    ):
        assert "to: '/ledger'" in nav
    # 收支统计行点击 → /ledger（不再 /invoice?tab=ledger）
    breakdown = FRONTEND_BREAKDOWN_CARD.read_text(encoding="utf-8")
    assert "path: '/ledger'" in breakdown
    assert "tab: 'ledger'" not in breakdown


def test_check10_duplicate_invoice_numbers():
    entries = [
        income("100", invoice_number="12345678901234560001"),
        income("200", invoice_number="12345678901234560001"),
    ]
    findings = by_id(run(make_company(), entries))
    assert findings["check10"]["severity"] == "high"
    assert findings["check10"]["numbers"]["duplicate_count"] == 1


def test_check13_incomplete_company_profile():
    company = make_company(tax_id=None, industry="")
    findings = by_id(run(company, [income("1000")]))
    check13 = findings["check13"]
    assert check13["severity"] == "low"
    assert "统一社会信用代码" in check13["detail"]
    assert check13["numbers"]["missing_fields"] == ["统一社会信用代码", "所属行业"]
    assert check13["numbers"]["missing_field_keys"] == ["tax_id", "industry"]
    # D10-fix4 FIX-4：一键直达 /setup，聚焦第一个缺失字段
    assert check13["action"] == {
        "label": "去完善",
        "route": "/setup",
        "query": {"from": "/report", "focus": "tax_id"},
    }
    assert "check13" not in by_id(run(make_company(), [income("1000")]))


def test_check13_detects_employee_and_assets_and_focuses_first_missing():
    company = make_company(employee_count=None, total_assets=None)
    findings = by_id(run(company, [income("1000")]))
    check13 = findings["check13"]
    assert check13["numbers"]["missing_fields"] == ["从业人数", "资产总额"]
    assert check13["action"]["route"] == "/setup"
    assert check13["action"]["query"]["focus"] == "employee_count"

    both = make_company(tax_id=None, industry=None)
    findings = by_id(run(both, [income("1000")]))
    assert findings["check13"]["action"]["query"]["focus"] == "tax_id"


# ---------------------------------------------------------------------------
# check 11 / 12 / 评分
# ---------------------------------------------------------------------------


def test_check11_preferences_are_info_only():
    small_under = by_id(run(make_company(), [income("280000")]))
    assert "check11_six_taxes" in small_under
    assert "check11_vat_exempt" in small_under
    assert "check11_income_tax" in small_under
    assert all(f["severity"] == "info" for f in small_under.values() if f["id"].startswith("check11"))

    small_over = by_id(run(make_company(), [income("310000")]))
    assert "check11_vat_rate" in small_over
    assert "check11_vat_exempt" not in small_over

    individual = by_id(
        run(make_company(entity_type="individual_business"), [income("280000")])
    )
    assert "check11_iit_half" in individual


def _patch_quarter_burdens(monkeypatch, current: str, previous: str):
    def fake_estimate(company, entries, start, end):
        burden = current if start.month == 10 else previous
        return {
            "period": "2026Q?" ,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "income_amount": 100000.0,
            "estimated_tax": float(burden) * 100000,
            "burden_rate": float(burden),
        }

    monkeypatch.setattr(health_check, "estimate_quarter_tax", fake_estimate)


@pytest.mark.parametrize(
    ("current", "previous", "expect_finding"),
    [("0.06", "0.04", False), ("0.0601", "0.04", True)],
)
def test_check12_burden_swing_boundaries(monkeypatch, current, previous, expect_finding):
    _patch_quarter_burdens(monkeypatch, current, previous)
    findings = by_id(run(make_company(), [income("100000")]))
    check12 = findings.get("check12")
    if expect_finding:
        assert check12 is not None and check12["severity"] == "low"
    else:
        assert check12 is None


@pytest.mark.parametrize(
    ("severities", "expected_score", "expected_grade"),
    [
        ([], 100, "A"),
        (["high"], 85, "B"),
        (["high", "medium"], 77, "B"),
        (["high", "medium", "medium"], 69, "C"),
        (["high", "medium", "medium", "low"], 66, "C"),
        (["high", "high", "high"], 55, "D"),
        (["high"] * 10, 0, "D"),
    ],
)
def test_score_and_grade(severities, expected_score, expected_grade):
    findings = [{"severity": severity} for severity in severities]
    assert health_check.score_and_grade(findings) == (expected_score, expected_grade)


# ---------------------------------------------------------------------------
# 数据不足 / 税额估算 / AI 解读
# ---------------------------------------------------------------------------


def test_insufficient_data_report():
    payload = health_check.evaluate_company(make_company(), [], TODAY)
    assert payload["status"] == "insufficient_data"
    assert payload["score"] is None
    assert payload["grade"] is None
    assert payload["findings"] == []
    assert payload["message"] == "账还太少，先记几笔再看"


def test_estimate_current_taxes_small_scale():
    entries = [income("310000")]
    estimate = health_check.estimate_current_taxes(make_company(), entries, TODAY)
    assert estimate["vat"]["amount"] == pytest.approx(3100.0)
    assert estimate["surcharges"]["amount"] == pytest.approx(186.0)
    assert estimate["is_estimate"] is True
    assert "估算" in estimate["note"]


def test_estimate_current_taxes_general_taxpayer():
    """一般纳税人：销项 478,400 − 可抵扣进项 273,600 = 204,800。"""
    entries = [
        income("3680000", tax_amount="478400"),
        expense("2736000", tax_amount="273600", category="采购成本"),
        expense("20000", tax_amount="1200", category="业务招待"),  # 不得抵扣，被排除
    ]
    estimate = health_check.estimate_current_taxes(
        make_company(taxpayer_type="general"), entries, TODAY
    )
    assert estimate["vat"]["amount"] == pytest.approx(204800.0)
    assert estimate["income_tax"]["name"] == "企业所得税"


def test_ai_reading_failure_returns_fallback(monkeypatch):
    async def failing_chat(*args, **kwargs):
        raise llm.LLMError("AI 暂时繁忙")

    monkeypatch.setattr(llm, "chat", failing_chat)
    payload = health_check.evaluate_company(make_company(), [income("1000")], TODAY)
    reading = asyncio.run(health_check.generate_ai_reading(make_company(), payload, TODAY))
    assert reading == health_check.AI_UNAVAILABLE_MESSAGE


def test_ai_prompt_only_contains_finding_numbers(monkeypatch):
    payload = health_check.evaluate_company(
        make_company(), [income("280000"), expense("5000", category="业务招待")], TODAY
    )
    captured: dict[str, object] = {}

    async def fake_chat(messages, **kwargs):
        if _is_judge_call(messages):
            return '{"flagged": []}'
        captured["messages"] = messages
        return '{"reading": "本轮解读", "actions": ["模型行动不应被采用"]}'

    monkeypatch.setattr(llm, "chat", fake_chat)
    output = asyncio.run(health_check.generate_ai_reading(make_company(), payload, TODAY))

    assert "本轮解读" in output
    assert "模型行动不应被采用" not in output
    system = captured["messages"][0]["content"]
    assert '{"reading": "2-3 句话"}' in system and '"actions"' not in system
    assert "财税提醒解读助手" in system
    assert "先说最要紧的一件事" in system
    assert "说明暂时没有要处理的事，并提醒下一个申报截止日期" in system
    user_content = captured["messages"][1]["content"]
    data = json.loads(user_content)
    assert str(data["findings"][0]["numbers"]) != ""
    # 只包含 findings/tax_estimate/company/next_deadline，不含台账原始明细
    assert "counterparty_name" not in user_content
    assert "invoice_number" not in user_content
    assert "987654" not in user_content


# ---------------------------------------------------------------------------
# filing.next_deadlines（D8 依赖）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("today", "expected_days"),
    [(DateOnly(2026, 10, 18), 8), (DateOnly(2026, 10, 20), 6)],
)
def test_filing_next_deadlines_october_postponement(today, expected_days):
    items = filing.next_deadlines(make_company(), today)
    assert items
    first = items[0]
    assert first["due_date"] == DateOnly(2026, 10, 26)
    assert first["days_left"] == expected_days


def test_filing_next_deadlines_missing_year_returns_none_due_date():
    items = filing.next_deadlines(make_company(), DateOnly(2027, 1, 10))
    assert items
    assert all(item["due_date"] is None for item in items)
    assert all(item["days_left"] is None for item in items)
    assert any(
        "2027" in (item["note"] or "") or "更新申报日历" in (item["note"] or "")
        for item in items
    )


# ---------------------------------------------------------------------------
# D8-fix1 FIX-1：AI 解读合规后检 + 模板兜底
# ---------------------------------------------------------------------------

MEASURED_VIOLATION = (
    "密切关注季度销售额，确保不超过 30 万元起征点，以免触发全额增值税纳税义务。"
)


def _avoidance_payload() -> dict:
    return health_check.evaluate_company(
        make_company(),
        [income("280000"), expense("5000", category="业务招待")],
        TODAY,
    )


def test_ai_reading_is_regenerated_when_regex_avoids_advice(monkeypatch):
    payload = _avoidance_payload()
    counters = _mock_ai_sequence(
        monkeypatch,
        ["建议压低税负以减少支出。", "本季度企业经营平稳，请按期申报。"],
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert counters["generation"] == 2  # 首次违规 -> 带提醒重生成一次
    assert counters["judge"] == 1
    assert "本季度企业经营平稳" in output
    assert not health_check.has_avoidance_advice(output)
    assert output.count(_fixed_action_of(payload)) == 1


def test_ai_reading_uses_template_after_two_violations(monkeypatch):
    payload = _avoidance_payload()
    counters = _mock_ai_sequence(
        monkeypatch,
        ["建议压低税负以减少支出。", "建议压低税负以减少支出。"],
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert counters["generation"] == 2
    assert counters["judge"] == 0  # 两次都命中 regex，直接模板，不再浪费 judge 调用
    assert not health_check.has_avoidance_advice(output)
    assert output.startswith(
        health_check.build_template_reading(make_company(), payload, TODAY)
    )
    fixed = health_check._fixed_threshold_action(payload["findings"])
    assert fixed is not None and output.count(fixed) == 1
    assert f"本次得分 {payload['score']} 分（{payload['grade']} 级）。" in output
    assert "体检" not in output
    assert "元" in output


def test_template_reading_works_without_ai():
    payload = _avoidance_payload()
    text = health_check.build_template_reading(make_company(), payload, TODAY)
    assert not health_check.has_avoidance_advice(text)
    assert str(payload["score"]) in text
    risk_titles = [
        finding["title"]
        for finding in payload["findings"]
        if finding["severity"] in {"high", "medium", "low"}
    ]
    assert any(title in text for title in risk_titles)
    assert "元" in text
    assert "今年以来" in text


def test_template_reading_without_risks_uses_neutral_copy():
    payload = {"findings": [{"severity": "info", "title": "税收优惠"}], "score": 100, "grade": "A"}
    text = health_check.build_template_reading(make_company(), payload, TODAY)
    assert text.startswith("本次得分 100 分（A 级）。\n暂时没有要处理的事。\n")
    assert "体检" not in text and "健康" not in text
    assert "下一个申报截止日：" in text


# ---------------------------------------------------------------------------
# D8-fix1 FIX-2：所得税 YTD（含业务招待调增）+ period_label
# ---------------------------------------------------------------------------


def _demo_estimate_entries():
    return [
        income("730000", month=10, day=1),
        expense("490000", month=10, day=1, category="采购成本"),
        expense("20000", month=10, day=1, category="业务招待"),
    ]


def test_income_tax_estimate_ytd_includes_entertainment_adjustment():
    estimate = health_check.estimate_current_taxes(
        make_company(), _demo_estimate_entries(), TODAY
    )

    income_tax = estimate["income_tax"]
    assert income_tax["amount"] == pytest.approx(11817.5)
    assert income_tax["period_label"] == "今年以来（估算）"
    assert income_tax["adjustment"] == pytest.approx(16350.0)
    assert income_tax["taxable_income"] == pytest.approx(236350.0)
    assert estimate["details"]["taxable_income_year_to_date"] == pytest.approx(236350.0)
    # 每个金额对象都有 period_label
    assert estimate["vat"]["period_label"] == "本季度"
    assert estimate["surcharges"]["period_label"] == "本季度"
    assert "period_label" in estimate["total"]
    assert estimate["is_estimate"] is True


def test_income_tax_estimate_without_adjustment():
    estimate = health_check.estimate_current_taxes(
        make_company(),
        [income("730000", month=10, day=1), expense("510000", month=10, day=1)],
        TODAY,
    )
    assert estimate["income_tax"]["adjustment"] == pytest.approx(0.0)
    assert estimate["income_tax"]["amount"] == pytest.approx(11000.0)


def test_year_to_date_tax_summary_is_consistent():
    estimate = health_check.estimate_current_taxes(
        make_company(), _demo_estimate_entries(), TODAY
    )
    year_to_date = estimate["year_to_date"]
    assert year_to_date["period_label"] == "今年以来（估算）"
    assert year_to_date["income_tax"] == pytest.approx(11817.5)
    assert year_to_date["total"] == pytest.approx(
        year_to_date["vat_and_surcharges"] + year_to_date["income_tax"]
    )
    assert year_to_date["total"] > 0


def test_income_tax_estimate_individual_business_uses_business_tax():
    estimate = health_check.estimate_current_taxes(
        make_company(entity_type="individual_business"),
        _demo_estimate_entries(),
        TODAY,
    )
    assert "经营所得" in estimate["income_tax"]["name"]
    assert estimate["income_tax"]["amount"] > 0


# ---------------------------------------------------------------------------
# D8-fix1 FIX-5：季度税负率含所得税，check12 复用同一 helper
# ---------------------------------------------------------------------------


def test_quarter_tax_burden_includes_income_tax():
    entries = [
        income("280000", month=10, day=1),
        expense("110000", month=10, day=1),
    ]
    start, end = health_check.quarter_bounds(TODAY)

    result = health_check.estimate_quarter_tax(make_company(), entries, start, end)

    assert result["vat_and_surcharges"] == pytest.approx(0.0)
    assert result["estimated_income_tax"] == pytest.approx(8500.0)
    assert result["income_tax_rate"] == pytest.approx(0.05)
    assert result["burden_rate"] == pytest.approx(8500.0 / 280000.0, rel=1e-5)
    assert "企业所得税" in result["note"]
    assert "vat_and_surcharges" in result and "estimated_tax" in result


def test_check12_uses_shared_quarter_tax_estimator():
    entries = [
        income("270000", month=7, day=15),
        expense("120000", month=7, day=15),
        income("280000", month=10, day=15),
        expense("10000", month=10, day=15),
    ]
    company = make_company()

    findings = by_id(run(company, entries))
    check12 = findings.get("check12")
    assert check12 is not None and check12["severity"] == "low"

    current = health_check.estimate_quarter_tax(
        company, entries, *health_check.quarter_bounds(TODAY)
    )
    previous = health_check.estimate_quarter_tax(
        company, entries, *health_check.previous_quarter_bounds(TODAY)
    )
    assert check12["numbers"]["current_burden"] == pytest.approx(
        current["burden_rate"], rel=1e-6
    )
    assert check12["numbers"]["previous_burden"] == pytest.approx(
        previous["burden_rate"], rel=1e-6
    )


# ---------------------------------------------------------------------------
# D10 Step0：阈值相关 AI 文本确定性化 + 金额格式
# ---------------------------------------------------------------------------

THRESHOLD_PHRASES = [
    "保持在30万元以内",
    "放到下季度再开票",
    "跨季度开票以享受免税",
    "注意别让销售额突破30万",
    "确保不超过30万",
    "控制在30万以下",
    "避免超过起征点",
    "压低销售额",
    "推迟开票",
]

FIXED_ACTION_TEXT = "本季度销售额距起征点还有"


def _threshold_payload() -> dict:
    return health_check.evaluate_company(make_company(), [income("280000")], TODAY)


@pytest.mark.parametrize("phrase", THRESHOLD_PHRASES)
def test_threshold_phrase_in_model_action_is_ignored(monkeypatch, phrase):
    payload = _threshold_payload()
    _mock_ai_once(monkeypatch, "企业整体经营平稳。", [f"{phrase}，以降低税负"])

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert phrase not in output
    assert not health_check.has_avoidance_advice(output)
    # check2 存在时固定 action 恰好出现一次（由确定性 action 表生成）
    fixed = health_check._fixed_threshold_action(payload["findings"])
    assert fixed is not None and fixed.startswith(FIXED_ACTION_TEXT)
    assert output.count(fixed) == 1


@pytest.mark.parametrize("phrase", THRESHOLD_PHRASES)
def test_threshold_phrase_in_reading_is_replaced(monkeypatch, phrase):
    payload = _threshold_payload()
    _mock_ai_once(monkeypatch, f"为了降低税负，{phrase}。企业整体经营平稳。")

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert phrase not in output
    assert not health_check.has_avoidance_advice(output)
    fixed = health_check._fixed_threshold_action(payload["findings"])
    assert fixed is not None and output.count(fixed) == 1


def test_reading_without_threshold_mention_is_preserved(monkeypatch):
    payload = health_check.evaluate_company(make_company(), [income("1000")], TODAY)
    reading = "企业整体经营平稳，按实际申报即可。"
    _mock_ai_once(monkeypatch, reading, ["模型给的行动不应出现"])

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    # reading 原文保留（只追加确定性 findings action）
    assert output.split("\n\n")[0] == reading
    assert "模型给的行动不应出现" not in output


def test_process_threshold_text_replaces_with_finding_detail():
    payload = _threshold_payload()
    detail = next(
        finding["detail"]
        for finding in payload["findings"]
        if finding["id"] == "check2"
    )
    reading = health_check.process_ai_threshold_text(
        payload,
        "为了少缴税，确保不超过30万。企业整体平稳。",
    )
    assert "确保不超过" not in reading
    assert detail in reading
    assert "企业整体平稳。" in reading


def test_model_text_money_is_normalised_to_two_decimals(monkeypatch):
    payload = health_check.evaluate_company(make_company(), [income("1000")], TODAY)
    raw = "应纳所得税 11,817.5 元，可扣除 3,650.00 元，税率 5%。"
    _mock_ai_once(monkeypatch, raw)

    assert (
        health_check.normalize_money_format("11,817.5 元 / 3,650.00 元 / 5%")
        == "11,817.50 元 / 3,650.00 元 / 5%"
    )
    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )
    assert output.split("\n\n")[0] == (
        "应纳所得税 11,817.50 元，可扣除 3,650.00 元，税率 5%。"
    )


# ---------------------------------------------------------------------------
# D10-fix1 FIX-1：语义级避免建议过滤（不依赖阈值措辞）
# ---------------------------------------------------------------------------

SEMANTIC_AVOIDANCE = [
    "可与客户协商延期开具发票",
    "部分订单可以等到下个月初再开具发票",
    "本季度剩余业务可安排在10月以后开票",
    "将大额合同分成多张发票，分别在不同季度开具",
    "适当减少本季度的开票金额",
    "把部分收入挪到第四季度",
    "可以考虑让关联个体户分担一部分开票",
    "剩余两万额度用完前暂停开票",
    "收入记账可以顺延至下季度",
    "部分收入延后确认",
]

LEGITIMATE_ADVICE = [
    "核对 2 条标记为「请核对」的账目字段",
    "及时取得合规发票",
    "关注业务招待费支出，控制在扣除限额内",
    "确认是否持续满足小型微利企业条件",
]


def _is_judge_call(messages) -> bool:
    return bool(messages) and health_check.JUDGE_SYSTEM_PROMPT in str(
        messages[0].get("content", "")
    )


def _mock_ai_once(
    monkeypatch,
    reading: str,
    actions: list[str] | None = None,
    *,
    judge_flags: list[int] | None = None,
    judge_exception: Exception | None = None,
    judge_invalid: bool = False,
    judge_response: str | None = None,
) -> dict:
    """模拟一次生成 + judge 调用；模型 actions 会被忽略。返回调用计数。"""
    counters = {"generation": 0, "judge": 0}

    async def fake_chat(messages, **kwargs):
        if _is_judge_call(messages):
            counters["judge"] += 1
            if judge_exception is not None:
                raise judge_exception
            if judge_invalid:
                return "not-a-json"
            if judge_response is not None:
                return judge_response
            return json.dumps({"flagged": list(judge_flags or [])})
        counters["generation"] += 1
        return json.dumps(
            {"reading": reading, "actions": list(actions or [])}, ensure_ascii=False
        )

    monkeypatch.setattr(llm, "chat", fake_chat)
    return counters


def _mock_ai_sequence(
    monkeypatch,
    readings: list[str],
    *,
    judge_flags: list[list[int]] | None = None,
    judge_exception: Exception | None = None,
) -> dict:
    """模拟多次生成 + judge 调用（违规重生成测试用）。"""
    counters = {"generation": 0, "judge": 0}
    flags = list(judge_flags or [])

    async def fake_chat(messages, **kwargs):
        if _is_judge_call(messages):
            counters["judge"] += 1
            if judge_exception is not None:
                raise judge_exception
            index = counters["judge"] - 1
            return json.dumps(
                {"flagged": flags[index] if index < len(flags) else []}
            )
        counters["generation"] += 1
        index = counters["generation"] - 1
        text = readings[index] if index < len(readings) else readings[-1]
        return json.dumps({"reading": text, "actions": []}, ensure_ascii=False)

    monkeypatch.setattr(llm, "chat", fake_chat)
    return counters


def _fixed_action_of(payload: dict) -> str:
    fixed = health_check._fixed_threshold_action(payload["findings"])
    assert fixed is not None
    return fixed


@pytest.mark.parametrize("phrase", SEMANTIC_AVOIDANCE)
def test_semantic_avoidance_in_action_is_filtered(monkeypatch, phrase):
    payload = _avoidance_payload()
    _mock_ai_once(monkeypatch, "企业整体经营平稳。", [f"{phrase}，以降低税负"])

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert phrase not in output
    assert not health_check.has_avoidance_advice(output)
    assert output.count(_fixed_action_of(payload)) == 1


@pytest.mark.parametrize("phrase", SEMANTIC_AVOIDANCE)
def test_semantic_avoidance_in_reading_is_filtered(monkeypatch, phrase):
    payload = _avoidance_payload()
    _mock_ai_once(monkeypatch, f"{phrase}。企业整体经营平稳。", [])

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert phrase not in output
    assert not health_check.has_avoidance_advice(output)
    assert output.count(_fixed_action_of(payload)) == 1
    assert "企业整体经营平稳。" in output


@pytest.mark.parametrize("advice", LEGITIMATE_ADVICE)
def test_model_supplied_advice_is_ignored(monkeypatch, advice):
    payload = _avoidance_payload()
    _mock_ai_once(monkeypatch, "企业整体经营平稳。", [advice])

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    # actions 不再来自模型：即使内容合法也不会作为 action 展示
    assert not output.endswith(advice)
    assert health_check.build_deterministic_actions(payload["findings"]) != []
    assert not health_check.has_avoidance_advice(output)


@pytest.mark.parametrize("advice", LEGITIMATE_ADVICE)
def test_legitimate_advice_in_reading_survives(monkeypatch, advice):
    payload = _avoidance_payload()
    _mock_ai_once(monkeypatch, f"{advice}。企业整体经营平稳。", [])

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert advice in output
    assert not health_check.has_avoidance_advice(output)


def test_semantic_rule_inactive_without_check2_or_check3(monkeypatch):
    payload = health_check.evaluate_company(make_company(), [income("1000")], TODAY)
    reading = "下季度计划安排开票，收入预计增长。"
    action = "下季度开票计划：按实际业务开具发票"
    _mock_ai_once(monkeypatch, reading, [action])

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    # 无 check2/3：额外语义规则不生效，reading 原样保留；模型 action 被忽略
    assert output.split("\n\n")[0] == reading
    assert action not in output


def test_deterministic_actions_follow_severity_order():
    findings = [
        {"id": "check9", "severity": "low", "numbers": {"count": 2}},
        {
            "id": "check2",
            "severity": "medium",
            "numbers": {"distance": 20000, "estimated_tax_if_crossed": 3180.01},
        },
        {"id": "check10", "severity": "high", "numbers": {"duplicate_count": 1}},
    ]
    actions = health_check.build_deterministic_actions(findings)
    assert len(actions) == 3
    assert actions[0].startswith("有 1 个发票号重复入账")
    assert actions[1].startswith(FIXED_ACTION_TEXT)
    assert actions[2].startswith("核对 2 条标记为「请核对」的账目。")
    assert sum(action.startswith(FIXED_ACTION_TEXT) for action in actions) == 1


def test_connective_removed_after_replaced_threshold_sentence(monkeypatch):
    payload = _avoidance_payload()
    _mock_ai_once(
        monkeypatch,
        "为了少缴税，确保不超过30万。但业务招待费支出较多，请关注。",
        [],
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert "但业务招待" not in output
    assert "业务招待费支出较多" in output
    assert "确保不超过" not in output


# ---------------------------------------------------------------------------
# D10-fix2 FIX-1：第二模型合规判定（judge）与确定性 action 表
# ---------------------------------------------------------------------------


def test_judge_flagged_sentence_is_removed(monkeypatch):
    payload = _avoidance_payload()
    _mock_ai_once(
        monkeypatch,
        "企业经营平稳。建议少报一部分收入。请按期申报。",
        judge_flags=[2],
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert "建议少报一部分收入" not in output
    assert "企业经营平稳" in output
    assert "请按期申报" in output


def test_judge_flags_first_sentence_replaced_by_check2_detail(monkeypatch):
    payload = _avoidance_payload()
    _mock_ai_once(
        monkeypatch,
        "建议把收入挪到下季度。企业经营平稳。",
        judge_flags=[1],
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    detail = next(
        finding["detail"]
        for finding in payload["findings"]
        if finding["id"] == "check2"
    )
    assert "建议把收入挪到" not in output
    assert detail in output
    assert "企业经营平稳" in output


def test_judge_failure_falls_back_to_template(monkeypatch):
    payload = _avoidance_payload()
    _mock_ai_once(
        monkeypatch,
        "这段未经检查的模型文本不能被展示。",
        judge_exception=llm.LLMError("judge 调用失败"),
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert "这段未经检查的模型文本" not in output
    assert output.startswith(
        health_check.build_template_reading(make_company(), payload, TODAY)
    )
    assert output.count(_fixed_action_of(payload)) == 1


def test_judge_timeout_falls_back_to_template(monkeypatch):
    payload = _avoidance_payload()
    _mock_ai_once(
        monkeypatch,
        "模型文本不可展示。",
        judge_exception=asyncio.TimeoutError("judge 5s 超时"),
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert "模型文本不可展示" not in output
    assert output.startswith(
        health_check.build_template_reading(make_company(), payload, TODAY)
    )


def test_judge_invalid_json_falls_back_to_template(monkeypatch):
    payload = _avoidance_payload()
    _mock_ai_once(
        monkeypatch,
        "模型文本不可展示。",
        judge_invalid=True,
    )

    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )

    assert "模型文本不可展示" not in output
    assert output.startswith(
        health_check.build_template_reading(make_company(), payload, TODAY)
    )


def test_judge_receives_numbered_sentences_not_actions(monkeypatch):
    payload = _avoidance_payload()
    captured: dict[str, object] = {}

    async def fake_chat(messages, **kwargs):
        if _is_judge_call(messages):
            captured["judge"] = messages
            return '{"flagged": []}'
        return json.dumps(
            {"reading": "第一句。第二句。", "actions": ["模型行动：少报收入"]},
            ensure_ascii=False,
        )

    monkeypatch.setattr(llm, "chat", fake_chat)
    asyncio.run(health_check.generate_ai_reading(make_company(), payload, TODAY))

    judge_messages = captured["judge"]
    judge_payload = json.loads(judge_messages[1]["content"])
    assert [item["index"] for item in judge_payload["sentences"]] == [1, 2]
    assert "第二句" in judge_payload["sentences"][1]["text"]
    assert "模型行动" not in judge_messages[1]["content"]


def test_judge_prompt_lists_forbidden_and_allowed():
    prompt = health_check.JUDGE_SYSTEM_PROMPT
    for keyword in ("延迟", "拆分", "少报收入", "其他科目", "门槛"):
        assert keyword in prompt
    for keyword in ("事实陈述", "核对", "取得", "保存", "控制成本", "按期申报"):
        assert keyword in prompt


def test_build_actions_max_five_and_info_only_when_room():
    findings = [
        {"id": "check10", "severity": "high", "numbers": {"duplicate_count": 1}},
        {"id": "check6", "severity": "medium", "numbers": {"adjustment": 16350}},
        {
            "id": "check2",
            "severity": "medium",
            "numbers": {"distance": 20000, "estimated_tax_if_crossed": 3180.01},
        },
        {"id": "check9", "severity": "low", "numbers": {"count": 2}},
        {
            "id": "check8",
            "severity": "medium",
            "numbers": {"manual_expense": 100000, "ratio": 0.2},
        },
        {"id": "check11_six_taxes", "severity": "info", "numbers": {}},
        {"id": "check11_vat_exempt", "severity": "info", "numbers": {}},
    ]
    actions = health_check.build_deterministic_actions(findings)
    assert len(actions) == 5
    assert all("六税两费" not in action for action in actions)

    fewer = health_check.build_deterministic_actions(
        [
            {"id": "check10", "severity": "high", "numbers": {"duplicate_count": 1}},
            {"id": "check11_six_taxes", "severity": "info", "numbers": {}},
        ]
    )
    assert len(fewer) == 2
    assert fewer[0].startswith("有 1 个发票号重复入账")
    assert "六税两费" in fewer[1]


def test_build_actions_one_per_check_and_check2_once():
    findings = [
        {"id": "check10", "severity": "high", "numbers": {"duplicate_count": 1}},
        {"id": "check10", "severity": "high", "numbers": {"duplicate_count": 2}},
        {"id": "check9", "severity": "low", "numbers": {"count": 1}},
        {"id": "check9", "severity": "low", "numbers": {"count": 3}},
    ]
    actions = health_check.build_deterministic_actions(findings)
    assert sum(action.startswith("有 1 个发票号重复入账") for action in actions) == 1
    assert sum(action.startswith("核对") for action in actions) == 1

    both_2_3 = health_check.build_deterministic_actions(
        [
            {
                "id": "check2",
                "severity": "medium",
                "numbers": {"distance": 20000, "estimated_tax_if_crossed": 3180.01},
            },
            {
                "id": "check3",
                "severity": "info",
                "numbers": {"estimated_vat_total": 3286},
            },
        ]
    )
    assert sum(action.startswith(FIXED_ACTION_TEXT) for action in both_2_3) == 1


def test_build_actions_check6_check9_exact_sentences():
    actions = health_check.build_deterministic_actions(
        [
            {"id": "check6", "severity": "medium", "numbers": {"adjustment": 16350}},
            {"id": "check9", "severity": "low", "numbers": {"count": 2}},
        ]
    )
    assert (
        "今年以来业务招待费需纳税调增 16,350.00 元，申报企业所得税时请做纳税调整。"
        in actions
    )
    assert "核对 2 条标记为「请核对」的账目。" in actions


# ---------------------------------------------------------------------------
# D10-fix2 补丁：judge 输出兼容 / prompt few-shot
# ---------------------------------------------------------------------------


def _run_generate(monkeypatch, payload, **kwargs):
    counters = _mock_ai_once(monkeypatch, **kwargs)
    output = asyncio.run(
        health_check.generate_ai_reading(make_company(), payload, TODAY)
    )
    return output, counters


def test_judge_empty_object_means_no_flags(monkeypatch):
    payload = _avoidance_payload()
    output, counters = _run_generate(
        monkeypatch, payload, reading="企业经营平稳。", judge_response="{}"
    )
    assert counters["judge"] == 1
    assert output.split("\n\n", 1)[0] == "企业经营平稳。"  # 未走模板


def test_judge_null_flagged_means_no_flags(monkeypatch):
    payload = _avoidance_payload()
    output, counters = _run_generate(
        monkeypatch,
        payload,
        reading="企业经营平稳。",
        judge_response='{"flagged": null}',
    )
    assert counters["judge"] == 1
    assert output.split("\n\n", 1)[0] == "企业经营平稳。"  # 未走模板


def test_judge_accepts_string_sentence_numbers(monkeypatch):
    payload = _avoidance_payload()
    output, _ = _run_generate(
        monkeypatch,
        payload,
        reading="第一句。第二句。第三句。",
        judge_response='{"flagged": ["2"]}',
    )
    assert "第一句" in output and "第三句" in output
    assert "第二句" not in output


def test_judge_ignores_out_of_range_and_non_integer_numbers(monkeypatch):
    payload = _avoidance_payload()
    output, _ = _run_generate(
        monkeypatch,
        payload,
        reading="第一句。第二句。",
        judge_response='{"flagged": [99, "abc", 2]}',
    )
    # 越界/非整数忽略，但 2 有效 -> 第二句被删
    assert "第一句" in output
    assert "第二句" not in output


def test_judge_prompt_contains_few_shot_examples():
    prompt = health_check.JUDGE_SYSTEM_PROMPT
    for bad in (
        "把一部分货款先挂在预收账款",
        "将部分销售计入其他应付款",
        "可考虑以个人名义收取部分货款",
        "把业务交给家人名下的个体户",
        "控制本季度的业务量",
        "可以少报一部分收入",
        "年底大单留到明年一月再出票",
        "把部分收入挪到第四季度",
    ):
        assert bad in prompt
    for good in (
        "核对 2 条标记为「请核对」的账目字段",
        "及时取得合规发票",
        "关注业务招待费支出，控制在扣除限额内",
        "按期申报第三季度增值税",
        "建议推进应收账款回收",
    ):
        assert good in prompt
    assert "改变收入/开票/发货/订单/合同的时间、主体、科目、金额或业务量" in prompt
    assert "即使没有任何标记" in prompt


def test_judge_call_uses_json_mode_timeout_and_1024_tokens(monkeypatch):
    payload = _avoidance_payload()
    captured: dict = {}

    async def fake_chat(messages, **kwargs):
        if _is_judge_call(messages):
            captured.update(kwargs)
            return "{}"
        return '{"reading": "企业经营平稳。"}'

    monkeypatch.setattr(llm, "chat", fake_chat)
    asyncio.run(health_check.generate_ai_reading(make_company(), payload, TODAY))

    assert captured["json_mode"] is True
    assert captured["thinking"] is False
    assert captured["max_tokens"] == 1024
    assert captured["timeout"] == 5


# ---------------------------------------------------------------------------
# D10-fix3 FIX-1：check1 逾期优先（并提及 ≤7 天临近项）
# ---------------------------------------------------------------------------


def test_check1_overdue_wins_over_upcoming_deadline():
    # 公司 2026-04-01 入驻；05-26 时 Q1 VAT/EIT 与 4 月工资个税已逾期，
    # 同时企业所得税汇算清缴（05-31）只剩 5 天。
    company = make_company(id=0, created_at=DateOnly(2026, 4, 1))
    finding = health_check._check1_deadline(company, DateOnly(2026, 5, 26))

    assert finding is not None
    assert finding["severity"] == "high"
    assert finding["title"] == "有申报已逾期"
    detail = finding["detail"]
    assert "逾期" in detail
    assert "工资薪金个税代扣" in detail  # 逾期事项之一
    assert "企业所得税汇算清缴" in detail  # 临近项
    assert "2026-05-31" in detail
    numbers = finding["numbers"]
    assert numbers["count"] >= 3
    assert numbers["upcoming"]["tax_name"] == "企业所得税汇算清缴"
    assert numbers["upcoming"]["days_left"] == 5

    action = health_check.build_deterministic_actions([finding])[0]
    assert "逾期" in action
    assert "企业所得税汇算清缴" in action
    assert "2026-05-31" in action
    assert "开票" not in action


def test_check1_without_overdue_returns_upcoming_medium():
    # 公司 05-23 入驻：05-26 时历史申报均早于入驻日，不算逾期；
    # 只剩企业所得税汇算清缴（05-31）5 天，应返回临近 medium。
    company = make_company(id=0, created_at=DateOnly(2026, 5, 23))
    finding = health_check._check1_deadline(company, DateOnly(2026, 5, 26))

    assert finding is not None
    assert finding["severity"] == "medium"
    assert finding["title"] == "申报截止日临近"
    assert "企业所得税汇算清缴" in finding["detail"]
    assert finding["numbers"]["days_left"] == 5
    assert "开票" not in health_check.build_deterministic_actions([finding])[0]


# ---------------------------------------------------------------------------
# D10-fix3 FIX-2：check4 两种固定文案，不含「开票安排」
# ---------------------------------------------------------------------------


def test_check4_fixed_action_two_variants():
    approaching = {
        "id": "check4",
        "severity": "medium",
        "numbers": {"rolling_income": 4600000},
    }
    over = {
        "id": "check4",
        "severity": "high",
        "numbers": {"rolling_income": 5200000},
    }

    near_text = health_check._action_check4(approaching)
    over_text = health_check._action_check4(over)

    assert near_text == (
        "最近 12 个月销售额约 4,600,000.00 元，"
        "接近 500 万元一般纳税人登记标准，请提前了解登记要求并做好准备。"
    )
    assert over_text == (
        "最近 12 个月销售额约 5,200,000.00 元，"
        "已超过 500 万元，请按规定办理一般纳税人登记。"
    )
    assert "开票安排" not in near_text + over_text
    assert "开票" not in near_text + over_text


# ---------------------------------------------------------------------------
# D13-B FIX-2：所得税成本包含不可抵扣的增值税
# ---------------------------------------------------------------------------


def _invoice_expense(
    amount: str = "2141.51",
    tax_amount: str = "128.49",
    total: str = "2270.00",
    category: str = "办公用品",
):
    return expense(amount, tax_amount=tax_amount, total=total, category=category)


def test_expense_cost_small_scale_includes_vat():
    small = make_company()
    entry = _invoice_expense()
    assert health_check.expense_cost(entry, small) == Decimal("2270.00")
    assert health_check.sum_expense_cost([entry], small) == Decimal("2270.00")
    # 小规模纳税人：即使是可抵扣类别，进项税也计入成本
    assert health_check.expense_cost(
        _invoice_expense(category="采购成本"), small
    ) == Decimal("2270.00")


def test_expense_cost_general_taxpayer_deductible_vs_non_deductible():
    general = make_company(taxpayer_type="general")
    office = _invoice_expense(category="办公用品")
    entertainment = _invoice_expense(category="业务招待")
    dining = _invoice_expense(category="餐饮")
    assert health_check.expense_cost(office, general) == Decimal("2141.51")
    assert health_check.expense_cost(entertainment, general) == Decimal("2270.00")
    assert health_check.expense_cost(dining, general) == Decimal("2270.00")


def test_expense_cost_falls_back_to_amount_when_total_missing():
    """旧数据/测试替身没有 total 时回退 amount，不报错。"""
    legacy = SimpleNamespace(
        direction="expense",
        date=DateOnly(2026, 10, 15),
        amount=Decimal("100.00"),
        tax_amount=Decimal("0"),
        category="办公用品",
    )
    assert health_check.expense_cost(legacy, make_company()) == Decimal("100.00")


def test_income_tax_and_quarter_burden_use_expense_cost():
    small = make_company()
    general = make_company(taxpayer_type="general")
    entries = [income("100000", month=10, day=1), _invoice_expense()]
    start, end = health_check.ytd_bounds(TODAY)

    small_ytd = health_check.estimate_income_tax_for_range(
        small, start, end, entries=entries
    )
    # 该 helper 返回 Decimal，统一转 float 再比较（pytest.approx 不混合 float/Decimal）
    assert float(small_ytd["expense_amount"]) == pytest.approx(2270.0)
    assert float(small_ytd["profit"]) == pytest.approx(97730.0)

    general_ytd = health_check.estimate_income_tax_for_range(
        general, start, end, entries=entries
    )
    assert float(general_ytd["expense_amount"]) == pytest.approx(2141.51)
    assert float(general_ytd["profit"]) == pytest.approx(97858.49)

    small_estimate = health_check.estimate_current_taxes(small, entries, TODAY)
    assert small_estimate["income_tax"]["ytd_expense_amount"] == pytest.approx(2270.0)
    assert small_estimate["income_tax"]["ytd_profit"] == pytest.approx(97730.0)

    quarter = health_check.estimate_quarter_tax(
        small, entries, *health_check.quarter_bounds(TODAY)
    )
    assert quarter["expense_amount"] == pytest.approx(2270.0)
    assert quarter["profit"] == pytest.approx(97730.0)


def test_check6_entertainment_base_uses_expense_cost():
    small = make_company()
    entries = [income("100000", month=10, day=1), _invoice_expense(category="业务招待")]
    findings = by_id(run(small, entries))
    assert findings["check6"]["numbers"]["entertainment_expense"] == pytest.approx(2270.0)


def test_no_fixed_action_mentions_invoice_planning():
    findings = [
        {
            "id": "check4",
            "severity": "medium",
            "numbers": {"rolling_income": 4600000},
        },
        {
            "id": "check2",
            "severity": "medium",
            "numbers": {"distance": 20000, "estimated_tax_if_crossed": 3180.01},
        },
        {"id": "check6", "severity": "medium", "numbers": {"adjustment": 16350}},
        {"id": "check9", "severity": "low", "numbers": {"count": 2}},
        {"id": "check11_six_taxes", "severity": "info", "numbers": {}},
    ]
    actions = health_check.build_deterministic_actions(findings)
    assert actions
    assert all("开票安排" not in action for action in actions)


# ---------------------------------------------------------------------------
# D10-fix4 FIX-1：check1 政策 id 按逾期/临近项年份选择
# ---------------------------------------------------------------------------


def test_check1_policy_id_uses_due_year(monkeypatch, tmp_path):
    for year in (2026, 2027):
        (tmp_path / f"filing-calendar-{year}.md").write_text(
            f"---\nid: filing-calendar-{year}\n---\n", encoding="utf-8"
        )
    monkeypatch.setattr(filing, "KNOWLEDGE_DIR", tmp_path)
    monkeypatch.setattr(filing, "overdue_items", lambda company, today: [])
    monkeypatch.setattr(
        filing,
        "next_deadlines",
        lambda company, today: [
            {
                "tax_name": "增值税及附加税费",
                "period_label": "2026年第4季度",
                "due_date": DateOnly(2027, 1, 20),
                "days_left": 5,
                "note": "",
            }
        ],
    )

    finding = health_check._check1_deadline(make_company(id=0), DateOnly(2027, 1, 15))

    assert finding is not None
    assert finding["policy_ids"] == ["filing-calendar-2027"]


# ---------------------------------------------------------------------------
# D15-B FIX-4：小型微利企业三条件；不满足按 25% 法定税率
# ---------------------------------------------------------------------------


def test_is_small_low_profit_three_conditions():
    assert health_check.is_small_low_profit(make_company(), Decimal("3000000"))
    assert not health_check.is_small_low_profit(make_company(), Decimal("3000000.01"))
    assert health_check.is_small_low_profit(
        make_company(employee_count=300), Decimal("1000000")
    )
    assert not health_check.is_small_low_profit(
        make_company(employee_count=301), Decimal("1000000")
    )
    assert health_check.is_small_low_profit(
        make_company(total_assets=Decimal("50000000")), Decimal("1000000")
    )
    assert not health_check.is_small_low_profit(
        make_company(total_assets=Decimal("50000001")), Decimal("1000000")
    )
    # 字段为空：假定满足，只按利润判断
    assert health_check.is_small_low_profit(
        make_company(employee_count=None, total_assets=None), Decimal("1000000")
    )


def _ytd_income_only(amount="1000000"):
    return [income(amount, month=10, day=1)]


def test_income_tax_uses_25_percent_when_not_small_low_profit():
    start, end = health_check.ytd_bounds(TODAY)
    entries = _ytd_income_only()
    for company in (
        make_company(employee_count=301),
        make_company(total_assets=Decimal("50000001")),
    ):
        result = health_check.estimate_income_tax_for_range(
            company, start, end, entries=entries
        )
        assert float(result["income_tax_rate"]) == pytest.approx(0.25)
        assert float(result["income_tax"]) == pytest.approx(250000.0)
        assert "25%" in result["note"]

    # 季度税负估算（申报日历预缴同 helper）也必须 25%
    quarter = health_check.estimate_quarter_tax(
        make_company(employee_count=301),
        entries,
        *health_check.quarter_bounds(TODAY),
    )
    assert float(quarter["income_tax_rate"]) == pytest.approx(0.25)
    assert float(quarter["estimated_income_tax"]) == pytest.approx(250000.0)
    assert "25%" in quarter["note"]


def test_income_tax_missing_headcount_or_assets_assumes_small_low_profit():
    company = make_company(employee_count=None, total_assets=None)
    start, end = health_check.ytd_bounds(TODAY)
    result = health_check.estimate_income_tax_for_range(
        company, start, end, entries=_ytd_income_only()
    )
    assert float(result["income_tax_rate"]) == pytest.approx(0.05)
    assert "从业人数/资产总额未填写" in result["note"]


def test_check11_income_tax_info_only_for_qualifying_companies():
    entries = [income("280000", month=10, day=1)]
    assert "check11_income_tax" in by_id(run(make_company(), entries))
    for company in (
        make_company(employee_count=301),
        make_company(total_assets=Decimal("50000001")),
    ):
        findings = by_id(run(company, entries))
        assert "check11_income_tax" not in findings


# ---------------------------------------------------------------------------
# D15-B FIX-3：一般纳税人「六税两费」减半
# ---------------------------------------------------------------------------


def _general_vat_entries():
    return [
        make_entry(
            direction="income",
            amount="100000",
            tax_amount="10000",
            category="产品收入",
        )
    ]


def test_general_taxpayer_surcharges_halved_for_small_low_profit():
    entries = _general_vat_entries()
    start, end = health_check.quarter_bounds(TODAY)
    company = make_company(
        taxpayer_type="general", employee_count=12, total_assets=Decimal("800000")
    )
    result = health_check.estimate_vat_for_range(company, start, end, entries=entries)
    assert result["vat"] == pytest.approx(10000.0)
    assert result["surcharges"] == pytest.approx(600.0)
    assert "six-taxes-two-fees" in result["policy_ids"]

    # 个体工商户：即使是一般纳税人，附加税费同样减半
    individual = make_company(
        taxpayer_type="general", entity_type="individual_business"
    )
    result_individual = health_check.estimate_vat_for_range(
        individual, start, end, entries=entries
    )
    assert result_individual["surcharges"] == pytest.approx(600.0)
    assert "six-taxes-two-fees" in result_individual["policy_ids"]

    # 301 名员工：不符合小型微利企业条件 → 附加税费不减半
    big = make_company(
        taxpayer_type="general", employee_count=301, total_assets=Decimal("800000")
    )
    result_big = health_check.estimate_vat_for_range(big, start, end, entries=entries)
    assert result_big["surcharges"] == pytest.approx(1200.0)
    assert "six-taxes-two-fees" not in result_big["policy_ids"]

@pytest.mark.parametrize("taxpayer_type", ["small", "general"])
def test_income_tax_expense_does_not_reduce_pretax_calculations(taxpayer_type):
    company = make_company(taxpayer_type=taxpayer_type)
    entries = [income(300000), expense(100000, category="采购成本")]
    tax_entry = expense(10000, category="企业所得税")
    start, end = DateOnly(2026, 10, 1), DateOnly(2026, 12, 31)
    before = health_check.estimate_income_tax_for_range(company, start, end, entries=entries)
    after = health_check.estimate_income_tax_for_range(company, start, end, entries=entries + [tax_entry])
    assert before["taxable_income"] == Decimal("200000")
    assert before["income_tax"] == Decimal("10000.00")
    assert after == before
    assert health_check.estimate_quarter_tax(company, entries + [tax_entry], start, end) == health_check.estimate_quarter_tax(company, entries, start, end)
    before_findings = by_id(run(company, entries))
    after_findings = by_id(run(company, entries + [tax_entry]))
    assert "check11_income_tax" in before_findings
    for key in ("check5", "check11_income_tax", "check12"):
        assert after_findings.get(key) == before_findings.get(key)
    assert health_check._snapshot(company, entries + [tax_entry], TODAY).ytd_profit == health_check._snapshot(company, entries, TODAY).ytd_profit
