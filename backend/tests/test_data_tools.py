"""D40-2 只读台账查询工具测试：真实测试库 + 虚构数据，覆盖筛选、汇总与租户隔离。"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import pytest
from sqlmodel import Session

from app.db import engine
from app.models import Company, InvoiceFile, LedgerEntry, User
from app.services import filing, health_check
from app.services.data_tools import (
    DATA_TOOLS,
    DATA_TOOL_NAMES,
    DataToolError,
    build_data_tools,
    execute_data_tool,
)

TODAY = date(2026, 11, 23)  # 固定“今天”：2026Q4（2026-10-01 ~ 2026-12-31）

ITEM_KEYS = {
    "ref",
    "date",
    "direction",
    "counterparty",
    "summary",
    "category",
    "amount",
    "tax_rate",
    "tax_amount",
    "total",
    "has_invoice",
    "has_attachment",
    "needs_review",
    "ai_pending",
}
FORBIDDEN_ITEM_KEYS = {
    "counterparty_tax_id",
    "invoice_number",
    "file_id",
    "note",
    "review_notes",
    "claimant_id",
    "qr_fields",
}


# ---------------------------------------------------------------------------
# 测试数据构造（直接在真实测试库里建 User / Company / LedgerEntry）
# ---------------------------------------------------------------------------


def _make_company(session: Session, username: str, name: str = "测试公司") -> Company:
    user = User(username=username, password_hash="pytest-only-not-a-real-hash")
    session.add(user)
    session.commit()
    session.refresh(user)
    company = Company(user_id=user.id, name=name, short_name=name)
    session.add(company)
    session.commit()
    session.refresh(company)
    return company


def _add_entry(
    session: Session,
    company: Company,
    *,
    direction: str = "expense",
    day: date,
    amount: str = "100.00",
    tax_rate: str = "0.13",
    tax_amount: str = "0.00",
    total: str | None = None,
    category: str = "其他",
    counterparty: str = "",
    summary: str = "",
    invoice_number: str | None = None,
    file_id: str | None = None,
    needs_review: bool = False,
    ai_status: str = "done",
    counterparty_tax_id: str = "",
    note: str = "",
    review_notes: str = "",
    qr_fields: str = "",
) -> LedgerEntry:
    entry = LedgerEntry(
        company_id=company.id,
        direction=direction,
        date=day,
        counterparty_name=counterparty,
        counterparty_tax_id=counterparty_tax_id,
        item_summary=summary,
        amount=Decimal(amount),
        tax_rate=Decimal(tax_rate),
        tax_amount=Decimal(tax_amount),
        total=Decimal(total if total is not None else amount),
        category=category,
        invoice_number=invoice_number,
        file_id=file_id,
        needs_review=needs_review,
        ai_status=ai_status,
        note=note,
        review_notes=review_notes,
        qr_fields=qr_fields,
    )
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return entry


def _query(
    session: Session, company: Company, **arguments: object
) -> dict:
    return execute_data_tool(
        "query_ledger",
        arguments,
        session=session,
        company_id=company.id,
        today=TODAY,
    )


def _summary(
    session: Session, company: Company, **arguments: object
) -> dict:
    return execute_data_tool(
        "ledger_summary",
        arguments,
        session=session,
        company_id=company.id,
        today=TODAY,
    )


# ---------------------------------------------------------------------------
# query_ledger：默认期间 / 返回结构 / 脱敏
# ---------------------------------------------------------------------------


def test_query_ledger_defaults_to_current_quarter_and_returns_safe_shape():
    with Session(engine) as session:
        company = _make_company(session, "user-default-quarter", "甲有限公司")
        oct_entry = _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 1),
            amount="1000.00",
            tax_amount="130.00",
            total="1130.00",
            category="主营业务收入",
            counterparty="Acme Trading",
            summary="咨询服务收入" * 10,  # 超过 40 字，应截断
            invoice_number="INV-A-001",
            file_id=None,
            ai_status="pending",
        )
        dec_entry = _add_entry(
            session,
            company,
            direction="expense",
            day=date(2026, 12, 31),
            amount="200.00",
            tax_amount="26.00",
            total="226.00",
            category="差旅费",
            counterparty="Beta 酒店",
            needs_review=True,
            ai_status="done",
        )
        # 季度外账目：默认期间不应包含
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 9, 30),
            amount="9999.00",
            category="其他收入",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2027, 1, 1),
            amount="8888.00",
            category="其他收入",
        )

        result = _query(session, company)

    assert result["period"] == {"start": "2026-10-01", "end": "2026-12-31"}
    assert result["total_count"] == 2
    assert result["sum_amount"] == 1200.0
    assert result["sum_tax_amount"] == 156.0
    assert result["sum_total"] == 1356.0
    assert result["truncated"] is False
    assert [item["ref"] for item in result["items"]] == [
        f"L{dec_entry.id}",
        f"L{oct_entry.id}",
    ]

    newest, oldest = result["items"]
    assert set(newest) == ITEM_KEYS
    assert set(newest).isdisjoint(FORBIDDEN_ITEM_KEYS)
    assert newest["date"] == "2026-12-31"
    assert newest["direction"] == "expense"
    assert newest["counterparty"] == "Beta 酒店"
    assert newest["needs_review"] is True
    assert newest["ai_pending"] is False
    assert newest["has_invoice"] is False
    assert newest["has_attachment"] is False
    assert newest["amount"] == 200.0
    assert newest["tax_rate"] == 0.13
    assert newest["tax_amount"] == 26.0
    assert newest["total"] == 226.0

    assert oldest["date"] == "2026-10-01"
    assert oldest["direction"] == "income"
    assert len(oldest["summary"]) == 40
    assert oldest["has_invoice"] is True
    assert oldest["ai_pending"] is True


def test_query_ledger_direction_filter():
    with Session(engine) as session:
        company = _make_company(session, "user-direction")
        _add_entry(
            session, company, direction="income", day=date(2026, 10, 2), total="100.00"
        )
        _add_entry(
            session, company, direction="income", day=date(2026, 10, 3), total="200.00"
        )
        _add_entry(
            session, company, direction="expense", day=date(2026, 10, 4), total="300.00"
        )

        income = _query(session, company, direction="income")
        expense = _query(session, company, direction="expense")

    assert income["total_count"] == 2
    assert income["sum_total"] == 300.0
    assert {item["direction"] for item in income["items"]} == {"income"}

    assert expense["total_count"] == 1
    assert expense["sum_total"] == 300.0


def test_query_ledger_category_substring_is_case_insensitive_and_counterparty_too():
    with Session(engine) as session:
        company = _make_company(session, "user-filters")
        _add_entry(
            session,
            company,
            day=date(2026, 10, 1),
            category="差旅费",
            counterparty="ACME Trading",
            total="10.00",
        )
        _add_entry(
            session,
            company,
            day=date(2026, 10, 2),
            category="差旅费/住宿",
            counterparty="Acme Logistics",
            total="20.00",
        )
        _add_entry(
            session,
            company,
            day=date(2026, 10, 3),
            category="业务招待",
            counterparty="Beta 咨询",
            total="30.00",
        )
        _add_entry(
            session,
            company,
            day=date(2026, 10, 4),
            category="Travel",
            counterparty="Gamma",
            total="40.00",
        )
        _add_entry(
            session,
            company,
            day=date(2026, 10, 5),
            category="TRAVEL-EXTRA",
            counterparty="Delta",
            total="50.00",
        )

        by_category = _query(session, company, category="差旅费")
        by_part = _query(session, company, category="住宿")
        by_short_entertain = _query(session, company, category="招待")
        by_lower_ascii = _query(session, company, category="travel")
        by_upper_ascii = _query(session, company, category="TRAVEL")
        by_counterparty = _query(session, company, counterparty="acme")
        by_full_name = _query(session, company, counterparty="acme trading")

    assert by_category["total_count"] == 2
    assert {item["category"] for item in by_category["items"]} == {
        "差旅费",
        "差旅费/住宿",
    }

    assert by_part["total_count"] == 1
    assert by_part["items"][0]["category"] == "差旅费/住宿"

    # D40-4.1：子串匹配，「招待」可命中「业务招待」
    assert by_short_entertain["total_count"] == 1
    assert by_short_entertain["items"][0]["category"] == "业务招待"

    # 分类匹配和对方单位一样不区分大小写（ASCII）
    assert by_lower_ascii["total_count"] == 2
    assert by_upper_ascii["total_count"] == 2
    assert {item["category"] for item in by_lower_ascii["items"]} == {
        "Travel",
        "TRAVEL-EXTRA",
    }

    assert by_counterparty["total_count"] == 2
    assert {item["counterparty"] for item in by_counterparty["items"]} == {
        "ACME Trading",
        "Acme Logistics",
    }
    assert by_counterparty["sum_total"] == 30.0

    assert by_full_name["total_count"] == 1


def _category_description(tools: list[dict]) -> str:
    """取 query_ledger.category 的 schema 描述。"""
    for tool in tools:
        if tool["function"]["name"] == "query_ledger":
            return tool["function"]["parameters"]["properties"]["category"]["description"]
    raise AssertionError("query_ledger 工具不存在")


def test_build_data_tools_lists_only_current_company_categories_by_usage():
    with Session(engine) as session:
        company = _make_company(session, "user-build-tools-a", "甲公司")
        other = _make_company(session, "user-build-tools-b", "乙公司")
        for day in (1, 2, 3):
            _add_entry(
                session,
                company,
                day=date(2026, 10, day),
                category="业务招待",
                total="10.00",
            )
        _add_entry(
            session, company, day=date(2026, 10, 4), category="差旅交通", total="20.00"
        )
        _add_entry(
            session,
            other,
            day=date(2026, 10, 5),
            category="其他公司专属分类",
            total="30.00",
        )
        snapshot = copy.deepcopy(DATA_TOOLS)

        tools = build_data_tools(session, company.id)
        other_tools = build_data_tools(session, other.id)

    description = _category_description(tools)
    listed = description.split("本企业台账已用分类：", 1)[1].rstrip("。").split("、")
    # 使用次数多的在前；只包含本企业分类
    assert listed == ["业务招待", "差旅交通"]
    assert "其他公司专属分类" not in description
    assert (
        _category_description(other_tools)
        == "分类名称，包含匹配，例如「招待」可匹配「业务招待费」；不填则不按分类筛选。"
        "本企业台账已用分类：其他公司专属分类。"
    )

    # 深拷贝：模块级 DATA_TOOLS 未被修改；改返回值也不影响模块级定义
    assert DATA_TOOLS == snapshot
    tools[0]["function"]["parameters"]["properties"]["category"]["description"] = "changed"
    assert _category_description(DATA_TOOLS) != "changed"
    assert _category_description(DATA_TOOLS) == _category_description(snapshot)


def test_build_data_tools_without_entries_appends_nothing():
    with Session(engine) as session:
        company = _make_company(session, "user-build-tools-empty")
        tools = build_data_tools(session, company.id)

    assert tools == DATA_TOOLS
    assert tools is not DATA_TOOLS
    assert _category_description(tools) == _category_description(DATA_TOOLS)
    assert "本企业台账已用分类" not in _category_description(tools)


def test_build_data_tools_lists_at_most_30_categories():
    with Session(engine) as session:
        company = _make_company(session, "user-build-tools-limit")
        for index in range(35):
            _add_entry(
                session,
                company,
                day=date(2026, 10, 1),
                category=f"分类{index:02d}",
                total="1.00",
            )
        tools = build_data_tools(session, company.id)

    description = _category_description(tools)
    listed = description.split("本企业台账已用分类：", 1)[1].rstrip("。").split("、")
    assert len(listed) == 30


def test_zero_result_hint_and_filters_are_only_added_when_filters_given():
    with Session(engine) as session:
        company = _make_company(session, "user-hint-filters")
        _add_entry(
            session,
            company,
            day=date(2026, 10, 1),
            category="业务招待",
            total="100.00",
        )
        # direction 不算筛选条件触发器：0 条结果时不加 hint / filters
        unfiltered = _query(session, company, direction="income")
        filtered = _query(
            session,
            company,
            category="招待费",
            counterparty="不存在单位",
            min_total=1000,
            max_total=2000,
            needs_review=True,
        )

    assert unfiltered["total_count"] == 0
    assert "hint" not in unfiltered
    assert "filters" not in unfiltered

    assert filtered["total_count"] == 0
    assert filtered["filters"] == {
        "category": "招待费",
        "counterparty": "不存在单位",
        "min_total": 1000.0,
        "max_total": 2000.0,
        "needs_review": True,
    }
    hint = filtered["hint"]
    assert "按以上条件未查到记录" in hint
    assert "本期间台账已有分类：业务招待" in hint
    assert "可放宽或去掉 category / counterparty 条件" in hint
    assert "请勿据此断言金额为 0" in hint


def test_zero_result_hint_categories_follow_period_and_direction_only():
    with Session(engine) as session:
        company = _make_company(session, "user-hint-period")
        _add_entry(
            session,
            company,
            direction="expense",
            day=date(2026, 10, 2),
            category="业务招待",
            total="10.00",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 3),
            category="商品销售收入",
            total="20.00",
        )
        # 季度外（2026Q3）的分类不能出现在默认期间 2026Q4 的 hint 里
        _add_entry(
            session,
            company,
            direction="expense",
            day=date(2026, 7, 15),
            category="上季度分类",
            total="30.00",
        )

        result = _query(session, company, direction="expense", category="招待费")

    hint = result["hint"]
    assert "本期间台账已有分类：业务招待" in hint
    assert "商品销售收入" not in hint
    assert "上季度分类" not in hint


def test_zero_result_hint_reports_empty_period():
    with Session(engine) as session:
        company = _make_company(session, "user-hint-empty-period")
        _add_entry(
            session,
            company,
            day=date(2026, 7, 15),
            category="业务招待",
            total="10.00",
        )
        result = _query(session, company, category="招待费")

    assert "本期间没有任何台账记录。" in result["hint"]
    assert "本期间台账已有分类" not in result["hint"]


def test_zero_result_hint_lists_at_most_15_categories():
    with Session(engine) as session:
        company = _make_company(session, "user-hint-limit")
        for index in range(20):
            _add_entry(
                session,
                company,
                day=date(2026, 10, 1),
                category=f"分类{index:02d}",
                total="1.00",
            )
        result = _query(session, company, category="招待费")

    listed = (
        result["hint"]
        .split("本期间台账已有分类：", 1)[1]
        .split("；", 1)[0]
        .split("、")
    )
    assert len(listed) == 15


def test_query_ledger_total_range_and_needs_review_filters():
    with Session(engine) as session:
        company = _make_company(session, "user-range")
        _add_entry(
            session,
            company,
            day=date(2026, 10, 1),
            total="100.00",
            needs_review=False,
        )
        _add_entry(
            session,
            company,
            day=date(2026, 10, 2),
            total="250.00",
            needs_review=True,
        )
        _add_entry(
            session,
            company,
            day=date(2026, 10, 3),
            total="400.00",
            needs_review=False,
        )

        min_only = _query(session, company, min_total=200)
        max_only = _query(session, company, max_total=300)
        between = _query(session, company, min_total=200, max_total=300)
        review = _query(session, company, needs_review=True)
        reviewed = _query(session, company, needs_review=False)

    assert min_only["total_count"] == 2
    assert max_only["total_count"] == 2
    assert between["total_count"] == 1
    assert between["sum_total"] == 250.0
    assert review["total_count"] == 1
    assert review["items"][0]["needs_review"] is True
    assert reviewed["total_count"] == 2


def test_query_ledger_sums_cover_all_matches_while_items_are_limited():
    with Session(engine) as session:
        company = _make_company(session, "user-sums")
        for index in range(1, 13):
            _add_entry(
                session,
                company,
                direction="income",
                day=date(2026, 10, 1) + timedelta(days=index - 1),
                amount=f"{index}.00",
                tax_amount="0.00",
                total=f"{index}.00",
            )

        result = _query(session, company, limit=5)

    assert result["total_count"] == 12
    assert result["sum_amount"] == 78.0  # 1+2+…+12，覆盖全部命中
    assert result["sum_tax_amount"] == 0.0
    assert result["sum_total"] == 78.0
    assert result["truncated"] is True
    assert len(result["items"]) == 5
    assert [item["date"] for item in result["items"]] == [
        "2026-10-12",
        "2026-10-11",
        "2026-10-10",
        "2026-10-09",
        "2026-10-08",
    ]


def test_query_ledger_limit_is_clamped_silently():
    with Session(engine) as session:
        company = _make_company(session, "user-limit")
        for _ in range(25):
            _add_entry(
                session, company, day=date(2026, 11, 1), amount="1.00", total="1.00"
            )

        zero = _query(session, company, limit=0)
        huge = _query(session, company, limit=99)

    assert zero["total_count"] == 25
    assert len(zero["items"]) == 1
    assert zero["truncated"] is True

    assert huge["total_count"] == 25
    assert len(huge["items"]) == 20
    assert huge["truncated"] is True


def test_query_ledger_orders_same_day_by_id_desc():
    with Session(engine) as session:
        company = _make_company(session, "user-order")
        first = _add_entry(session, company, day=date(2026, 10, 5))
        second = _add_entry(session, company, day=date(2026, 10, 5))
        third = _add_entry(session, company, day=date(2026, 10, 5))

        result = _query(session, company)

    assert [item["ref"] for item in result["items"]] == [
        f"L{third.id}",
        f"L{second.id}",
        f"L{first.id}",
    ]


def test_query_ledger_item_flags_for_invoice_attachment_and_ai_status():
    with Session(engine) as session:
        company = _make_company(session, "user-flags")
        invoice_file = InvoiceFile(
            id="file-flag-1",
            company_id=company.id,
            original_name="invoice.pdf",
            stored_path="/tmp/never-returned.pdf",
            mime="application/pdf",
            size=10,
        )
        session.add(invoice_file)
        session.commit()
        entry = _add_entry(
            session,
            company,
            direction="expense",
            day=date(2026, 10, 8),
            invoice_number="INV-FLAG-1",
            file_id=invoice_file.id,
            ai_status="running",
            needs_review=True,
        )

        result = _query(session, company)
        other = _add_entry(
            session, company, day=date(2026, 10, 9), ai_status="failed"
        )
        result_with_other = _query(session, company)

    item = result["items"][0]
    assert item["ref"] == f"L{entry.id}"
    assert item["has_invoice"] is True
    assert item["has_attachment"] is True
    assert item["ai_pending"] is True
    assert item["needs_review"] is True

    other_item = next(
        item for item in result_with_other["items"] if item["ref"] == f"L{other.id}"
    )
    assert other_item["has_invoice"] is False
    assert other_item["has_attachment"] is False
    assert other_item["ai_pending"] is False


# ---------------------------------------------------------------------------
# 多租户隔离 + 伪造参数
# ---------------------------------------------------------------------------


def test_query_ledger_isolates_companies():
    with Session(engine) as session:
        company_a = _make_company(session, "user-iso-a", "A 公司")
        company_b = _make_company(session, "user-iso-b", "B 公司")
        entry_a = _add_entry(
            session,
            company_a,
            direction="income",
            day=date(2026, 10, 10),
            total="100.00",
            counterparty="A 客户",
        )
        entry_b = _add_entry(
            session,
            company_b,
            direction="income",
            day=date(2026, 10, 10),
            total="999.00",
            counterparty="B 客户",
            invoice_number="INV-B-ONLY",
            counterparty_tax_id="91330100BBBBBBBBB",
        )

        result_a = _query(session, company_a)
        result_b = _query(session, company_b)

    assert result_a["total_count"] == 1
    assert result_a["sum_total"] == 100.0
    assert [item["ref"] for item in result_a["items"]] == [f"L{entry_a.id}"]
    assert f"L{entry_b.id}" not in {item["ref"] for item in result_a["items"]}
    assert "B 客户" not in json.dumps(result_a, ensure_ascii=False)

    assert result_b["total_count"] == 1
    assert result_b["sum_total"] == 999.0
    assert [item["ref"] for item in result_b["items"]] == [f"L{entry_b.id}"]


def test_ledger_summary_isolates_companies():
    with Session(engine) as session:
        company_a = _make_company(session, "user-sum-iso-a", "A 公司")
        company_b = _make_company(session, "user-sum-iso-b", "B 公司")
        _add_entry(
            session,
            company_a,
            direction="income",
            day=date(2026, 10, 1),
            amount="100.00",
            total="100.00",
            category="A 收入",
        )
        _add_entry(
            session,
            company_a,
            direction="income",
            day=date(2026, 10, 2),
            amount="300.00",
            total="300.00",
            category="A 收入",
        )
        _add_entry(
            session,
            company_b,
            direction="income",
            day=date(2026, 10, 3),
            amount="999.00",
            total="999.00",
            category="B 收入",
        )

        result = _summary(
            session, company_a, direction="income", group_by="category"
        )

    assert result["total_count"] == 2
    assert result["sum_total"] == 400.0
    assert result["groups"] == [
        {
            "key": "A 收入",
            "count": 2,
            "sum_amount": 400.0,
            "sum_total": 400.0,
        }
    ]


def test_company_id_and_unknown_argument_keys_are_rejected():
    with Session(engine) as session:
        company = _make_company(session, "user-fake")
        for arguments in (
            {"company_id": 1},
            {"direction": "income", "company_id": 2},
            {"not_a_real_parameter": "x"},
        ):
            with pytest.raises(DataToolError):
                _query(session, company, **arguments)
            summary_arguments = {
                "direction": "income",
                "group_by": "category",
                **arguments,
            }
            with pytest.raises(DataToolError):
                _summary(session, company, **summary_arguments)


def test_unknown_tool_name_is_rejected():
    with Session(engine) as session:
        company = _make_company(session, "user-unknown-tool")
        with pytest.raises(DataToolError) as excinfo:
            execute_data_tool(
                "delete_everything",
                {},
                session=session,
                company_id=company.id,
                today=TODAY,
            )
    assert "未知" in str(excinfo.value)


def test_wrong_parameter_types_are_rejected():
    bad_query_arguments = [
        {"direction": "both"},
        {"category": 1},
        {"counterparty": 1},
        {"min_total": "100"},
        {"max_total": True},
        {"needs_review": "yes"},
        {"limit": "10"},
        {"limit": 1.5},
        {"start": 20261001, "end": "2026-12-31"},
        {"start": "2026/10/01", "end": "2026-12-31"},
    ]
    with Session(engine) as session:
        company = _make_company(session, "user-types")
        for arguments in bad_query_arguments:
            with pytest.raises(DataToolError):
                _query(session, company, **arguments)

        with pytest.raises(DataToolError):
            execute_data_tool(
                "query_ledger",
                ["not", "a", "dict"],
                session=session,
                company_id=company.id,
                today=TODAY,
            )


# ---------------------------------------------------------------------------
# 日期校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [
        {"start": "2026-10-01"},  # 单边 start
        {"end": "2026-12-31"},  # 单边 end
        {"start": "2026-13-01", "end": "2026-12-31"},  # 月份非法
        {"start": "2026-02-30", "end": "2026-03-01"},  # 日期不存在
        {"start": "2026-12-31", "end": "2026-10-01"},  # start > end
        {"start": "2024-01-01", "end": "2025-01-02"},  # 368 天（含首尾）
    ],
)
def test_bad_periods_are_rejected(arguments):
    with Session(engine) as session:
        company = _make_company(session, "user-bad-period")
        with pytest.raises(DataToolError):
            _query(session, company, **arguments)
        with pytest.raises(DataToolError):
            _summary(
                session,
                company,
                direction="income",
                group_by="month",
                **arguments,
            )


def test_period_of_366_days_inclusive_is_allowed():
    with Session(engine) as session:
        company = _make_company(session, "user-366")
        _add_entry(session, company, day=date(2026, 1, 1), total="1.00")

        result = _query(
            session, company, start="2026-01-01", end="2027-01-01"
        )

    assert result["period"] == {"start": "2026-01-01", "end": "2027-01-01"}
    assert result["total_count"] == 1


# ---------------------------------------------------------------------------
# 返回结果脱敏
# ---------------------------------------------------------------------------


def test_results_never_contain_tax_id_invoice_number_or_other_private_fields():
    sensitive_tax_id = "91330100SECRETTAX"
    sensitive_invoice = "INV-SECRET-0001"
    sensitive_file_id = "file-SECRET-0001"
    with Session(engine) as session:
        company = _make_company(session, "user-sensitive")
        session.add(
            InvoiceFile(
                id=sensitive_file_id,
                company_id=company.id,
                original_name="secret.pdf",
                stored_path="/secret/path.pdf",
                mime="application/pdf",
                size=1,
            )
        )
        session.commit()
        entry = _add_entry(
            session,
            company,
            direction="expense",
            day=date(2026, 10, 9),
            total="123.45",
            category="差旅费",
            counterparty="敏感客户",
            counterparty_tax_id=sensitive_tax_id,
            invoice_number=sensitive_invoice,
            file_id=sensitive_file_id,
            note="note-SECRET",
            review_notes="review-SECRET",
            qr_fields="invoice_number,qr-SECRET",
        )

        query_result = _query(session, company)
        summary_result = _summary(
            session, company, direction="expense", group_by="counterparty"
        )

    serialized = json.dumps([query_result, summary_result], ensure_ascii=False)
    for secret in (
        sensitive_tax_id,
        sensitive_invoice,
        sensitive_file_id,
        "note-SECRET",
        "review-SECRET",
        "qr-SECRET",
    ):
        assert secret not in serialized

    item = query_result["items"][0]
    assert item["ref"] == f"L{entry.id}"
    assert set(item) == ITEM_KEYS
    assert set(item).isdisjoint(FORBIDDEN_ITEM_KEYS)


# ---------------------------------------------------------------------------
# ledger_summary：分组 / 排序 / 其他合并 / 月份
# ---------------------------------------------------------------------------


def test_ledger_summary_groups_by_category_sorted_by_sum_total_desc():
    with Session(engine) as session:
        company = _make_company(session, "user-summary-category")
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 1),
            amount="300.00",
            total="400.00",
            category="A 收入",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 2),
            amount="80.00",
            total="400.00",
            category="A 收入",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 3),
            amount="300.00",
            total="300.00",
            category="C 收入",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 4),
            amount="50.00",
            total="50.00",
            category="B 收入",
        )

        result = _summary(
            session, company, direction="income", group_by="category"
        )

    assert result["period"] == {"start": "2026-10-01", "end": "2026-12-31"}
    assert result["direction"] == "income"
    assert result["group_by"] == "category"
    assert result["total_count"] == 4
    assert result["sum_total"] == 1150.0
    assert [group["key"] for group in result["groups"]] == [
        "A 收入",
        "C 收入",
        "B 收入",
    ]
    assert result["groups"][0] == {
        "key": "A 收入",
        "count": 2,
        "sum_amount": 380.0,
        "sum_total": 800.0,
    }


def test_ledger_summary_empty_counterparty_uses_placeholder_key():
    with Session(engine) as session:
        company = _make_company(session, "user-summary-counterparty")
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 1),
            total="100.00",
            counterparty="",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 2),
            total="200.00",
            counterparty="   ",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 3),
            total="300.00",
            counterparty="Acme",
        )

        result = _summary(
            session, company, direction="income", group_by="counterparty"
        )

    groups = {group["key"]: group for group in result["groups"]}
    assert "（未填写）" in groups
    assert groups["（未填写）"]["count"] == 2
    assert groups["（未填写）"]["sum_total"] == 300.0
    assert "Acme" in groups


def test_ledger_summary_month_keys_are_chronological():
    with Session(engine) as session:
        company = _make_company(session, "user-summary-month")
        # 9 月账目应被默认季度排除
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 9, 30),
            total="9999.00",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 10, 5),
            total="50.00",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 11, 5),
            total="500.00",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 12, 5),
            total="100.00",
        )

        result = _summary(session, company, direction="income", group_by="month")

    assert result["total_count"] == 3
    assert result["sum_total"] == 650.0
    assert [group["key"] for group in result["groups"]] == [
        "2026-10",
        "2026-11",
        "2026-12",
    ]
    assert [group["sum_total"] for group in result["groups"]] == [50.0, 500.0, 100.0]


def test_ledger_summary_merges_groups_beyond_ten_into_other():
    with Session(engine) as session:
        company = _make_company(session, "user-summary-other")
        for index in range(1, 13):
            _add_entry(
                session,
                company,
                direction="income",
                day=date(2026, 10, 1),
                amount=f"{index}.00",
                total=f"{index}.00",
                category=f"分类{index:02d}",
            )

        result = _summary(
            session, company, direction="income", group_by="category"
        )

    assert result["total_count"] == 12
    assert result["sum_total"] == 78.0
    assert len(result["groups"]) == 11
    assert [group["key"] for group in result["groups"][:10]] == [
        f"分类{index:02d}" for index in range(12, 2, -1)
    ]
    assert result["groups"][-1] == {
        "key": "其他",
        "count": 2,
        "sum_amount": 3.0,
        "sum_total": 3.0,
    }


def test_ledger_summary_requires_direction_and_group_by():
    with Session(engine) as session:
        company = _make_company(session, "user-summary-required")
        for arguments in (
            {"group_by": "category"},
            {"direction": "income"},
            {"direction": "all", "group_by": "category"},
            {"direction": "income", "group_by": "week"},
        ):
            with pytest.raises(DataToolError):
                _summary(session, company, **arguments)


# ---------------------------------------------------------------------------
# Schema 契约（DeepSeek strict 子集）
# ---------------------------------------------------------------------------

FORBIDDEN_SCHEMA_KEYWORDS = {
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
}


def _walk_schema(schema: object):
    if isinstance(schema, dict):
        yield schema
        for value in schema.values():
            yield from _walk_schema(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _walk_schema(value)


def test_data_tools_schema_contract():
    assert DATA_TOOL_NAMES == (
        "query_ledger",
        "ledger_summary",
        "estimate_tax",
        "filing_status",
    )
    assert [tool["function"]["name"] for tool in DATA_TOOLS] == list(
        DATA_TOOL_NAMES
    )

    for tool in DATA_TOOLS:
        function = tool["function"]
        parameters = function["parameters"]
        assert parameters["additionalProperties"] is False
        assert function["description"]
        assert function["description"].strip()
        for keyword in FORBIDDEN_SCHEMA_KEYWORDS:
            assert not any(
                keyword in schema for schema in _walk_schema(parameters)
            ), f"{function['name']} 不应包含 {keyword}"

        properties = parameters["properties"]
        assert set(parameters["required"]) <= set(properties)
        for name, schema in properties.items():
            assert schema.get("description"), f"{name} 缺少中文描述"
        assert "company_id" not in properties
        for enum_field in ("direction", "group_by", "period"):
            if enum_field in properties:
                assert "enum" in properties[enum_field]


# ---------------------------------------------------------------------------
# estimate_tax：与 health_check 同口径 / 累计所得税 / 参数校验 / 租户隔离
# ---------------------------------------------------------------------------

ESTIMATE_PERIODS = (
    "this_month",
    "last_month",
    "this_quarter",
    "last_quarter",
    "this_year",
)


def _estimate(
    session: Session, company: Company, **arguments: object
) -> dict:
    return execute_data_tool(
        "estimate_tax",
        arguments,
        session=session,
        company_id=company.id,
        today=TODAY,
    )


def _filing_tool(session: Session, company: Company, **arguments: object) -> dict:
    return execute_data_tool(
        "filing_status",
        arguments,
        session=session,
        company_id=company.id,
        today=TODAY,
    )


def _expect_money(value: object) -> float:
    decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(
        decimal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def _expect_rate(value: object) -> float:
    decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(
        decimal_value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    )


def _assert_no_decimal(value: object) -> None:
    assert not isinstance(value, Decimal), f"Decimal 泄漏：{value!r}"
    if isinstance(value, dict):
        for key, item in value.items():
            assert isinstance(key, str)
            _assert_no_decimal(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_decimal(item)


def _seed_estimate_entries(session: Session, company: Company) -> None:
    """覆盖本月/上月/本季/上季/全年，以及跨年边界。"""
    rows = [
        ("income", date(2025, 12, 31), "77777.00", "主营业务收入"),
        ("income", date(2026, 1, 10), "50000.00", "主营业务收入"),
        ("expense", date(2026, 2, 15), "20000.00", "差旅费"),
        ("income", date(2026, 3, 5), "80000.00", "主营业务收入"),
        ("expense", date(2026, 4, 10), "30000.00", "业务招待"),
        ("income", date(2026, 7, 1), "120000.00", "主营业务收入"),
        ("expense", date(2026, 8, 20), "50000.00", "差旅费"),
        ("income", date(2026, 9, 30), "90000.00", "主营业务收入"),
        ("income", date(2026, 10, 5), "200000.00", "主营业务收入"),
        ("expense", date(2026, 11, 10), "60000.00", "差旅费"),
        ("income", date(2026, 12, 20), "150000.00", "主营业务收入"),
        ("income", date(2027, 1, 1), "88888.00", "主营业务收入"),
    ]
    for direction, day, amount, category in rows:
        _add_entry(
            session,
            company,
            direction=direction,
            day=day,
            amount=amount,
            total=amount,
            category=category,
        )


def _expected_tax_bounds(period: str, today: date) -> tuple[date, date]:
    if period == "this_month":
        return health_check.month_bounds(today)
    if period == "last_month":
        first_of_this_month = date(today.year, today.month, 1)
        return health_check.month_bounds(first_of_this_month - timedelta(days=1))
    if period == "this_quarter":
        return health_check.quarter_bounds(today)
    if period == "last_quarter":
        return health_check.previous_quarter_bounds(today)
    return health_check.ytd_bounds(today)


@pytest.mark.parametrize("period", ESTIMATE_PERIODS)
def test_estimate_tax_matches_health_check_for_every_period(period):
    with Session(engine) as session:
        company = _make_company(session, f"user-estimate-{period}")
        _seed_estimate_entries(session, company)
        entries = health_check.list_company_entries(session, company.id)
        start, end = _expected_tax_bounds(period, TODAY)
        expected_vat = health_check.estimate_vat_for_range(
            company, start, end, entries=entries
        )
        income_start = date(end.year, 1, 1)
        expected_income = health_check.estimate_income_tax_for_range(
            company, income_start, end, entries=entries
        )
        result = _estimate(session, company, period=period)

    assert result["period"] == {
        "key": period,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    assert result["is_estimate"] is True
    assert result["note"] == "以上均为根据已录入台账的估算，实际应纳税额以申报结果为准。"

    vat = result["vat"]
    assert vat["income_amount"] == _expect_money(expected_vat["income_amount"])
    assert vat["vat"] == _expect_money(expected_vat["vat"])
    assert vat["surcharges"] == _expect_money(expected_vat["surcharges"])
    assert vat["total"] == _expect_money(expected_vat["total"])
    assert vat["exempt"] == expected_vat["exempt"]
    assert vat["text"] == expected_vat["text"]

    income_tax = result["income_tax"]
    assert income_tax["range"] == {
        "start": income_start.isoformat(),
        "end": end.isoformat(),
    }
    assert income_tax["name"] == expected_income["name"]
    assert income_tax["income_amount"] == _expect_money(
        expected_income["income_amount"]
    )
    assert income_tax["expense_amount"] == _expect_money(
        expected_income["expense_amount"]
    )
    assert income_tax["profit"] == _expect_money(expected_income["profit"])
    assert income_tax["adjustment"] == _expect_money(
        expected_income["adjustment"]
    )
    assert income_tax["taxable_income"] == _expect_money(
        expected_income["taxable_income"]
    )
    assert income_tax["income_tax_rate"] == _expect_rate(
        expected_income["income_tax_rate"]
    )
    assert income_tax["income_tax"] == _expect_money(
        expected_income["income_tax"]
    )
    assert income_tax["note"] == expected_income["note"]
    assert income_tax["text"] == expected_income["text"]

    expected_policy_ids = list(
        dict.fromkeys(
            expected_vat["policy_ids"] + expected_income["policy_ids"]
        )
    )
    assert result["policy_ids"] == expected_policy_ids

    json.dumps(result, ensure_ascii=False)
    _assert_no_decimal(result)


def test_this_quarter_income_tax_range_starts_on_january_first():
    with Session(engine) as session:
        company = _make_company(session, "user-estimate-january")
        _seed_estimate_entries(session, company)
        result = _estimate(session, company, period="this_quarter")

    assert result["period"] == {
        "key": "this_quarter",
        "start": "2026-10-01",
        "end": "2026-12-31",
    }
    assert result["income_tax"]["range"] == {
        "start": "2026-01-01",
        "end": "2026-12-31",
    }
    # 增值税只看本季度收入；所得税按 1 月 1 日起的累计收入
    assert result["vat"]["income_amount"] == 350000.0
    assert result["income_tax"]["income_amount"] == 690000.0


def test_last_month_in_january_uses_december_and_previous_tax_year():
    with Session(engine) as session:
        company = _make_company(session, "user-estimate-cross-year")
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2025, 12, 10),
            amount="10000.00",
            total="10000.00",
        )
        _add_entry(
            session,
            company,
            direction="income",
            day=date(2026, 1, 10),
            amount="5000.00",
            total="5000.00",
        )
        result = execute_data_tool(
            "estimate_tax",
            {"period": "last_month"},
            session=session,
            company_id=company.id,
            today=date(2026, 1, 15),
        )

    assert result["period"] == {
        "key": "last_month",
        "start": "2025-12-01",
        "end": "2025-12-31",
    }
    assert result["income_tax"]["range"] == {
        "start": "2025-01-01",
        "end": "2025-12-31",
    }
    assert result["income_tax"]["income_amount"] == 10000.0


@pytest.mark.parametrize(
    "arguments",
    [
        {},  # 缺少 period
        {"period": None},  # period 为空
        {"period": "next_month"},  # 未知 period
        {"period": 2026},  # 类型错误
        {"period": "this_quarter", "company_id": 1},  # 伪造 company_id
        {"period": "this_quarter", "not_a_real_parameter": "x"},
    ],
)
def test_estimate_tax_rejects_bad_arguments(arguments):
    with Session(engine) as session:
        company = _make_company(session, "user-estimate-bad")
        with pytest.raises(DataToolError):
            _estimate(session, company, **arguments)


def test_estimate_tax_isolates_companies_and_rejects_missing_company():
    with Session(engine) as session:
        company_a = _make_company(session, "user-tax-iso-a", "A 公司")
        company_b = _make_company(session, "user-tax-iso-b", "B 公司")
        _add_entry(
            session,
            company_a,
            direction="income",
            day=date(2026, 10, 5),
            amount="10000.00",
            total="10000.00",
        )
        _add_entry(
            session,
            company_b,
            direction="income",
            day=date(2026, 10, 6),
            amount="999999.00",
            total="999999.00",
        )

        result_a = _estimate(session, company_a, period="this_quarter")
        result_b = _estimate(session, company_b, period="this_quarter")
        missing_id = int(company_b.id) + 1_000_000
        with pytest.raises(DataToolError) as excinfo:
            execute_data_tool(
                "estimate_tax",
                {"period": "this_quarter"},
                session=session,
                company_id=missing_id,
                today=TODAY,
            )
        with pytest.raises(DataToolError) as filing_excinfo:
            execute_data_tool(
                "filing_status",
                {},
                session=session,
                company_id=missing_id,
                today=TODAY,
            )

    assert result_a["vat"]["income_amount"] == 10000.0
    assert result_a["income_tax"]["income_amount"] == 10000.0
    assert "999999" not in json.dumps(result_a, ensure_ascii=False)

    assert result_b["vat"]["income_amount"] == 999999.0
    assert "企业资料不存在" in str(excinfo.value)
    assert "企业资料不存在" in str(filing_excinfo.value)


# ---------------------------------------------------------------------------
# filing_status：与 filing 服务一致 / 白名单 / 参数校验 / 10 条上限
# ---------------------------------------------------------------------------

DEADLINE_COMMON_KEYS = {"tax_name", "period_label", "due_date", "days_left", "note"}
DEADLINE_UPCOMING_KEYS = DEADLINE_COMMON_KEYS | {"overdue_days", "overdue"}


def _assert_deadline_list(actual, expected, *, include_overdue: bool) -> None:
    allowed = DEADLINE_UPCOMING_KEYS if include_overdue else DEADLINE_COMMON_KEYS | {
        "overdue_days"
    }
    assert len(actual) == min(10, len(expected))
    for actual_item, expected_item in zip(actual, expected):
        assert set(actual_item) <= allowed
        assert actual_item["tax_name"] == expected_item["tax_name"]
        assert actual_item["period_label"] == expected_item["period_label"]
        due_date = expected_item["due_date"]
        assert actual_item["due_date"] == (
            due_date.isoformat() if due_date else None
        )
        if "days_left" in expected_item:
            assert actual_item.get("days_left") == expected_item["days_left"]
        else:
            assert "days_left" not in actual_item
        if expected_item.get("note"):
            assert actual_item["note"] == expected_item["note"]
        else:
            assert "note" not in actual_item
        if include_overdue:
            assert actual_item["overdue"] is bool(expected_item.get("overdue"))
        else:
            assert "overdue" not in actual_item


def test_filing_status_matches_filing_service_and_whitelists_fields():
    with Session(engine) as session:
        company = _make_company(session, "user-filing-status", "申报公司")
        # 入驻日提前，让 60 天内的历史未申报项进入 overdue
        company.created_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
        session.add(company)
        session.commit()
        session.refresh(company)

        expected_next = filing.next_deadlines(company, TODAY)
        expected_overdue = filing.overdue_items(company, TODAY)
        expected_upcoming = filing.upcoming_items(company, TODAY, days=30)
        result = _filing_tool(session, company)

    assert result["today"] == TODAY.isoformat()
    assert expected_next and expected_overdue and expected_upcoming
    _assert_deadline_list(result["next_deadlines"], expected_next, include_overdue=False)
    _assert_deadline_list(result["overdue"], expected_overdue, include_overdue=False)
    _assert_deadline_list(
        result["upcoming_30_days"], expected_upcoming, include_overdue=True
    )

    serialized = json.dumps(result, ensure_ascii=False)
    assert "policy_id" not in serialized
    assert "kind" not in serialized
    assert '"key"' not in serialized


@pytest.mark.parametrize(
    "arguments",
    [
        {"days": 30},
        {"company_id": 1},
    ],
)
def test_filing_status_rejects_extra_arguments(arguments):
    with Session(engine) as session:
        company = _make_company(session, "user-filing-bad")
        with pytest.raises(DataToolError):
            _filing_tool(session, company, **arguments)


def test_filing_status_caps_each_list_at_ten(monkeypatch):
    item = {
        "key": "test:2026Q4",
        "tax_name": "测试税",
        "period_label": "2026Q4",
        "due_date": TODAY,
        "days_left": 0,
        "kind": "quarterly",
        "policy_id": "test-policy",
        "note": "",
        "overdue": False,
    }
    monkeypatch.setattr(
        filing, "next_deadlines", lambda company, today: [dict(item) for _ in range(12)]
    )
    monkeypatch.setattr(
        filing,
        "overdue_items",
        lambda company, today: [dict(item, overdue=True) for _ in range(12)],
    )
    monkeypatch.setattr(
        filing,
        "upcoming_items",
        lambda company, today, days=30: [dict(item) for _ in range(12)],
    )
    with Session(engine) as session:
        company = _make_company(session, "user-filing-limit")
        result = _filing_tool(session, company)

    assert len(result["next_deadlines"]) == 10
    assert len(result["overdue"]) == 10
    assert len(result["upcoming_30_days"]) == 10
