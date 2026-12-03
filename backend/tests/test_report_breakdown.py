"""D18-A：/api/report/breakdown 收支统计测试（虚构数据；demo 用合成 seed）。"""

from __future__ import annotations

import importlib.util
from datetime import date as DateOnly

import pytest
from sqlmodel import Session, select

from app.services.legal import LEGAL_VERSION
from app.config import BACKEND_DIR
from app.db import engine
from app.models import Company, LedgerEntry, User
from app.services import health_check

PASSWORD = "password123"
COMPANY_TAX_ID = "91310000MA1FL0QH8X"
OTHER_TAX_ID = "91320000MA2N7XYZ3K"
START = "2026-10-01"
END = "2026-10-31"


def register(client, username: str, *, taxpayer_type: str = "small") -> dict[str, str]:
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json={
            "name": "上海测试贸易有限公司",
            "short_name": "测试贸易",
            "taxpayer_type": taxpayer_type,
            "industry": "批发零售",
            "region": "上海市",
            "tax_id": COMPANY_TAX_ID,
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def add_entry(
    client,
    headers,
    *,
    direction: str,
    category: str,
    amount: float,
    tax_amount: float = 0,
    total: float | None = None,
    date: str = "2026-10-15",
    counterparty_name: str = "",
    counterparty_tax_id: str = "",
    source: str = "manual",
    invoice_number: str | None = None,
    expense_detail: str | None = None,
) -> dict:
    payload = {
        "direction": direction,
        "date": date,
        "counterparty_name": counterparty_name,
        "counterparty_tax_id": counterparty_tax_id,
        "amount": amount,
        "tax_rate": 0,
        "tax_amount": tax_amount,
        "total": amount + tax_amount if total is None else total,
        "category": category,
        "source": source,
        "invoice_number": invoice_number,
    }
    if expense_detail is not None:
        payload["expense_detail"] = expense_detail
    response = client.post("/api/ledger", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def breakdown(client, headers, **params):
    query = {"direction": "income", "dimension": "category", "start": START, "end": END}
    query.update(params)
    return client.get("/api/report/breakdown", params=query, headers=headers)


def _items_by_name(body) -> dict[str, dict]:
    return {item["name"]: item for item in body["items"]}


def test_breakdown_income_by_category_and_counterparty(client):
    headers = register(client, "breakdown_income")
    add_entry(
        client,
        headers,
        direction="income",
        category="产品收入",
        amount=1000,
        date="2026-10-01",
        counterparty_name="客户甲",
        counterparty_tax_id=OTHER_TAX_ID,
    )
    add_entry(
        client,
        headers,
        direction="income",
        category="产品收入",
        amount=500,
        date="2026-10-05",
        counterparty_name="客户甲公司",
        counterparty_tax_id=OTHER_TAX_ID,
    )
    add_entry(
        client,
        headers,
        direction="income",
        category="租赁收入",
        amount=300,
        date="2026-10-06",
        counterparty_name="客户乙",
    )
    add_entry(
        client,
        headers,
        direction="income",
        category="其他收入",
        amount=200,
        date="2026-10-07",
    )

    category_body = breakdown(client, headers).json()
    assert category_body["direction"] == "income"
    assert category_body["dimension"] == "category"
    assert category_body["start"] == START and category_body["end"] == END
    assert "不含税" in category_body["basis"]
    assert category_body["total"] == pytest.approx(2000.0)
    assert category_body["count"] == 4
    names = [item["name"] for item in category_body["items"]]
    assert names == ["产品收入", "租赁收入", "其他收入"]
    assert category_body["items"][0]["amount"] == pytest.approx(1500.0)
    assert category_body["items"][0]["share"] == pytest.approx(0.75)
    assert category_body["items"][1]["share"] == pytest.approx(0.15)
    assert category_body["items"][2]["share"] == pytest.approx(0.10)
    assert category_body["others"] == {"amount": 0.0, "count": 0}

    # 分类维度忽略 limit
    category_limit = breakdown(client, headers, dimension="category", limit=1).json()
    assert len(category_limit["items"]) == 3
    assert category_limit["others"] == {"amount": 0.0, "count": 0}

    counterparty_body = breakdown(
        client, headers, dimension="counterparty", limit=2
    ).json()
    assert counterparty_body["basis"] == category_body["basis"]
    assert counterparty_body["total"] == pytest.approx(2000.0)
    assert counterparty_body["count"] == 4
    assert len(counterparty_body["items"]) == 2
    assert counterparty_body["items"][0]["amount"] == pytest.approx(1500.0)
    assert counterparty_body["items"][0]["count"] == 2
    # 同一税号取最近一次非空名称
    assert counterparty_body["items"][0]["name"] == "客户甲公司"
    assert counterparty_body["items"][1]["name"] == "客户乙"
    assert counterparty_body["others"] == {"amount": 200.0, "count": 1}
    assert counterparty_body["items"][0]["share"] == pytest.approx(0.75)


def test_breakdown_small_scale_expense_uses_tax_inclusive_cost(client):
    headers = register(client, "breakdown_small_expense")
    add_entry(
        client,
        headers,
        direction="expense",
        category="采购成本",
        amount=100,
        tax_amount=13,
        total=113,
        counterparty_name="供应商甲",
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="采购成本",
        amount=200,
        tax_amount=26,
        total=226,
        counterparty_name="供应商甲",
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="业务招待",
        amount=300,
        tax_amount=39,
        total=339,
        counterparty_name="餐厅乙",
    )

    body = breakdown(client, headers, direction="expense").json()

    assert "小规模" in body["basis"]
    assert body["total"] == pytest.approx(678.0)  # 113+226+339（小规模含税成本）
    items = _items_by_name(body)
    assert items["采购成本"]["amount"] == pytest.approx(339.0)
    assert items["采购成本"]["total"] == pytest.approx(339.0)
    assert items["采购成本"]["count"] == 2
    assert items["业务招待"]["amount"] == pytest.approx(339.0)
    assert items["采购成本"]["share"] == pytest.approx(0.5)
    assert items["业务招待"]["share"] == pytest.approx(0.5)


def test_breakdown_general_taxpayer_cost_basis_and_counterparty_grouping(client):
    headers = register(client, "breakdown_general_expense", taxpayer_type="general")
    add_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        amount=100,
        tax_amount=13,
        total=113,
        date="2026-10-01",
        counterparty_name="甲公司",
        counterparty_tax_id=OTHER_TAX_ID,
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        amount=300,
        tax_amount=39,
        total=339,
        date="2026-10-05",
        counterparty_name="甲公司（新）",
        counterparty_tax_id=OTHER_TAX_ID,
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="业务招待",
        amount=200,
        tax_amount=26,
        total=226,
        date="2026-10-06",
        counterparty_name="甲公司",
        counterparty_tax_id=OTHER_TAX_ID,
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="餐饮",
        amount=50,
        tax_amount=6.5,
        total=56.5,
        date="2026-10-07",
        counterparty_name="餐厅乙",
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        amount=100,
        tax_amount=13,
        total=113,
        date="2026-10-08",
        counterparty_name="甲公司",
    )

    category_body = breakdown(client, headers, direction="expense").json()
    # 一般纳税人：办公用品按不含税 100+300+100=500；业务招待/餐饮按含税
    assert category_body["total"] == pytest.approx(782.5)
    category_items = _items_by_name(category_body)
    assert category_items["办公用品"]["amount"] == pytest.approx(500.0)
    assert category_items["办公用品"]["total"] == pytest.approx(565.0)
    assert category_items["业务招待"]["amount"] == pytest.approx(226.0)
    assert category_items["餐饮"]["amount"] == pytest.approx(56.5)

    counterparty_body = breakdown(
        client, headers, direction="expense", dimension="counterparty", limit=2
    ).json()
    assert counterparty_body["total"] == pytest.approx(782.5)
    assert len(counterparty_body["items"]) == 2
    # 同税号 3 笔按最近名称显示，成本 100+300+226=626
    first = counterparty_body["items"][0]
    assert first["name"] == "甲公司"
    assert first["count"] == 3
    assert first["amount"] == pytest.approx(626.0)
    assert counterparty_body["others"] == {"amount": 56.5, "count": 1}


def test_breakdown_empty_range_and_validation(client):
    headers = register(client, "breakdown_validation")
    empty = breakdown(
        client, headers, start="2026-01-01", end="2026-01-31"
    )
    assert empty.status_code == 200
    body = empty.json()
    assert body["total"] == 0.0
    assert body["count"] == 0
    assert body["items"] == []
    assert body["others"] == {"amount": 0.0, "count": 0}

    bad_date = breakdown(client, headers, start="2026-13-01")
    assert bad_date.status_code == 422
    assert "YYYY-MM-DD" in bad_date.json()["detail"]

    inverted = breakdown(client, headers, start="2026-10-20", end="2026-10-01")
    assert inverted.status_code == 422
    assert "开始日期" in inverted.json()["detail"] or "结束日期" in inverted.json()["detail"]

    too_long = breakdown(client, headers, start="2019-01-01", end="2024-01-02")
    assert too_long.status_code == 422
    assert "5 年" in too_long.json()["detail"]

    exactly_five = breakdown(client, headers, start="2019-01-01", end="2024-01-01")
    assert exactly_five.status_code == 200

    bad_limit = breakdown(
        client, headers, dimension="counterparty", limit=51
    )
    assert bad_limit.status_code == 422
    assert "limit" in bad_limit.json()["detail"]


def test_breakdown_is_company_isolated(client):
    owner = register(client, "breakdown_iso_owner")
    stranger = register(client, "breakdown_iso_stranger")
    add_entry(
        client,
        owner,
        direction="income",
        category="产品收入",
        amount=1234,
        counterparty_name="仅本公司客户",
    )

    own = breakdown(client, owner).json()
    other = breakdown(client, stranger).json()
    assert own["total"] == pytest.approx(1234.0)
    assert own["count"] == 1
    assert other["total"] == 0.0
    assert other["count"] == 0
    assert other["items"] == []


def test_breakdown_expense_by_subject_and_ledger_subject_filter(client):
    """ALGO-4：统计卡片按准则科目汇总，并可直接跳转台账科目筛选。"""
    headers = register(client, "breakdown_subject")
    add_entry(
        client,
        headers,
        direction="expense",
        category="采购成本",
        amount=100,
        tax_amount=13,
        total=113,
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="业务招待",
        amount=50,
        tax_amount=3,
        total=53,
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="房租物业",
        amount=30,
    )
    add_entry(
        client,
        headers,
        direction="income",
        category="产品收入",
        amount=200,
    )

    body = breakdown(
        client, headers, direction="expense", dimension="subject"
    ).json()
    assert body["dimension"] == "subject"
    assert body["total"] == pytest.approx(196.0)
    assert [item["name"] for item in body["items"]] == [
        "主营业务成本",
        "销售费用",
        "管理费用",
    ]
    assert body["items"][0]["amount"] == pytest.approx(113.0)
    assert body["items"][1]["amount"] == pytest.approx(53.0)
    assert body["items"][2]["amount"] == pytest.approx(30.0)

    ledger_body = client.get(
        "/api/ledger?start=2026-10-01&end=2026-10-31&subject=销售费用",
        headers=headers,
    ).json()
    assert [item["category"] for item in ledger_body["items"]] == ["业务招待"]
    assert ledger_body["totals"]["expense"] == pytest.approx(53.0)


def _load_seed_module():
    path = BACKEND_DIR / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_d18_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_demo_breakdowns_and_health_unchanged(client):
    seed = _load_seed_module()
    seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))

    login = client.post(
        "/api/auth/login", json={"username": "demo", "password": "demo-pass-123"}
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    income = breakdown(
        client,
        headers,
        direction="income",
        dimension="category",
        start="2026-01-01",
        end="2026-12-31",
    ).json()
    assert income["total"] == pytest.approx(730000.0)
    assert len(income["items"]) == 1
    # D27：demo 企业为批发零售，收入分类是行业列表第一项「商品销售收入」
    assert income["items"][0]["name"] == "商品销售收入"
    assert income["items"][0]["amount"] == pytest.approx(730000.0)

    expense = breakdown(
        client,
        headers,
        direction="expense",
        dimension="category",
        start="2026-01-01",
        end="2026-12-31",
    ).json()
    assert expense["total"] == pytest.approx(510000.0)
    assert sum(item["amount"] for item in expense["items"]) == pytest.approx(510000.0)

    # D18-fix1 FIX-4：同一虚构对方单位只有一个税号，按对方单位统计不拆行
    expense_counterparties = breakdown(
        client,
        headers,
        direction="expense",
        dimension="counterparty",
        start="2026-01-01",
        end="2026-12-31",
    ).json()
    assert [item["name"] for item in expense_counterparties["items"]] == [
        "杭州测试供应商有限公司"
    ]
    assert expense_counterparties["items"][0]["amount"] == pytest.approx(510000.0)

    income_counterparties = breakdown(
        client,
        headers,
        direction="income",
        dimension="counterparty",
        start="2026-01-01",
        end="2026-12-31",
    ).json()
    assert [item["name"] for item in income_counterparties["items"]] == [
        "杭州测试客户有限公司"
    ]

    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == "demo")).first()
        company = session.exec(select(Company).where(Company.user_id == user.id)).first()
        # D20：demo 在杭州市区，档次显式存库（不依赖文本推断）
        assert company.city_tier == "urban"
        entries = health_check.list_company_entries(session, int(company.id))
        assert {entry.category for entry in entries if entry.direction == "income"} == {
            "商品销售收入"
        }
        assert {
            entry.counterparty_tax_id
            for entry in entries
            if entry.counterparty_name == "杭州测试客户有限公司"
        } == {"91330100MA2CUST001"}
        assert {
            entry.counterparty_tax_id
            for entry in entries
            if entry.counterparty_name == "杭州测试供应商有限公司"
        } == {"91330100MA2SUPP001"}
        payload = health_check.evaluate_company(
            company, entries, DateOnly(2026, 10, 18)
        )
    assert payload["score"] == 81
    assert payload["grade"] == "B"
    assert payload["tax_estimate"]["income_tax"]["amount"] == pytest.approx(11817.5)


