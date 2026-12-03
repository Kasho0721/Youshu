"""ALGO-4 + D27：收支科目表、按行业收入分类、台账方向校验、科目筛选测试（虚构数据）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.categories import (
    ALL_INCOME_CATEGORIES,
    EXPENSE_CATEGORIES,
    EXPENSE_SUBJECTS,
    INCOME_CATEGORIES,
    INCOME_CATEGORIES_BY_INDUSTRY,
    INCOME_CATEGORY_TO_SUBJECT,
    INCOME_SUBJECTS,
    categories_for_direction,
    category_business_tag,
    category_direction,
    category_subject_name,
    income_categories_for_industry,
    income_groups_for,
)
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"
COMPANY_TAX_ID = "91310000MA1FL0QH8X"
LEGACY_EXPENSE_CATEGORIES = (
    "采购成本",
    "办公用品",
    "差旅交通",
    "业务招待",
    "餐饮",
    "通讯网络",
    "房租物业",
    "水电",
    "咨询服务",
    "其他",
)


def company_payload(industry: str = "批发零售") -> dict:
    return {
        "name": f"上海测试{industry or '通用'}有限公司",
        "short_name": "测试公司",
        "taxpayer_type": "small",
        "industry": industry,
        "region": "上海市",
        "tax_id": COMPANY_TAX_ID,
    }


def register(
    client, username: str = "category_user", *, industry: str = "批发零售"
) -> dict[str, str]:
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json=company_payload(industry),
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def ledger_payload(
    *,
    direction: str,
    category: str,
    date: str = "2026-10-17",
    counterparty_name: str = "测试对手方",
    counterparty_tax_id: str = "",
    amount: float = 100,
    total: float | None = None,
    needs_review: bool = False,
    source: str = "manual",
    invoice_number: str | None = None,
    claimant_id: int | None = None,
) -> dict:
    return {
        "direction": direction,
        "date": date,
        "counterparty_name": counterparty_name,
        "counterparty_tax_id": counterparty_tax_id,
        "amount": amount,
        "tax_rate": 0,
        "tax_amount": 0,
        "total": amount if total is None else total,
        "category": category,
        "source": source,
        "invoice_number": invoice_number,
        "needs_review": needs_review,
        "claimant_id": claimant_id,
    }


def post_entry(client, headers, **kwargs):
    return client.post("/api/ledger", json=ledger_payload(**kwargs), headers=headers)


def _groups_payload(subjects) -> list[dict]:
    return [
        {
            "subject": subject.name,
            "business_tag": subject.business_tag,
            "description": subject.description,
            "categories": list(subject.categories),
        }
        for subject in subjects
    ]


def test_ledger_categories_endpoint_requires_auth_and_returns_groups(client):
    assert client.get("/api/ledger/categories").status_code == 401

    headers = register(client)
    response = client.get("/api/ledger/categories", headers=headers)

    assert response.status_code == 200
    body = response.json()
    # D27：收入按企业行业返回（测试企业为批发零售）
    assert body["income"] == list(income_categories_for_industry("批发零售"))
    assert body["expense"] == list(EXPENSE_CATEGORIES)
    company = SimpleNamespace(industry="批发零售")
    assert body["income_groups"] == _groups_payload(income_groups_for(company))
    assert [group["subject"] for group in body["expense_groups"]] == [
        subject.name for subject in EXPENSE_SUBJECTS
    ]
    assert "软件/信息服务采购" in body["expense"]
    assert "软件服务" not in body["expense"]
    assert "商品销售收入" in body["income"]
    assert "产品收入" not in body["income"]


def test_income_categories_and_groups_follow_company_industry(client):
    # 纯函数口径：8 个行业列表与分组完全按契约（不经过 HTTP，避免注册限流）
    for industry, expected in INCOME_CATEGORIES_BY_INDUSTRY.items():
        assert income_categories_for_industry(industry) == expected, industry
        company = SimpleNamespace(industry=industry)
        groups = income_groups_for(company)
        flat = [category for group in groups for category in group.categories]
        assert flat == list(expected), industry
        for group in groups:
            for category in group.categories:
                assert INCOME_CATEGORY_TO_SUBJECT[category] == group.name
    assert income_categories_for_industry("其他") == INCOME_CATEGORIES
    assert income_categories_for_industry("") == INCOME_CATEGORIES
    assert income_categories_for_industry("不存在的行业") == INCOME_CATEGORIES

    # HTTP 口径：信息技术企业拿到自己的五类列表与分组
    headers = register(client, "industry_it", industry="信息技术")
    body = client.get("/api/ledger/categories", headers=headers).json()
    assert body["income"] == list(INCOME_CATEGORIES_BY_INDUSTRY["信息技术"])
    assert body["income_groups"] == _groups_payload(
        income_groups_for(SimpleNamespace(industry="信息技术"))
    )
    # 「其他」行业回退兜底三类
    headers = register(client, "industry_other", industry="其他")
    body = client.get("/api/ledger/categories", headers=headers).json()
    assert body["income"] == list(INCOME_CATEGORIES)
    assert [group["subject"] for group in body["income_groups"]] == [
        subject.name for subject in INCOME_SUBJECTS
    ]


def test_ledger_category_validation_follows_direction(client):
    headers = register(client, "category_validate")

    income_with_expense_category = post_entry(
        client, headers, direction="income", category="采购成本"
    )
    assert income_with_expense_category.status_code == 422
    assert (
        income_with_expense_category.json()["detail"]
        == "收入分类不正确，请从列表中选择"
    )

    expense_with_income_category = post_entry(
        client, headers, direction="expense", category="产品收入"
    )
    assert expense_with_income_category.status_code == 422
    assert (
        expense_with_income_category.json()["detail"]
        == "支出分类不正确，请从列表中选择"
    )

    # D27：兜底收入分类（准则科目名）属于并集，改行业后也不会失效
    fallback_income = post_entry(
        client, headers, direction="income", category="主营业务收入"
    )
    assert fallback_income.status_code == 200
    assert fallback_income.json()["subject"] == "主营业务收入"
    other_business_income = post_entry(
        client, headers, direction="income", category="其他业务收入"
    )
    assert other_business_income.status_code == 200
    assert other_business_income.json()["subject"] == "其他业务收入"
    # 旧支出「软件服务」已改名为「软件/信息服务采购」
    assert (
        post_entry(client, headers, direction="expense", category="软件服务").status_code
        == 422
    )

    # update 也必须按新方向校验
    expense = post_entry(client, headers, direction="expense", category="办公用品")
    assert expense.status_code == 200
    response = client.put(
        f"/api/ledger/{expense.json()['id']}",
        json=ledger_payload(direction="income", category="办公用品"),
        headers=headers,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "收入分类不正确，请从列表中选择"

    valid_income = post_entry(
        client, headers, direction="income", category="租赁收入"
    )
    assert valid_income.status_code == 200
    assert valid_income.json()["subject"] == "其他业务收入"
    assert valid_income.json()["business_tag"] == "其他业务"

    valid_expense = post_entry(
        client, headers, direction="expense", category="软件/信息服务采购"
    )
    assert valid_expense.status_code == 200
    assert valid_expense.json()["subject"] == "管理费用"
    assert valid_expense.json()["business_tag"] == "不区分"


def test_all_new_expense_categories_are_accepted(client):
    headers = register(client, "category_expense_all")
    for category in EXPENSE_CATEGORIES:
        response = post_entry(
            client,
            headers,
            direction="expense",
            category=category,
            date="2026-10-17",
        )
        assert response.status_code == 200, (category, response.text)
        assert response.json()["subject"], category
    # D27：收入按所有行业列表的并集校验（改行业后旧分类仍可保存）
    assert set(ALL_INCOME_CATEGORIES) <= set(categories_for_direction("income"))
    for category in ALL_INCOME_CATEGORIES:
        response = post_entry(
            client,
            headers,
            direction="income",
            category=category,
            date="2026-10-18",
        )
        assert response.status_code == 200, (category, response.text)
        assert response.json()["subject"], category
    # 旧支出分类（除改名项外）仍合法，历史数据可继续筛选
    for category in LEGACY_EXPENSE_CATEGORIES:
        response = post_entry(
            client, headers, direction="expense", category=category, date="2026-10-19"
        )
        assert response.status_code == 200, (category, response.text)


def test_ledger_category_subject_and_counterparty_filters_affect_totals(client):
    headers = register(client, "category_filters")
    post_entry(
        client,
        headers,
        direction="income",
        category="产品收入",
        counterparty_name="客户甲",
        amount=100,
        date="2026-10-17",
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="业务招待",
        counterparty_name="餐厅乙",
        amount=50,
        date="2026-10-17",
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        counterparty_name="客户甲",
        amount=30,
        date="2026-10-17",
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        counterparty_name="客户甲",
        amount=999,
        date="2026-09-30",
    )

    month_body = client.get("/api/ledger?month=2026-10", headers=headers).json()
    assert month_body["totals"] == {
        "income": pytest.approx(100.0),
        "expense": pytest.approx(80.0),
        "balance": pytest.approx(20.0),
        "count": 3,
        "invoice_count": 0,
    }

    category_body = client.get(
        "/api/ledger?month=2026-10&category=业务招待", headers=headers
    ).json()
    assert [item["category"] for item in category_body["items"]] == ["业务招待"]
    assert category_body["totals"]["income"] == pytest.approx(0.0)
    assert category_body["totals"]["expense"] == pytest.approx(50.0)
    assert category_body["totals"]["balance"] == pytest.approx(-50.0)
    assert category_body["totals"]["count"] == 1

    subject_body = client.get(
        "/api/ledger?month=2026-10&subject=管理费用", headers=headers
    ).json()
    assert [item["category"] for item in subject_body["items"]] == ["办公用品"]
    assert subject_body["totals"]["expense"] == pytest.approx(30.0)
    assert subject_body["totals"]["count"] == 1

    counterparty_body = client.get(
        "/api/ledger?month=2026-10&counterparty=客户甲", headers=headers
    ).json()
    assert counterparty_body["totals"]["income"] == pytest.approx(100.0)
    assert counterparty_body["totals"]["expense"] == pytest.approx(30.0)
    assert counterparty_body["totals"]["balance"] == pytest.approx(70.0)
    assert counterparty_body["totals"]["count"] == 2

    combined_body = client.get(
        "/api/ledger?month=2026-10&category=办公用品&counterparty=客户甲",
        headers=headers,
    ).json()
    assert combined_body["totals"]["income"] == pytest.approx(0.0)
    assert combined_body["totals"]["expense"] == pytest.approx(30.0)
    assert combined_body["totals"]["count"] == 1

    # direction 参与合计口径（合计反映全部筛选）
    direction_body = client.get(
        "/api/ledger?month=2026-10&category=业务招待&direction=income",
        headers=headers,
    ).json()
    assert direction_body["items"] == []
    assert direction_body["totals"]["income"] == pytest.approx(0.0)
    assert direction_body["totals"]["expense"] == pytest.approx(0.0)
    assert direction_body["totals"]["balance"] == pytest.approx(0.0)
    assert direction_body["totals"]["count"] == 0


def test_ledger_date_range_tax_id_and_empty_counterparty_filters(client):
    """D18-fix1：台账支持日期区间、税号匹配、未填写对方单位筛选。"""
    headers = register(client, "range_filters")
    post_entry(
        client,
        headers,
        direction="income",
        category="产品收入",
        counterparty_name="客户甲",
        counterparty_tax_id="91330100MA2CUST001",
        amount=100,
        date="2026-07-15",
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        counterparty_name="客户甲",
        counterparty_tax_id="91330100MA2CUST001",
        amount=30,
        date="2026-08-01",
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        counterparty_name="",
        counterparty_tax_id="",
        amount=20,
        date="2026-10-05",
    )

    ranged = client.get(
        "/api/ledger?start=2026-07-01&end=2026-08-31", headers=headers
    ).json()
    assert ranged["totals"]["income"] == pytest.approx(100.0)
    assert ranged["totals"]["expense"] == pytest.approx(30.0)
    assert ranged["totals"]["count"] == 2

    by_tax_id = client.get(
        "/api/ledger?counterparty=91330100MA2CUST001", headers=headers
    ).json()
    assert by_tax_id["totals"]["count"] == 2

    empty = client.get("/api/ledger?counterparty_empty=1", headers=headers).json()
    assert [item["counterparty_name"] for item in empty["items"]] == [""]
    assert empty["totals"]["expense"] == pytest.approx(20.0)
    assert empty["totals"]["count"] == 1

    assert (
        client.get("/api/ledger?start=2026-09-01", headers=headers).status_code == 422
    )
    assert (
        client.get(
            "/api/ledger?start=2026-09-01&end=2026-08-01", headers=headers
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/ledger?start=2026/09/01&end=2026-09-30", headers=headers
        ).status_code
        == 422
    )



def test_income_union_validation_survives_industry_change(client):
    """D27：收入按所有行业列表的并集校验，改行业后旧收入分类仍可保存。"""
    headers = register(client, "union_after_change")  # 批发零售
    legacy_entry = post_entry(
        client, headers, direction="income", category="主营业务收入"
    )
    assert legacy_entry.status_code == 200

    saved = client.put(
        "/api/company", json=company_payload("信息技术"), headers=headers
    )
    assert saved.status_code == 200, saved.text
    body = client.get("/api/ledger/categories", headers=headers).json()
    assert body["income"] == list(INCOME_CATEGORIES_BY_INDUSTRY["信息技术"])

    # 旧分类（兜底三类之一）与别的行业分类（产品收入）都仍在并集内
    for category in ("主营业务收入", "产品收入"):
        accepted = post_entry(
            client, headers, direction="income", category=category
        )
        assert accepted.status_code == 200, (category, accepted.text)

    # 编辑旧行、分类保持不变也能保存（不会因行业变化被前端/后端改掉）
    updated = client.put(
        f"/api/ledger/{legacy_entry.json()['id']}",
        json=ledger_payload(direction="income", category="主营业务收入"),
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["category"] == "主营业务收入"
    assert updated.json()["subject"] == "主营业务收入"

    # 支出分类仍不能当收入、收入分类仍不能当支出
    assert (
        post_entry(client, headers, direction="income", category="采购成本").status_code
        == 422
    )
    assert (
        post_entry(client, headers, direction="expense", category="产品收入").status_code
        == 422
    )


def test_income_subject_mapping_covers_whole_union():
    """D27：并集里每个收入分类恰好映射一个收入准则科目（旧「其它收入」仅用于迁移）。"""
    expected_extra = {"其它收入"}
    assert set(INCOME_CATEGORY_TO_SUBJECT) == set(ALL_INCOME_CATEGORIES) | expected_extra
    assert set(INCOME_CATEGORY_TO_SUBJECT.values()) == {
        "主营业务收入",
        "其他业务收入",
        "营业外收入",
    }
    for category in ALL_INCOME_CATEGORIES:
        assert category_subject_name(category) in {
            "主营业务收入",
            "其他业务收入",
            "营业外收入",
        }
    # 科目表的分类分区覆盖并集，且没有分类重复落在两个科目
    covered = [category for subject in INCOME_SUBJECTS for category in subject.categories]
    assert set(covered) == set(ALL_INCOME_CATEGORIES) | expected_extra
    assert len(covered) == len(set(covered))
    # 契约里点名的映射
    assert INCOME_CATEGORY_TO_SUBJECT["商品销售收入"] == "主营业务收入"
    assert INCOME_CATEGORY_TO_SUBJECT["工程收入"] == "主营业务收入"
    assert INCOME_CATEGORY_TO_SUBJECT["租赁收入"] == "其他业务收入"
    assert INCOME_CATEGORY_TO_SUBJECT["其他收入"] == "营业外收入"
    assert INCOME_CATEGORY_TO_SUBJECT["其它收入"] == "营业外收入"
    # 旧的五类里除「其它收入」外仍是合法收入分类（老库/老数据不失效）
    for category in ("产品收入", "软件服务", "维护收入", "租赁收入"):
        assert category in ALL_INCOME_CATEGORIES
    # 方向/主营标注对并集与旧别名都能派生
    for category in ALL_INCOME_CATEGORIES:
        assert category_direction(category) == "income", category
        assert category_business_tag(category) in {"主营", "其他业务", "营业外"}
    assert category_direction("其它收入") == "income"
    assert category_direction("采购成本") == "expense"
    assert category_business_tag("商品销售收入") == "主营"
    assert category_business_tag("租赁收入") == "其他业务"
    assert category_business_tag("其他收入") == "营业外"


def test_income_groups_are_company_specific():
    """D27：分组只含本公司列表里的分类，空组省略，科目顺序固定。"""
    retail = income_groups_for(SimpleNamespace(industry="批发零售"))
    assert [(subject.name, subject.categories) for subject in retail] == [
        ("主营业务收入", ("商品销售收入",)),
        ("其他业务收入", ("租赁收入",)),
        ("营业外收入", ("其他收入",)),
    ]
    it = income_groups_for(SimpleNamespace(industry="信息技术"))
    assert [(subject.name, subject.categories) for subject in it] == [
        ("主营业务收入", ("软件服务", "产品收入", "维护收入")),
        ("其他业务收入", ("租赁收入",)),
        ("营业外收入", ("其他收入",)),
    ]
    # 未知行业回退兜底三类
    fallback = income_groups_for(None)
    assert [subject.categories for subject in fallback] == [
        ("主营业务收入",),
        ("其他业务收入",),
        ("其他收入",),
    ]
    # 制造加工没有租赁收入 → 不含「其他业务收入」空组
    manufacturing = income_groups_for(SimpleNamespace(industry="制造加工"))
    assert [subject.name for subject in manufacturing] == ["主营业务收入", "营业外收入"]


def test_ledger_categories_without_company_uses_fallback(client):
    """还没建企业时分类接口回退兜底三类（不报错，前端 setup 前也能拿到合法下拉）。"""
    response = client.post(
        "/api/auth/register",
        json={
            "username": "no_company_categories",
            "password": PASSWORD,
            "agree": True,
            "terms_version": LEGAL_VERSION,
        },
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    body = client.get("/api/ledger/categories", headers=headers).json()
    assert body["income"] == list(INCOME_CATEGORIES)
    assert body["expense"] == list(EXPENSE_CATEGORIES)
    assert [group["subject"] for group in body["income_groups"]] == [
        subject.name for subject in INCOME_SUBJECTS
    ]


def test_ledger_needs_review_filter_is_cross_date_and_composes(client):
    """D29：待核对台账筛选跨全部日期，可与其它筛选叠加，合计/张数同口径。"""
    headers = register(client, "needs_review_filters")
    # 7 月 / 9 月 / 10 月各一条待核对；10 月另有两条已核对（不应出现）
    post_entry(
        client,
        headers,
        direction="income",
        category="产品收入",
        counterparty_name="客户甲",
        amount=100,
        date="2026-07-15",
        needs_review=True,
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        counterparty_name="客户乙",
        amount=40,
        date="2026-09-10",
        needs_review=True,
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        counterparty_name="客户甲",
        amount=30,
        date="2026-10-02",
        needs_review=True,
    )
    post_entry(
        client,
        headers,
        direction="income",
        category="产品收入",
        counterparty_name="客户甲",
        amount=500,
        date="2026-10-05",
        needs_review=False,
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="业务招待",
        counterparty_name="客户乙",
        amount=70,
        date="2026-10-06",
        needs_review=False,
    )

    # 跨日期：不带 month 也返回 7/9/10 月的待核对账目（无隐式月份限制）
    body = client.get("/api/ledger?needs_review=1", headers=headers).json()
    assert body["month"] is None
    assert [item["date"] for item in body["items"]] == [
        "2026-10-02",
        "2026-09-10",
        "2026-07-15",
    ]
    assert all(item["needs_review"] is True for item in body["items"])
    assert body["totals"] == {
        "income": pytest.approx(100.0),
        "expense": pytest.approx(70.0),
        "balance": pytest.approx(30.0),
        "count": 3,
        "invoice_count": 0,
    }
    # 布尔参数接受 1 / true 两种写法
    assert (
        client.get("/api/ledger?needs_review=true", headers=headers).json()["totals"]
        == body["totals"]
    )

    # 与分类叠加
    office = client.get(
        "/api/ledger?needs_review=1&category=办公用品", headers=headers
    ).json()
    assert [item["date"] for item in office["items"]] == ["2026-10-02", "2026-09-10"]
    assert office["totals"] == {
        "income": pytest.approx(0.0),
        "expense": pytest.approx(70.0),
        "balance": pytest.approx(-70.0),
        "count": 2,
        "invoice_count": 0,
    }

    # 与方向叠加：合计反映全部筛选（含 direction）
    expense_only = client.get(
        "/api/ledger?needs_review=1&direction=expense", headers=headers
    ).json()
    assert expense_only["totals"] == {
        "income": pytest.approx(0.0),
        "expense": pytest.approx(70.0),
        "balance": pytest.approx(-70.0),
        "count": 2,
        "invoice_count": 0,
    }
    income_only = client.get(
        "/api/ledger?needs_review=1&direction=income", headers=headers
    ).json()
    assert [item["date"] for item in income_only["items"]] == ["2026-07-15"]
    assert income_only["totals"] == {
        "income": pytest.approx(100.0),
        "expense": pytest.approx(0.0),
        "balance": pytest.approx(100.0),
        "count": 1,
        "invoice_count": 0,
    }

    # 与日期区间叠加
    ranged = client.get(
        "/api/ledger?needs_review=1&start=2026-09-01&end=2026-10-31", headers=headers
    ).json()
    assert ranged["totals"]["expense"] == pytest.approx(70.0)
    assert ranged["totals"]["count"] == 2

    # 与月份叠加（有 month 时仍按月份限制）
    october = client.get("/api/ledger?needs_review=1&month=2026-10", headers=headers).json()
    assert [item["date"] for item in october["items"]] == ["2026-10-02"]
    assert october["totals"]["expense"] == pytest.approx(30.0)
    assert october["totals"]["count"] == 1
    assert (
        client.get("/api/ledger?needs_review=1&month=2026-08", headers=headers).json()[
            "totals"
        ]["count"]
        == 0
    )

    # 与对方单位叠加
    by_counterparty = client.get(
        "/api/ledger?needs_review=1&counterparty=客户甲", headers=headers
    ).json()
    assert [item["date"] for item in by_counterparty["items"]] == [
        "2026-10-02",
        "2026-07-15",
    ]
    assert by_counterparty["totals"]["count"] == 2


def test_ledger_needs_review_false_behaves_as_today(client):
    """D29：不传 / needs_review=false 时行为与现状完全一致（待核对条目照常返回）。"""
    headers = register(client, "needs_review_off")
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        amount=25,
        date="2026-10-03",
        needs_review=True,
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        amount=75,
        date="2026-10-04",
        needs_review=False,
    )

    baseline = client.get("/api/ledger?month=2026-10", headers=headers).json()
    assert baseline["totals"]["count"] == 2
    assert baseline["totals"]["expense"] == pytest.approx(100.0)
    explicit_false = client.get(
        "/api/ledger?month=2026-10&needs_review=false", headers=headers
    ).json()
    assert explicit_false == baseline
    assert (
        client.get("/api/ledger?month=2026-10&needs_review=0", headers=headers).json()
        == baseline
    )
    # 不带任何日期筛选时也照常返回全部账目（含待核对），不做隐式过滤
    assert client.get("/api/ledger", headers=headers).json()["totals"]["count"] == 2


# ---------------------------------------------------------------------------
# D25/D28：台账 totals.invoice_count
# ---------------------------------------------------------------------------

INVOICE_NUMBER_20 = "12345678901234567890"


def test_ledger_totals_invoice_count_follows_filters(client):
    headers = register(client, "invoice_count_filter")
    entries = [
        ("2026-10-10", "expense", "办公用品", 100, "invoice", INVOICE_NUMBER_20, False),
        ("2026-10-11", "expense", "办公用品", 200, "invoice", None, False),
        ("2026-09-10", "expense", "业务招待", 50, "manual", "87654321", False),
        ("2026-09-11", "expense", "业务招待", 25, "manual", None, False),
        ("2026-08-15", "income", "商品销售收入", 40, "invoice", "12345678901234567891", True),
    ]
    for day, direction, category, amount, source, invoice_number, needs_review in entries:
        response = post_entry(
            client,
            headers,
            direction=direction,
            category=category,
            date=day,
            amount=amount,
            source=source,
            invoice_number=invoice_number,
            needs_review=needs_review,
        )
        assert response.status_code == 200, response.text

    everything = client.get("/api/ledger", headers=headers).json()
    assert everything["totals"]["count"] == 5
    assert everything["totals"]["invoice_count"] == 4  # 3 source=invoice + 1 manual 带号码

    october = client.get("/api/ledger?month=2026-10", headers=headers).json()
    assert october["totals"]["count"] == 2
    assert october["totals"]["invoice_count"] == 2

    entertainment = client.get("/api/ledger?category=业务招待", headers=headers).json()
    assert entertainment["totals"]["count"] == 2
    assert entertainment["totals"]["invoice_count"] == 1

    ranged = client.get(
        "/api/ledger?start=2026-10-10&end=2026-10-11", headers=headers
    ).json()
    assert ranged["totals"]["count"] == 2
    assert ranged["totals"]["invoice_count"] == 2

    income = client.get("/api/ledger?direction=income", headers=headers).json()
    assert income["totals"]["count"] == 1
    assert income["totals"]["invoice_count"] == 1

    review = client.get("/api/ledger?needs_review=1", headers=headers).json()
    assert review["totals"]["count"] == 1
    assert review["totals"]["invoice_count"] == 1


def test_ledger_totals_invoice_count_follows_claimant_filter(client):
    headers = register(client, "invoice_count_claimant")
    zhang = client.post(
        "/api/employees", json={"name": "张三", "employee_no": "A001"}, headers=headers
    ).json()
    li = client.post(
        "/api/employees", json={"name": "李四", "employee_no": "A002"}, headers=headers
    ).json()
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        date="2026-10-01",
        amount=100,
        source="invoice",
        invoice_number=INVOICE_NUMBER_20,
        claimant_id=zhang["id"],
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="办公用品",
        date="2026-10-02",
        amount=50,
        source="manual",
        claimant_id=zhang["id"],
    )
    post_entry(
        client,
        headers,
        direction="expense",
        category="差旅交通",
        date="2026-10-03",
        amount=30,
        source="invoice",
        invoice_number="12345678901234567891",
        claimant_id=li["id"],
    )

    everything = client.get("/api/ledger", headers=headers).json()
    assert everything["totals"]["count"] == 3
    assert everything["totals"]["invoice_count"] == 2

    only_zhang = client.get(
        "/api/ledger", params={"claimant_id": zhang["id"]}, headers=headers
    ).json()
    assert only_zhang["totals"]["count"] == 2
    assert only_zhang["totals"]["invoice_count"] == 1
    assert only_zhang["totals"]["expense"] == pytest.approx(150.0)


# ---------------------------------------------------------------------------
# D30：台账 invoice_only 筛选
# ---------------------------------------------------------------------------


def test_ledger_invoice_only_follows_invoice_count_predicate_and_filters(client):
    """D30：invoice_only 与 invoice_count 同口径（source=invoice 或带发票号码），可叠加其它筛选。"""
    headers = register(client, "invoice_only_filter")
    entries = [
        ("2026-10-10", "expense", "办公用品", 100, "invoice", INVOICE_NUMBER_20, False),
        ("2026-10-11", "expense", "办公用品", 200, "invoice", None, False),
        ("2026-09-10", "expense", "业务招待", 50, "manual", "87654321", False),
        ("2026-09-11", "expense", "业务招待", 25, "manual", None, False),
        ("2026-08-15", "income", "商品销售收入", 40, "manual", None, True),
    ]
    for day, direction, category, amount, source, invoice_number, needs_review in entries:
        response = post_entry(
            client,
            headers,
            direction=direction,
            category=category,
            date=day,
            amount=amount,
            source=source,
            invoice_number=invoice_number,
            needs_review=needs_review,
        )
        assert response.status_code == 200, response.text

    everything = client.get("/api/ledger", headers=headers).json()
    assert everything["totals"]["count"] == 5
    assert everything["totals"]["invoice_count"] == 3

    only_invoices = client.get("/api/ledger?invoice_only=1", headers=headers).json()
    assert [item["date"] for item in only_invoices["items"]] == [
        "2026-10-11",
        "2026-10-10",
        "2026-09-10",
    ]
    assert all(
        item["source"] == "invoice" or bool(item["invoice_number"])
        for item in only_invoices["items"]
    )
    # 合计与 invoice_count 都按 invoice_only 过滤后的口径
    assert only_invoices["totals"] == {
        "income": pytest.approx(0.0),
        "expense": pytest.approx(350.0),
        "balance": pytest.approx(-350.0),
        "count": 3,
        "invoice_count": 3,
    }

    # 与月份叠加
    october = client.get(
        "/api/ledger?month=2026-10&invoice_only=1", headers=headers
    ).json()
    assert october["totals"] == {
        "income": pytest.approx(0.0),
        "expense": pytest.approx(300.0),
        "balance": pytest.approx(-300.0),
        "count": 2,
        "invoice_count": 2,
    }

    # 与方向叠加：唯一一笔收入是无票手动记账，被排除后合计为 0
    only_income = client.get(
        "/api/ledger?invoice_only=1&direction=income", headers=headers
    ).json()
    assert only_income["items"] == []
    assert only_income["totals"] == {
        "income": pytest.approx(0.0),
        "expense": pytest.approx(0.0),
        "balance": pytest.approx(0.0),
        "count": 0,
        "invoice_count": 0,
    }

    # 与分类叠加：手动记账但带发票号码也算发票账目
    entertainment = client.get(
        "/api/ledger?invoice_only=1&category=业务招待", headers=headers
    ).json()
    assert [item["date"] for item in entertainment["items"]] == ["2026-09-10"]
    assert entertainment["totals"]["count"] == 1
    assert entertainment["totals"]["invoice_count"] == 1

    # 与 needs_review 叠加（待核对的那笔是 manual 且无号码 → 0 条）
    review_invoices = client.get(
        "/api/ledger?invoice_only=1&needs_review=1", headers=headers
    ).json()
    assert review_invoices["totals"]["count"] == 0

    # 布尔参数接受 true / 1，显式 false / 0 与不传一致
    assert (
        client.get("/api/ledger?invoice_only=true", headers=headers).json()["totals"]
        == only_invoices["totals"]
    )
    baseline = client.get("/api/ledger?invoice_only=false", headers=headers).json()
    assert baseline["totals"] == everything["totals"]
    assert (
        client.get("/api/ledger?invoice_only=0", headers=headers).json()["totals"]
        == everything["totals"]
    )

