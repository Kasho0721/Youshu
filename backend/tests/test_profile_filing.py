"""D8-A：模型/迁移、Company 与台账新字段、filing 申报日历测试。"""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app.services.legal import LEGAL_VERSION
from app import db
from app.models import Company, HealthReport, LedgerEntry
from app.services import filing

PASSWORD = "password123"

COMPANY_BASE = {
    "name": "测试有限公司",
    "short_name": "测试",
    "taxpayer_type": "small",
    "industry": "批发零售",
    "region": "上海市",
}


# ---------------------------------------------------------------------------
# 迁移：旧库补 5 列 + 默认值 + 幂等
# ---------------------------------------------------------------------------

_OLD_COMPANY_DDL = """
CREATE TABLE company (
    id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    name VARCHAR(100) NOT NULL,
    short_name VARCHAR(50) NOT NULL,
    taxpayer_type VARCHAR(16) NOT NULL DEFAULT 'small',
    industry VARCHAR(50) NOT NULL DEFAULT '',
    region VARCHAR(50) NOT NULL DEFAULT '',
    tax_id VARCHAR(18),
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (user_id)
)
"""

_OLD_LEDGER_ENTRY_DDL = """
CREATE TABLE ledger_entry (
    id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    direction VARCHAR(8) NOT NULL,
    date DATE NOT NULL,
    counterparty_name VARCHAR(200) NOT NULL DEFAULT '',
    counterparty_tax_id VARCHAR(18) NOT NULL DEFAULT '',
    item_summary VARCHAR(500) NOT NULL DEFAULT '',
    amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
    tax_rate NUMERIC(8, 4) NOT NULL DEFAULT 0,
    tax_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
    total NUMERIC(14, 2) NOT NULL DEFAULT 0,
    category VARCHAR(32) NOT NULL DEFAULT '其他',
    invoice_number VARCHAR(32),
    file_id VARCHAR(36),
    note TEXT NOT NULL DEFAULT '',
    source VARCHAR(16) NOT NULL DEFAULT 'manual',
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id)
)
"""

_NEW_COMPANY_COLUMNS = {"entity_type", "employee_count", "total_assets"}
_NEW_LEDGER_COLUMNS = {"needs_review", "review_notes"}


def _table_column_list(engine, table: str) -> list[str]:
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
    return [row[1] for row in rows]


def _table_columns(engine, table: str) -> set[str]:
    return set(_table_column_list(engine, table))


def _table_names(engine) -> set[str]:
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).all()
    return {row[0] for row in rows}


def _make_old_database(tmp_path):
    """D8 之前的旧库：company/ledger_entry 都缺少 D8 新列，且各有一行历史数据。"""
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'old_d8.db').as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql(_OLD_COMPANY_DDL)
        connection.exec_driver_sql(_OLD_LEDGER_ENTRY_DDL)
        connection.exec_driver_sql(
            "INSERT INTO company (id, user_id, name, short_name, taxpayer_type, industry, "
            "region, tax_id, created_at, updated_at) VALUES (1, 1, '测试有限公司', '测试', "
            "'small', '批发零售', '上海市', NULL, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        )
        connection.exec_driver_sql(
            "INSERT INTO ledger_entry (id, company_id, direction, date, counterparty_name, "
            "counterparty_tax_id, item_summary, amount, tax_rate, tax_amount, total, category, "
            "invoice_number, file_id, note, source, created_at, updated_at) VALUES "
            "(1, 1, 'expense', '2026-10-01', '测试供应商', '91320000MA2N7XYZ3K', '办公用品', "
            "100.00, 0.0100, 1.00, 101.00, '办公用品', NULL, NULL, '', 'manual', "
            "'2026-10-01 00:00:00', '2026-10-01 00:00:00')"
        )
    return engine


def test_init_db_migrates_old_company_and_ledger_columns(monkeypatch, tmp_path):
    engine = _make_old_database(tmp_path)
    monkeypatch.setattr(db, "engine", engine)
    assert _NEW_COMPANY_COLUMNS.isdisjoint(_table_columns(engine, "company"))
    assert _NEW_LEDGER_COLUMNS.isdisjoint(_table_columns(engine, "ledger_entry"))

    db.init_db()

    assert _NEW_COMPANY_COLUMNS <= _table_columns(engine, "company")
    assert _NEW_LEDGER_COLUMNS <= _table_columns(engine, "ledger_entry")
    # 旧行能用新模型读回，默认值正确
    with Session(engine) as session:
        company = session.get(Company, 1)
        assert company is not None
        assert company.name == "测试有限公司"
        assert company.entity_type == "company"
        assert company.employee_count is None
        assert company.total_assets is None
        entry = session.get(LedgerEntry, 1)
        assert entry is not None
        assert entry.item_summary == "办公用品"
        assert entry.needs_review is False
        assert entry.review_notes == ""
    # D8 新表由 create_all 建出
    assert "health_report" in _table_names(engine)

    # 幂等：重复 init_db 不报错、不重复加列
    db.init_db()
    for table, new_columns in (
        ("company", _NEW_COMPANY_COLUMNS),
        ("ledger_entry", _NEW_LEDGER_COLUMNS),
    ):
        columns = _table_column_list(engine, table)
        for column in new_columns:
            assert columns.count(column) == 1


def test_fresh_database_has_d8_columns_and_health_report(monkeypatch, tmp_path):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'fresh_d8.db').as_posix()}")
    monkeypatch.setattr(db, "engine", engine)

    db.init_db()
    db.init_db()

    assert _NEW_COMPANY_COLUMNS <= _table_columns(engine, "company")
    assert _NEW_LEDGER_COLUMNS <= _table_columns(engine, "ledger_entry")
    assert "health_report" in _table_names(engine)
    assert {"findings", "tax_estimate", "summary", "data_completeness"} <= _table_columns(
        engine, "health_report"
    )
    assert {"status", "score", "grade"} <= _table_columns(engine, "health_report")
    assert {
        "id",
        "company_id",
        "created_at",
    } <= _table_columns(engine, "health_report")
    # 模型本身可用（D8-B 会写报告）
    assert HealthReport.__tablename__ == "health_report"