# ---------------------------------------------------------------------------
# D25/D28：/api/report/breakdown 每行 invoice_count
# ---------------------------------------------------------------------------

INVOICE_NUMBER_20 = "12345678901234567890"


def test_breakdown_items_include_invoice_count(client):
    headers = register(client, "breakdown_invoice_count")
    add_entry(
        client,
        headers,
        direction="income",
        category="商品销售收入",
        amount=100,
        date="2026-10-01",
        counterparty_name="客户甲",
        source="invoice",
        invoice_number=INVOICE_NUMBER_20,
    )
    add_entry(
        client,
        headers,
        direction="income",
        category="商品销售收入",
        amount=50,
        date="2026-10-02",
        counterparty_name="客户甲",
        source="manual",
        invoice_number="87654321",
    )
    add_entry(
        client,
        headers,
        direction="income",
        category="商品销售收入",
        amount=25,
        date="2026-10-03",
        counterparty_name="客户甲",
        source="manual",
    )
    add_entry(
        client,
        headers,
        direction="income",
        category="其他收入",
        amount=75,
        date="2026-10-04",
        counterparty_name="客户乙",
        source="invoice",
    )

    body = breakdown(client, headers, direction="income", dimension="category").json()
    assert body["count"] == 4
    items = _items_by_name(body)
    assert items["商品销售收入"]["count"] == 3
    assert items["商品销售收入"]["invoice_count"] == 2
    assert items["其他收入"]["count"] == 1
    assert items["其他收入"]["invoice_count"] == 1

    people = breakdown(
        client, headers, direction="income", dimension="counterparty"
    ).json()
    assert people["items"]
    for item in people["items"]:
        assert "invoice_count" in item
        assert 0 <= item["invoice_count"] <= item["count"]


