"""D40-1 经营数据摘要测试：口径复用 health_check、聚合笔数、隐私与长度。

全部使用虚构台账/本地计算，不访问网络；helpers 从 test_health_check.py 复制，
不跨测试模块 import。
"""

from __future__ import annotations

from datetime import date as DateOnly
from decimal import Decimal
from types import SimpleNamespace

from app.services import chat_context, health_check

TODAY = DateOnly(2026, 10, 18)


# ---------------------------------------------------------------------------
# 测试替身（与 tests/test_health_check.py 的 helpers 保持一致的最小副本）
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
    ai_status: str = "done",
    counterparty_name: str = "",
    counterparty_tax_id: str = "",
    item_summary: str = "",
    note: str = "",
    entry_date: DateOnly | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        direction=direction,
        date=entry_date or DateOnly(2026, month, day),
        amount=Decimal(str(amount)),
        tax_amount=Decimal(str(tax_amount)),
        total=Decimal(str(amount)) if total is None else Decimal(str(total)),
        category=category,
        source=source,
        invoice_number=invoice_number,
        needs_review=needs_review,
        ai_status=ai_status,
        counterparty_name=counterparty_name,
        counterparty_tax_id=counterparty_tax_id,
        item_summary=item_summary,
        note=note,
    )


def income(amount, month=10, day=15, **kwargs) -> SimpleNamespace:
    kwargs.setdefault("category", "产品收入")
    return make_entry(direction="income", amount=amount, month=month, day=day, **kwargs)


def expense(amount, month=10, day=15, category="办公费", **kwargs) -> SimpleNamespace:
    return make_entry(
        direction="expense", amount=amount, month=month, day=day, category=category, **kwargs
    )


def _fmt(value: object) -> str:
    return f"{Decimal(str(value)):,.2f}"


# ---------------------------------------------------------------------------
# 口径与输出
# ---------------------------------------------------------------------------


def test_build_data_summary_period_totals_counts_and_tax_numbers():
    """本期收入/支出金额与笔数正确；税额数字与 estimate_current_taxes 完全一致。"""
    company = make_company()
    entries = [
        income(100000, month=10, day=3),
        income(28000, month=11, day=5),
        expense(30000, month=10, day=8),
        expense(26300, month=12, day=1, category="差旅费"),
        # 上一季度：不计入本期，但计入「今年以来」
        income(10000, month=9, day=1),
    ]

    summary = chat_context.build_data_summary(company, entries, TODAY)
    taxes = health_check.estimate_current_taxes(company, entries, TODAY)
    ytd = taxes["income_tax"]

    assert "本期（2026年第4季度）：收入 128,000.00 元（2 笔）；支出 56,300.00 元（2 笔）" in summary
    # 摘要的本期收入与首页 estimate_current_taxes 的 details.period_income_amount 一致
    assert f"收入 {_fmt(taxes['details']['period_income_amount'])} 元（2 笔）" in summary
    assert f"本期增值税及附加估算：{_fmt(taxes['vat_total']['amount'])} 元" in summary
    assert (
        f"今年以来：收入 {_fmt(ytd['ytd_income_amount'])} 元；"
        f"支出 {_fmt(ytd['ytd_expense_amount'])} 元；"
        f"利润 {_fmt(ytd['ytd_profit'])} 元；"
        f"{ytd['name']}估算 {_fmt(ytd['amount'])} 元"
    ) in summary
    # 9 月那笔不计入本期；YTD 只到 today（10-18），11/12 月的账目也不计入 YTD
    assert _fmt(ytd["ytd_income_amount"]) == "110,000.00"  # 100,000 + 10,000
    assert _fmt(ytd["ytd_expense_amount"]) == "30,000.00"  # 10-08 那笔
    assert "支出 56,300.00 元（2 笔）" in summary


