"""D31：报销明细 API（公司开关、分类树、台账校验/筛选）测试。"""

from __future__ import annotations

import importlib.util
from datetime import date as DateOnly
from decimal import Decimal
from pathlib import Path

from sqlmodel import Session

from app.db import engine
from app.models import Company, LedgerEntry
from app.services import health_check
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"
COMPANY_TAX_ID = "91310000MA1FL0QH89"


def company_payload(
    *,
    enabled: bool = False,
    default_group: str = "管理费用",
) -> dict:
    return {
        "name": "上海测试贸易有限公司",
        "short_name": "测试贸易",
        "taxpayer_type": "small",
        "industry": "批发零售",
        "region": "上海市",
        "tax_id": COMPANY_TAX_ID,
        "reimbursement_detail_enabled": enabled,
        "default_expense_group": default_group,
    }


def register(
    client,
    username: str,
    *,
    enabled: bool = False,
    default_group: str = "管理费用",
) -> dict[str, str]:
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
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json=company_payload(enabled=enabled, default_group=default_group),
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def entry_payload(
    *,
    direction: str = "expense",
    category: str = "办公用品",
    amount: float = 100,
    detail: str = "",
    date: str = "2026-10-10",
    invoice_number: str | None = None,
    source: str = "manual",
) -> dict:
    return {
        "direction": direction,
        "date": date,
        "counterparty_name": "测试对方",
        "item_summary": "测试摘要",
        "amount": amount,
        "tax_rate": 0,
        "tax_amount": 0,
        "total": amount,
        "category": category,
        "expense_detail": detail,
        "invoice_number": invoice_number,
        "source": source,
    }


def post_entry(client, headers, **overrides):
    return client.post("/api/ledger", json=entry_payload(**overrides), headers=headers)


def test_company_reimbursement_fields_roundtrip_and_invalid_group(client):
    headers = register(client, "reimb_company", enabled=True, default_group="销售费用")
    me = client.get("/api/me", headers=headers).json()
    assert me["company"]["reimbursement_detail_enabled"] is True
    assert me["company"]["default_expense_group"] == "销售费用"

    invalid = client.put(
        "/api/company",
        json=company_payload(default_group="其他"),
        headers=headers,
    )
    assert invalid.status_code == 422, invalid.text
    assert "默认费用分组" in invalid.json()["detail"]


def test_categories_include_reimbursement_tree_and_flag(client):
    headers = register(client, "reimb_categories")
    body = client.get("/api/ledger/categories", headers=headers).json()
    reimbursement = body["reimbursement"]
    assert reimbursement["enabled"] is False
    assert reimbursement["default_group"] == "管理费用"
    assert len(reimbursement["tree"]) == 6
    assert reimbursement["tree"][0]["path"] == "财务费用"
    assert reimbursement["tree"][0]["selectable"] is False

    client.put(
        "/api/company",
        json=company_payload(enabled=True, default_group="销售费用"),
        headers=headers,
    )
    changed = client.get("/api/ledger/categories", headers=headers).json()
    assert changed["reimbursement"]["enabled"] is True
    assert changed["reimbursement"]["default_group"] == "销售费用"


