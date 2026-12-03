"""报销人：员工名单、支出账目关联报销人、台账按报销人筛选、旧库迁移。全部为虚构数据。"""

from __future__ import annotations

from sqlalchemy import create_engine

from app.db import _run_sqlite_migrations
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"


def register(client, username: str, tax_id: str = "91310000MA1FL0QH8X") -> dict[str, str]:
    response = client.post(
        "/api/auth/register",
        json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION},
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json={
            "name": "上海测试贸易有限公司",
            "short_name": "测试贸易",
            "taxpayer_type": "small",
            "industry": "批发零售",
            "region": "上海市",
            "tax_id": tax_id,
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def entry(direction: str = "expense", claimant_id: int | None = None, date: str = "2026-10-17", total: float = 100) -> dict:
    return {
        "direction": direction,
        "date": date,
        "counterparty_name": "测试供应商",
        "item_summary": "测试摘要",
        "amount": total,
        "total": total,
        # ALGO-4（origin/main）：收入分类为五大类，这里用 origin 口径的「产品收入」；
        # 按行业收入分类是 D27，本任务不引入。
        "category": "办公用品" if direction == "expense" else "产品收入",
        "source": "manual",
        "claimant_id": claimant_id,
    }


def test_employee_roster_create_list_and_duplicates(client):
    headers = register(client, "claimant_roster")
    assert client.get("/api/employees", headers=headers).json() == []

    first = client.post("/api/employees", json={"name": " 张 三 ", "employee_no": " A 001 "}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["name"] == "张 三" and first.json()["employee_no"] == "A001"

    same = client.post("/api/employees", json={"name": "张 三", "employee_no": "A001"}, headers=headers)
    assert same.status_code == 409

    # 同名不同工号是两个人；工号可空
    assert client.post("/api/employees", json={"name": "张 三", "employee_no": "A002"}, headers=headers).status_code == 200
    assert client.post("/api/employees", json={"name": "李四"}, headers=headers).status_code == 200
    assert client.post("/api/employees", json={"name": "  "}, headers=headers).status_code == 422

    names = [(e["name"], e["employee_no"]) for e in client.get("/api/employees", headers=headers).json()]
    assert names == sorted(names) and len(names) == 3


def test_expense_entry_keeps_claimant_and_ledger_filters_by_it(client):
    headers = register(client, "claimant_ledger")
    zhang = client.post("/api/employees", json={"name": "张三", "employee_no": "A001"}, headers=headers).json()
    li = client.post("/api/employees", json={"name": "李四", "employee_no": "A002"}, headers=headers).json()

    created = client.post("/api/ledger", json=entry(claimant_id=zhang["id"], total=120), headers=headers)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["claimant_id"] == zhang["id"]
    assert body["claimant_name"] == "张三" and body["claimant_no"] == "A001"

    assert client.post("/api/ledger", json=entry(claimant_id=zhang["id"], total=30), headers=headers).status_code == 200
    assert client.post("/api/ledger", json=entry(claimant_id=li["id"], total=50), headers=headers).status_code == 200
    assert client.post("/api/ledger", json=entry(total=7), headers=headers).status_code == 200

    only_zhang = client.get(
        "/api/ledger", params={"month": "2026-10", "claimant_id": zhang["id"]}, headers=headers
    ).json()
    assert len(only_zhang["items"]) == 2
    assert only_zhang["totals"]["expense"] == 150
    assert {item["claimant_name"] for item in only_zhang["items"]} == {"张三"}

    everything = client.get("/api/ledger", params={"month": "2026-10"}, headers=headers).json()
    assert len(everything["items"]) == 4
    assert everything["totals"]["expense"] == 207


def test_income_entry_never_keeps_claimant(client):
    headers = register(client, "claimant_income")
    zhang = client.post("/api/employees", json={"name": "张三"}, headers=headers).json()
    created = client.post("/api/ledger", json=entry(direction="income", claimant_id=zhang["id"]), headers=headers)
    assert created.status_code == 200, created.text
    assert created.json()["claimant_id"] is None


def test_update_changes_and_clears_claimant(client):
    headers = register(client, "claimant_update")
    zhang = client.post("/api/employees", json={"name": "张三"}, headers=headers).json()
    li = client.post("/api/employees", json={"name": "李四"}, headers=headers).json()
    entry_id = client.post("/api/ledger", json=entry(claimant_id=zhang["id"]), headers=headers).json()["id"]

    moved = client.put(f"/api/ledger/{entry_id}", json=entry(claimant_id=li["id"]), headers=headers)
    assert moved.status_code == 200 and moved.json()["claimant_name"] == "李四"
    cleared = client.put(f"/api/ledger/{entry_id}", json=entry(claimant_id=None), headers=headers)
    assert cleared.status_code == 200 and cleared.json()["claimant_id"] is None


def test_claimant_from_another_company_is_rejected(client):
    other = register(client, "claimant_other", tax_id="91310000MA1FL0QH9Y")
    stranger = client.post("/api/employees", json={"name": "王五"}, headers=other).json()

    headers = register(client, "claimant_mine")
    response = client.post("/api/ledger", json=entry(claimant_id=stranger["id"]), headers=headers)
    assert response.status_code == 422
    assert client.post("/api/ledger", json=entry(claimant_id=999999), headers=headers).status_code == 422
    # 名单接口互相隔离
    assert client.get("/api/employees", headers=headers).json() == []


def test_migration_adds_claimant_column_to_old_ledger(tmp_path):
    old_engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    try:
        with old_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE ledger_entry (id INTEGER PRIMARY KEY, company_id INTEGER, direction VARCHAR(8))"
            )
            connection.exec_driver_sql(
                "INSERT INTO ledger_entry (company_id, direction) VALUES (1, 'expense')"
            )
        _run_sqlite_migrations(old_engine)
        _run_sqlite_migrations(old_engine)  # 幂等
        with old_engine.connect() as connection:
            columns = {
                row[1] for row in connection.exec_driver_sql("PRAGMA table_info(ledger_entry)")
            }
            value = connection.exec_driver_sql("SELECT claimant_id FROM ledger_entry").scalar()
    finally:
        old_engine.dispose()
    assert "claimant_id" in columns
    assert value is None