# ---------------------------------------------------------------------------
# Company 新字段：PUT/GET/校验
# ---------------------------------------------------------------------------


def _register(client, username: str = "d8_user", **company_overrides):
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": "Bearer " + response.json()["access_token"]}
    payload = dict(COMPANY_BASE)
    payload.update(company_overrides)
    saved = client.put("/api/company", json=payload, headers=headers)
    assert saved.status_code == 200, saved.text
    return headers, saved.json()


def test_company_d8_fields_put_and_get(client):
    headers, company = _register(
        client,
        entity_type="individual_business",
        employee_count=3,
        total_assets=123456.78,
    )
    assert company["entity_type"] == "individual_business"
    assert company["employee_count"] == 3
    assert company["total_assets"] == pytest.approx(123456.78)

    me = client.get("/api/me", headers=headers)
    assert me.status_code == 200
    data = me.json()["company"]
    assert data["entity_type"] == "individual_business"
    assert data["employee_count"] == 3
    assert data["total_assets"] == pytest.approx(123456.78)

    # 不传新字段时使用默认值（entity_type=company，其余为 None）
    resp = client.put("/api/company", json=dict(COMPANY_BASE), headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["entity_type"] == "company"
    assert body["employee_count"] is None
    assert body["total_assets"] is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"entity_type": "partnership"},
        {"employee_count": -1},
        {"total_assets": -0.01},
    ],
)
def test_company_d8_fields_validation(client, overrides):
    headers, _ = _register(client)
    payload = dict(COMPANY_BASE)
    payload.update(overrides)
    resp = client.put("/api/company", json=payload, headers=headers)
    assert resp.status_code == 422
    assert "detail" in resp.json()


# ---------------------------------------------------------------------------
# 台账 needs_review / review_notes
# ---------------------------------------------------------------------------


def _entry_payload(**overrides):
    payload = {
        "direction": "expense",
        "date": "2026-10-01",
        "amount": 100,
        "tax_rate": 0.01,
        "tax_amount": 1,
        "total": 101,
        "category": "办公用品",
        "source": "manual",
    }
    payload.update(overrides)
    return payload