def test_breakdown_subject_items_also_have_invoice_count(client):
    headers = register(client, "breakdown_subject_invoice_count")
    add_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        amount=30,
        date="2026-10-01",
        source="invoice",
        invoice_number=INVOICE_NUMBER_20,
    )
    add_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        amount=20,
        date="2026-10-02",
        source="manual",
    )
    body = breakdown(client, headers, direction="expense", dimension="subject").json()
    assert body["items"]
    item = body["items"][0]
    assert "invoice_count" in item
    assert item["invoice_count"] <= item["count"]


# ---------------------------------------------------------------------------
# D31-B：dimension=expense_detail（报销明细，支出按所得税口径成本）
# ---------------------------------------------------------------------------


def _detail_breakdown(client, headers, **params):
    query = {
        "direction": "expense",
        "dimension": "expense_detail",
        "start": START,
        "end": END,
    }
    query.update(params)
    return client.get("/api/report/breakdown", params=query, headers=headers)


def test_breakdown_expense_detail_levels_and_missing(client):
    headers = register(client, "breakdown_detail_levels")
    add_entry(
        client, headers, direction="expense", category="其他", amount=100,
        date="2026-10-01", expense_detail="管理费用/差旅费/住宿费",
    )
    add_entry(
        client, headers, direction="expense", category="其他", amount=200,
        date="2026-10-02", expense_detail="管理费用/差旅费/车船费",
    )
    add_entry(
        client, headers, direction="expense", category="其他", amount=300,
        date="2026-10-03", expense_detail="销售费用/招待费",
    )
    add_entry(
        client, headers, direction="expense", category="采购成本", amount=400,
        date="2026-10-04",
    )

    level1 = _detail_breakdown(client, headers, level="1").json()
    assert level1["direction"] == "expense"
    assert level1["dimension"] == "expense_detail"
    assert level1["level"] == "1"
    assert level1["total"] == pytest.approx(1000.0)
    assert level1["count"] == 4
    assert level1["others"] == {"amount": 0.0, "count": 0}
    items1 = _items_by_name(level1)
    assert set(items1) == {"管理费用", "销售费用", "未填写报销明细"}
    assert items1["管理费用"]["amount"] == pytest.approx(300.0)
    assert items1["销售费用"]["amount"] == pytest.approx(300.0)
    assert items1["未填写报销明细"]["amount"] == pytest.approx(400.0)
    assert items1["未填写报销明细"]["count"] == 1
    assert items1["未填写报销明细"]["share"] == pytest.approx(0.4)
    assert sum(item["share"] for item in level1["items"]) == pytest.approx(1.0)

    # 默认 level=2
    default_level = _detail_breakdown(client, headers).json()
    assert default_level["level"] == "2"
    items2 = _items_by_name(default_level)
    assert set(items2) == {"管理费用/差旅费", "销售费用/招待费", "未填写报销明细"}
    assert items2["管理费用/差旅费"]["amount"] == pytest.approx(300.0)
    assert items2["管理费用/差旅费"]["count"] == 2
    assert items2["销售费用/招待费"]["amount"] == pytest.approx(300.0)
    assert items2["未填写报销明细"]["amount"] == pytest.approx(400.0)
    assert all(0 <= item["invoice_count"] <= item["count"] for item in default_level["items"])

    leaf = _detail_breakdown(client, headers, level="leaf").json()
    items_leaf = _items_by_name(leaf)
    assert items_leaf["管理费用/差旅费/住宿费"]["amount"] == pytest.approx(100.0)
    assert items_leaf["管理费用/差旅费/车船费"]["amount"] == pytest.approx(200.0)
    assert items_leaf["销售费用/招待费"]["amount"] == pytest.approx(300.0)
    assert items_leaf["未填写报销明细"]["amount"] == pytest.approx(400.0)