def test_expense_detail_sets_category_and_rejects_excluded_or_parent(client):
    headers = register(client, "reimb_detail")

    created = post_entry(
        client,
        headers,
        category="办公用品",  # 与明细冲突，应被忽略
        detail="管理费用/差旅费/住宿费",
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["expense_detail"] == "管理费用/差旅费/住宿费"
    assert body["category"] == "差旅交通"
    assert body["subject"] == "管理费用"

    excluded = post_entry(client, headers, detail="财务费用/补贴收入")
    assert excluded.status_code == 422, excluded.text
    assert excluded.json()["detail"] == "这是收入，请记为收入"

    income_detail = post_entry(client, headers, detail="财务费用/利息收入")
    assert income_detail.status_code == 422
    assert income_detail.json()["detail"] == "这是收入，请记为收入"

    parent = post_entry(client, headers, detail="管理费用/差旅费")
    assert parent.status_code == 422, parent.text
    assert parent.json()["detail"] == "报销明细不正确，请从列表中选择"

    removed = post_entry(client, headers, detail="管理费用/押金")
    assert removed.status_code == 422
    assert removed.json()["detail"] == "不是费用，不计入台账"

    # 收入即使传了明细也清空，按收入分类正常入账
    income = post_entry(
        client,
        headers,
        direction="income",
        category="商品销售收入",
        detail="管理费用/押金",
    )
    assert income.status_code == 200, income.text
    assert income.json()["category"] == "商品销售收入"
    assert income.json()["expense_detail"] == ""


def test_expense_detail_update_and_income_clears(client):
    headers = register(client, "reimb_update")
    created = post_entry(client, headers, category="办公用品")
    assert created.status_code == 200
    entry_id = created.json()["id"]

    updated = client.put(
        f"/api/ledger/{entry_id}",
        json=entry_payload(category="办公用品", detail="销售费用/招待费"),
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["expense_detail"] == "销售费用/招待费"
    assert updated.json()["category"] == "业务招待"
    assert updated.json()["subject"] == "销售费用"

    cleared = client.put(
        f"/api/ledger/{entry_id}",
        json=entry_payload(
            direction="income",
            category="商品销售收入",
            detail="销售费用/招待费",
        ),
        headers=headers,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["direction"] == "income"
    assert cleared.json()["expense_detail"] == ""


def test_expense_detail_filters_and_prefix_boundary(client):
    headers = register(client, "reimb_filters")
    stay = post_entry(
        client,
        headers,
        detail="管理费用/差旅费/住宿费",
        amount=100,
    ).json()
    meal = post_entry(
        client,
        headers,
        detail="管理费用/差旅费/餐饮费",
        amount=50,
    ).json()
    entertain = post_entry(
        client,
        headers,
        detail="管理费用/招待费",
        amount=200,
    ).json()

    me = client.get("/api/me", headers=headers).json()
    company_id = me["company"]["id"]
    with Session(engine) as session:
        session.add(
            LedgerEntry(
                company_id=company_id,
                direction="expense",
                date=DateOnly(2026, 10, 20),
                counterparty_name="测试对方",
                item_summary="边界行",
                amount=Decimal("999.00"),
                total=Decimal("999.00"),
                category="办公用品",
                subject="管理费用",
                expense_detail="管理费用/差旅费X",
            )
        )
        session.commit()

    prefix = client.get(
        "/api/ledger",
        params={"expense_detail_prefix": "管理费用/差旅费"},
        headers=headers,
    ).json()
    assert {item["id"] for item in prefix["items"]} == {stay["id"], meal["id"]}
    assert prefix["totals"]["count"] == 2
    assert prefix["totals"]["expense"] == 150.0

    exact = client.get(
        "/api/ledger",
        params={"expense_detail": "管理费用/差旅费/住宿费"},
        headers=headers,
    ).json()
    assert [item["id"] for item in exact["items"]] == [stay["id"]]

    combined = client.get(
        "/api/ledger",
        params={
            "expense_detail_prefix": "管理费用/差旅费",
            "category": "餐饮",
        },
        headers=headers,
    ).json()
    assert [item["id"] for item in combined["items"]] == [meal["id"]]

    # 招待费不是差旅费前缀；/差旅费X 没有 / 边界，不应命中
    prefix_all = client.get(
        "/api/ledger",
        params={"expense_detail_prefix": "管理费用/差旅费"},
        headers=headers,
    ).json()
    assert all("差旅费X" not in (item["expense_detail"] or "") for item in prefix_all["items"])
    assert all(item["id"] != entertain["id"] for item in prefix_all["items"])


def _load_seed_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_d31", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_demo_feature_off_and_scores_unchanged(client):
    seed = _load_seed_module()
    seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))
    login = client.post(
        "/api/auth/login",
        json={"username": "demo", "password": "demo-pass-123"},
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    me = client.get("/api/me", headers=headers).json()
    assert me["company"]["reimbursement_detail_enabled"] is False
    assert me["company"]["default_expense_group"] == "管理费用"
    categories = client.get("/api/ledger/categories", headers=headers).json()
    assert categories["reimbursement"]["enabled"] is False

    with Session(engine) as session:
        company = session.get(Company, me["company"]["id"])
        entries = health_check.list_company_entries(session, int(company.id))
    payload = health_check.evaluate_company(company, entries, DateOnly(2026, 10, 18))
    assert payload["score"] == 81
    assert payload["grade"] == "B"
    assert payload["tax_estimate"]["income_tax"]["amount"] == 11817.5