def test_ledger_needs_review_crud(client):
    headers, _ = _register(client)

    created = client.post(
        "/api/ledger",
        json=_entry_payload(needs_review=True, review_notes="购买方名称、金额请核对"),
        headers=headers,
    )
    assert created.status_code == 200, created.text
    entry = created.json()
    assert entry["needs_review"] is True
    assert entry["review_notes"] == "购买方名称、金额请核对"

    listed = client.get("/api/ledger", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["items"][0]["needs_review"] is True
    assert listed.json()["items"][0]["review_notes"] == "购买方名称、金额请核对"

    # 编辑时清除待核对标记
    updated = client.put(
        f"/api/ledger/{entry['id']}",
        json=_entry_payload(needs_review=False, review_notes=""),
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["needs_review"] is False
    assert updated.json()["review_notes"] == ""

    # 默认值：不传时 false + 空
    default_entry = client.post(
        "/api/ledger", json=_entry_payload(date="2026-10-02"), headers=headers
    )
    assert default_entry.status_code == 200
    assert default_entry.json()["needs_review"] is False
    assert default_entry.json()["review_notes"] == ""

    # 超过 2000 字 -> 422
    too_long = client.post(
        "/api/ledger",
        json=_entry_payload(needs_review=True, review_notes="x" * 2001),
        headers=headers,
    )
    assert too_long.status_code == 422
    assert "detail" in too_long.json()


# ---------------------------------------------------------------------------
# filing：申报周期
# ---------------------------------------------------------------------------


def test_filing_periods_small_and_general():
    small = filing.filing_periods("small")
    assert [item["period"] for item in small] == ["quarterly", "quarterly", "monthly"]
    general = filing.filing_periods("general")
    assert [item["period"] for item in general] == ["monthly", "quarterly", "monthly"]
    for item in small + general:
        assert set(item) == {"tax_name", "period"}
        assert item["tax_name"]
    # 一般纳税人增值税按月，小规模按季（暂定）
    assert general[0]["tax_name"] == small[0]["tax_name"] == "增值税及附加税费"


def _company(taxpayer_type: str = "small"):
    return SimpleNamespace(taxpayer_type=taxpayer_type)


# ---------------------------------------------------------------------------
# filing：next_deadlines
# ---------------------------------------------------------------------------

_DEADLINE_KEYS = {"tax_name", "period_label", "due_date", "days_left", "note"}


def test_next_deadlines_2026_10_18_is_8_days():
    items = filing.next_deadlines(_company(), date(2026, 10, 18))
    assert len(items) == 3
    for item in items:
        assert set(item) == _DEADLINE_KEYS
        # 10 月国庆顺延：截止日是 10-26，不是 10-15
        assert item["due_date"] == date(2026, 10, 26)
        assert item["days_left"] == 8
        assert item["note"] == ""
    labels = {item["tax_name"]: item["period_label"] for item in items}
    assert labels["增值税及附加税费"] == "2026年第3季度"
    assert labels["企业所得税预缴"] == "2026年第3季度"
    assert labels["工资薪金个税代扣"] == "2026年9月"


def test_next_deadlines_2026_10_25_is_1_day():
    items = filing.next_deadlines(_company(), date(2026, 10, 25))
    assert all(item["due_date"] == date(2026, 10, 26) for item in items)
    assert all(item["days_left"] == 1 for item in items)


def test_next_deadlines_2027_year_not_covered():
    items = filing.next_deadlines(_company(), date(2027, 3, 1))
    assert len(items) == 3
    for item in items:
        assert item["due_date"] is None
        assert item["days_left"] is None
        assert item["period_label"] is None
        assert "2027" in item["note"]  # 不猜日期，提示更新数据


def test_next_deadlines_general_taxpayer_vat_is_monthly():
    items = filing.next_deadlines(_company("general"), date(2026, 10, 18))
    vat = items[0]
    assert vat["tax_name"] == "增值税及附加税费"
    assert vat["period_label"] == "2026年9月"
    assert vat["due_date"] == date(2026, 10, 26)
    assert vat["days_left"] == 8


def test_next_deadlines_after_deadline_rolls_to_next_month_and_sorts_none_last():
    items = filing.next_deadlines(_company("general"), date(2026, 10, 27))
    due_items = [item for item in items if item["due_date"] is not None]
    # 一般纳税人增值税与工资个税都按月，滚到 11-16（分别申报 2026 年 10 月）
    assert [item["tax_name"] for item in due_items] == ["增值税及附加税费", "工资薪金个税代扣"]
    assert all(item["due_date"] == date(2026, 11, 16) for item in due_items)
    assert all(item["days_left"] == 20 for item in due_items)
    assert all(item["period_label"] == "2026年10月" for item in due_items)
    # 季度项下一步是 2027-01（数据未覆盖），due_date=None 排在最后
    assert items[-1]["due_date"] is None
    none_items = [item for item in items if item["due_date"] is None]
    assert [item["tax_name"] for item in none_items] == ["企业所得税预缴"]
    assert all(item["note"] for item in none_items)


def test_next_deadlines_january_reports_previous_periods():
    items = filing.next_deadlines(_company(), date(2026, 1, 5))
    assert all(item["due_date"] == date(2026, 1, 20) for item in items)
    assert all(item["days_left"] == 15 for item in items)
    labels = {item["tax_name"]: item["period_label"] for item in items}
    assert labels["增值税及附加税费"] == "2025年第4季度"
    assert labels["工资薪金个税代扣"] == "2025年12月"


def test_next_deadlines_missing_data_file_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(filing, "FILING_DEADLINES_PATH", tmp_path / "missing.json")
    items = filing.next_deadlines(_company(), date(2026, 10, 18))
    assert len(items) == 3
    for item in items:
        assert item["due_date"] is None
        assert item["days_left"] is None
        assert item["note"]