def test_build_data_summary_uses_month_period_for_monthly_filer():
    """按月申报的企业：本期按自然月统计（与 estimate_current_taxes 同一判定周期）。"""
    company = make_company(vat_filing_period="month")
    entries = [
        income(10000, month=10, day=2),
        expense(2000, month=10, day=9),
        income(88888, month=9, day=9),  # 上月，不计入本期
    ]

    summary = chat_context.build_data_summary(company, entries, TODAY)

    assert "本期（2026年10月）：收入 10,000.00 元（1 笔）；支出 2,000.00 元（1 笔）" in summary
    # 上月那笔进入 YTD，但不计入本期
    assert "今年以来：收入 98,888.00 元" in summary
    assert "收入 98,888.00 元（1 笔）" not in summary


def test_build_data_summary_empty_ledger():
    company = make_company()

    assert chat_context.build_data_summary(company, [], TODAY) == (
        "【经营数据摘要】\n本企业尚未录入任何账目。"
    )


def test_build_data_summary_review_and_ai_pending_lines_toggle():
    company = make_company()
    review_entry = income(1000, needs_review=True)
    ai_entry = income(2000, ai_status="pending")
    running_entry = income(3000, ai_status="running")

    both = chat_context.build_data_summary(
        company, [review_entry, ai_entry, running_entry], TODAY
    )
    assert "待核对账目 1 笔" in both
    assert "AI 识别中 2 笔" in both

    only_review = chat_context.build_data_summary(
        company, [review_entry, income(4000)], TODAY
    )
    assert "待核对账目 1 笔" in only_review
    assert "AI 识别中" not in only_review

    only_ai = chat_context.build_data_summary(
        company, [ai_entry, income(4000)], TODAY
    )
    assert "AI 识别中 1 笔" in only_ai
    assert "待核对账目" not in only_ai

    clean = chat_context.build_data_summary(company, [income(4000)], TODAY)
    assert "待核对账目" not in clean
    assert "AI 识别中" not in clean


def test_build_data_summary_never_leaks_details_or_company_identity():
    """摘要只含聚合数字：对方名称/税号/发票号/备注/摘要/企业名都不能出现。"""
    company = make_company()
    secrets = {
        "counterparty_name": "深圳神秘对手有限公司",
        "counterparty_tax_id": "91440300MA5SECRET1",
        "invoice_number": "INV-SECRET-999",
        "item_summary": "内部商品摘要不可泄露",
        "note": "内部备注不可泄露",
    }

    summary = chat_context.build_data_summary(
        company, [income(50000, **secrets)], TODAY
    )

    for value in secrets.values():
        assert value not in summary
    assert company.name not in summary
    assert company.tax_id not in summary
    assert "【经营数据摘要】" in summary


def test_build_data_summary_length_under_limit_with_many_entries():
    company = make_company()
    entries = [
        income(1000 + index, month=(index % 12) + 1, day=(index % 27) + 1)
        for index in range(200)
    ]

    summary = chat_context.build_data_summary(company, entries, TODAY)

    assert len(summary) <= chat_context.MAX_SUMMARY_LENGTH
    assert chat_context.MAX_SUMMARY_LENGTH == 450


# ---------------------------------------------------------------------------
# load_data_summary：读库失败降级为 None
# ---------------------------------------------------------------------------


def test_load_data_summary_reads_entries_and_builds(monkeypatch):
    company = make_company()
    entries = [income(12345)]

    monkeypatch.setattr(
        health_check, "list_company_entries", lambda session, company_id: entries
    )

    expected = chat_context.build_data_summary(company, entries, TODAY)
    assert chat_context.load_data_summary(object(), company, TODAY) == expected


def test_load_data_summary_returns_none_on_error(monkeypatch):
    company = make_company()

    def broken_list(session, company_id):
        raise RuntimeError("db is down")

    monkeypatch.setattr(health_check, "list_company_entries", broken_list)

    assert chat_context.load_data_summary(object(), company, TODAY) is None