def test_breakdown_expense_detail_empty_and_income_rejected(client):
    headers = register(client, "breakdown_detail_validation")
    empty = _detail_breakdown(
        client, headers, level="leaf", start="2026-01-01", end="2026-01-31"
    ).json()
    assert empty["total"] == 0.0
    assert empty["count"] == 0
    assert empty["items"] == []
    assert empty["others"] == {"amount": 0.0, "count": 0}
    assert empty["level"] == "leaf"

    income = breakdown(client, headers, direction="income", dimension="expense_detail")
    assert income.status_code == 422
    assert "支出" in income.json()["detail"]


def test_demo_with_expense_details_still_81_b_and_117_50(client):
    """报销明细只辅助录入：demo 支出全部补上明细后，体检数字不变。"""
    seed = _load_seed_module()
    seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))

    detail_by_category = {
        "采购成本": "货品采购",
        "业务招待": "管理费用/招待费",
        "餐饮": "管理费用/差旅费/餐饮费",
        "房租物业": "管理费用/租赁费",
        "水电": "管理费用/水电费",
        "办公用品": "管理费用/办公费",
        "通讯网络": "管理费用/网络费",
        "差旅交通": "管理费用/差旅费/车船费",
        "其他": "管理费用/其他",
    }
    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == "demo")).first()
        company = session.exec(select(Company).where(Company.user_id == user.id)).first()
        company.reimbursement_detail_enabled = True
        company.default_expense_group = "管理费用"
        session.add(company)
        for entry in health_check.list_company_entries(session, int(company.id)):
            if entry.direction != "expense":
                continue
            detail = detail_by_category.get(entry.category or "")
            if detail:
                entry.expense_detail = detail
                session.add(entry)
        session.commit()
        entries = health_check.list_company_entries(session, int(company.id))
        payload = health_check.evaluate_company(company, entries, DateOnly(2026, 10, 18))

    assert payload["score"] == 81
    assert payload["grade"] == "B"
    assert payload["tax_estimate"]["income_tax"]["amount"] == pytest.approx(11817.5)

    login = client.post(
        "/api/auth/login", json={"username": "demo", "password": "demo-pass-123"}
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    body = _detail_breakdown(
        client, headers, level="1", start="2026-01-01", end="2026-12-31"
    ).json()
    assert body["total"] == pytest.approx(510000.0)
    assert sum(item["amount"] for item in body["items"]) == pytest.approx(510000.0)

