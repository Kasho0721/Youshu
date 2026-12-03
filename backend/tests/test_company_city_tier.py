"""D20：企业所在地类型（城建税档次）与地区数据测试（虚构数据）。"""

from __future__ import annotations

import json
from datetime import date as DateOnly
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from app.db import engine
from app.models import Company, User
from app.services import company_tier, filing, health_check, prompts, tax_calc
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"
BACKEND_DIR = Path(__file__).resolve().parent.parent
REGIONS_FILE = BACKEND_DIR.parent / "frontend" / "src" / "data" / "regions.json"


def company_payload(
    *, region: str = "浙江省杭州市", city_tier: str = "urban"
) -> dict:
    return {
        "name": "杭州测试科技有限公司",
        "short_name": "测试科技",
        "taxpayer_type": "small",
        "industry": "批发零售",
        "region": region,
        "city_tier": city_tier,
        "entity_type": "company",
        "employee_count": 12,
        "total_assets": 800000,
    }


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


def register(client, username: str, *, city_tier: str = "urban") -> dict[str, str]:
    headers = register_without_company(client, username)
    saved = client.put(
        "/api/company", json=company_payload(city_tier=city_tier), headers=headers
    )
    assert saved.status_code == 200, saved.text
    return headers


def add_income(client, headers, amount: float, date: str) -> None:
    response = client.post(
        "/api/ledger",
        json={
            "direction": "income",
            "date": date,
            "counterparty_name": "测试客户",
            "item_summary": "销售商品",
            "amount": amount,
            "tax_rate": 0,
            "tax_amount": 0,
            "total": amount,
            "category": "产品收入",
            "source": "invoice",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text


def load_company(username: str) -> Company:
    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == username)).first()
        assert user is not None
        company = session.exec(
            select(Company).where(Company.user_id == user.id)
        ).first()
        assert company is not None
        session.expunge(company)
        return company


def test_company_city_tier_prefers_stored_value():
    assert (
        company_tier.company_city_tier(
            SimpleNamespace(region="浙江省杭州市", city_tier="county")
        )
        == "county"
    )
    assert (
        company_tier.company_city_tier(
            SimpleNamespace(region="浙江省杭州市", city_tier="")
        )
        == "urban"
    )
    assert (
        company_tier.company_city_tier(SimpleNamespace(region="某某县", city_tier=""))
        == "county"
    )
    assert (
        company_tier.company_city_tier(SimpleNamespace(region="某地", city_tier=""))
        == "other"
    )
    # 非法存库值按旧逻辑回退，不抛错
    assert (
        company_tier.company_city_tier(
            SimpleNamespace(region="某某县", city_tier="village")
        )
        == "county"
    )


@pytest.mark.parametrize(
    ("tier", "expected_surcharges"),
    [("urban", 240.0), ("county", 200.0), ("other", 120.0)],
)
def test_surcharges_by_city_tier(tier: str, expected_surcharges: float):
    """40 万季度销售额：增值税 4,000；附加按六税两费减半后 urban 240 / county 200 / other 120。"""
    result = tax_calc.small_vat(400000, "quarter", city_tier=tier)
    assert result["vat"] == pytest.approx(4000.0)
    assert result["surcharges"] == pytest.approx(expected_surcharges)


def test_put_company_validates_city_tier(client):
    headers = register_without_company(client, "city_tier_validation")
    assert client.get("/api/company", headers=headers).status_code == 404

    invalid = client.put(
        "/api/company", json=company_payload(city_tier="village"), headers=headers
    )
    assert invalid.status_code == 422
    assert "企业所在地类型" in invalid.json()["detail"]

    saved = client.put(
        "/api/company", json=company_payload(city_tier="county"), headers=headers
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["city_tier"] == "county"

    fetched = client.get("/api/company", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["city_tier"] == "county"
    me = client.get("/api/me", headers=headers).json()
    assert me["company"]["city_tier"] == "county"

    # 允许清空（回退按地区文本推断）
    cleared = client.put(
        "/api/company", json=company_payload(city_tier=""), headers=headers
    )
    assert cleared.status_code == 200
    assert cleared.json()["city_tier"] == ""


def test_tier_change_updates_health_and_calendar_estimates(client):
    username = "city_tier_effect"
    headers = register(client, username, city_tier="urban")
    add_income(client, headers, 400000, "2026-08-10")
    start, end = DateOnly(2026, 7, 1), DateOnly(2026, 9, 30)

    company = load_company(username)
    urban = health_check.estimate_vat_for_range(company, start, end)
    assert urban["vat"] == pytest.approx(4000.0)
    assert urban["surcharges"] == pytest.approx(240.0)
    assert urban["total"] == pytest.approx(4240.0)
    with Session(engine) as session:
        entries = health_check.list_company_entries(session, int(company.id))
    urban_burden = health_check.estimate_quarter_tax(company, entries, start, end)
    assert urban_burden["vat_and_surcharges"] == pytest.approx(4240.0)
    urban_items = filing.calendar_items(
        company, 2026, 10, today=DateOnly(2026, 10, 18)
    )
    urban_vat = next(item for item in urban_items if item["key"] == "vat:2026Q3")
    assert "4,240.00" in urban_vat["estimate"]

    # 设置页改成县城、镇
    saved = client.put(
        "/api/company", json=company_payload(city_tier="county"), headers=headers
    )
    assert saved.status_code == 200, saved.text

    company = load_company(username)
    county = health_check.estimate_vat_for_range(company, start, end)
    assert county["vat"] == pytest.approx(4000.0)
    assert county["surcharges"] == pytest.approx(200.0)
    assert county["total"] == pytest.approx(4200.0)
    with Session(engine) as session:
        entries = health_check.list_company_entries(session, int(company.id))
    county_burden = health_check.estimate_quarter_tax(company, entries, start, end)
    assert county_burden["vat_and_surcharges"] == pytest.approx(4200.0)
    county_items = filing.calendar_items(
        company, 2026, 10, today=DateOnly(2026, 10, 18)
    )
    county_vat = next(item for item in county_items if item["key"] == "vat:2026Q3")
    assert "4,200.00" in county_vat["estimate"]


def test_prompt_and_chat_tool_use_company_tier():
    company = SimpleNamespace(
        name="杭州测试科技有限公司",
        short_name="测试科技",
        taxpayer_type="small",
        industry="批发零售",
        region="浙江省杭州市",
        city_tier="county",
    )
    prompt = prompts._format_company(company)
    assert "企业所在地类型：县城、镇" in prompt

    # 模型即使传了别的档次，也以企业设置为准
    result = tax_calc.execute_tool(
        "small_vat",
        {"sales": 400000, "city_tier": "urban"},
        city_tier_override="county",
    )
    assert result["city_tier"] == "county"
    assert result["surcharges"] == pytest.approx(200.0)


def test_frontend_region_data_is_complete():
    data = json.loads(REGIONS_FILE.read_text(encoding="utf-8"))
    assert len(data) == 31, "应为 31 个省级行政区（不含港澳台）"
    province_names = [province["name"] for province in data]
    assert len(province_names) == len(set(province_names))
    for province in data:
        cities = province["cities"]
        assert cities, province["name"]
        assert len(cities) == len(set(cities)), f"{province['name']} 存在重复城市"

    by_name = {province["name"]: province["cities"] for province in data}
    assert "杭州市" in by_name["浙江省"]
    assert "苏州市" in by_name["江苏省"]
    assert "成都市" in by_name["四川省"]
    assert by_name["上海市"] == ["上海市"]
    for municipality in ("北京市", "天津市", "重庆市"):
        assert by_name[municipality] == [municipality]
