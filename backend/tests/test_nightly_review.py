"""D32-4 夜间复核测试。

全部使用虚构企业/账目数据；``llm.chat_json`` 一律 mock，不访问网络、不读真实发票。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import date as DateOnly
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlmodel import Session

from app.config import settings
from app.db import engine
from app.models import Company, LedgerEntry, User
from app.services import llm, nightly_review
from app.services.tax_id import tax_id_checksum_ok

#: 固定的「现在」，让 7 天窗口与复核时间可预期（库里存的是无时区 UTC）
NOW = datetime(2026, 3, 20, 3, 0, tzinfo=timezone.utc)
GOOD_TAX_ID = "91310000MA1FL0QH89"  # 校验位正确
BAD_TAX_ID = "91310000MA1FL0QH88"  # 校验位错误
INVOICE_NUMBER = "26000000000000000001"
REVIEW_MODEL = "deepseek-review-test"


def as_utc(value: datetime) -> datetime:
    """SQLite 读出的 datetime 可能无时区（旧行），统一按 UTC 比较。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@pytest.fixture()
def company_id() -> int:
    """建一家虚构企业（夜间复核按企业读取行业；模型只发送行业）。"""
    with Session(engine) as session:
        user = User(
            username=f"review_{uuid.uuid4().hex[:8]}",
            password_hash="pytest-only",
        )
        session.add(user)
        session.commit()
        record = Company(
            user_id=user.id,
            name="上海虚构贸易有限公司",
            short_name="虚构贸易",
            taxpayer_type="small",
            industry="批发零售",
            region="上海市",
        )
        session.add(record)
        session.commit()
        session.refresh(record)
        return int(record.id)


def make_entry(company_id: int, **overrides) -> int:
    """建一条账目；默认是「金额 + 税额 = 价税合计」且税率一致的合规发票账。"""
    values = {
        "company_id": company_id,
        "direction": "expense",
        "date": DateOnly(2026, 3, 18),
        "counterparty_name": "苏州虚构服务有限公司",
        "counterparty_tax_id": "",
        "item_summary": "咨询服务费",
        "amount": Decimal("100.00"),
        "tax_rate": Decimal("0.06"),
        "tax_amount": Decimal("6.00"),
        "total": Decimal("106.00"),
        "category": "咨询服务",
        "expense_detail": "",
        "invoice_number": None,
        "note": "",
        "source": "invoice",
        "needs_review": False,
        "review_notes": "",
        "ai_status": "done",
        "created_at": NOW - timedelta(hours=2),
        "updated_at": NOW - timedelta(hours=2),
    }
    values.update(overrides)
    with Session(engine) as session:
        entry = LedgerEntry(**values)
        session.add(entry)
        session.commit()
        session.refresh(entry)
        return int(entry.id)


def load_entry(entry_id: int) -> LedgerEntry | None:
    with Session(engine) as session:
        return session.get(LedgerEntry, entry_id)


def touch_updated_at(entry_id: int, moment: datetime) -> None:
    with Session(engine) as session:
        entry = session.get(LedgerEntry, entry_id)
        assert entry is not None
        entry.updated_at = moment
        session.add(entry)
        session.commit()


def run_review(*, now: datetime = NOW, limit: int = 200) -> nightly_review.ReviewSummary:
    with Session(engine) as session:
        return asyncio.run(nightly_review.review_entries(session, now=now, limit=limit))


class FakeModel:
    """llm.chat_json 替身：记录每次调用的参数，可返回 issues 或抛异常。"""

    def __init__(self, *, issues: list[dict] | None = None, error: Exception | None = None):
        self.issues = issues or []
        self.error = error
        self.calls: list[dict] = []

    async def __call__(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if self.error is not None:
            raise self.error
        return {"issues": self.issues}

    def sent_text(self) -> str:
        return json.dumps([call["messages"] for call in self.calls], ensure_ascii=False)


def use_model(monkeypatch, **kwargs) -> FakeModel:
    monkeypatch.setattr(settings, "review_model", REVIEW_MODEL)
    fake = FakeModel(**kwargs)
    monkeypatch.setattr(llm, "chat_json", fake)
    return fake


# ---------------------------------------------------------------------------
# 确定性检查
# ---------------------------------------------------------------------------


def test_arithmetic_mismatch_is_flagged_and_consistent_entry_is_reviewed(
    company_id, monkeypatch
):
    monkeypatch.setattr(settings, "review_model", "")
    bad_id = make_entry(company_id, total=Decimal("116.00"))
    good_id = make_entry(company_id)

    summary = run_review()

    assert (summary.checked, summary.flagged) == (2, 1)
    assert summary.model_calls == 0 and summary.model_errors == 0

    bad = load_entry(bad_id)
    assert bad is not None
    assert bad.needs_review is True
    assert bad.review_notes == "夜间复核：金额 + 税额 ≠ 价税合计"
    assert as_utc(bad.ai_reviewed_at) == NOW
    # 不 bump updated_at，否则下一轮会被反复选中
    assert as_utc(bad.updated_at) == NOW - timedelta(hours=2)

    good = load_entry(good_id)
    assert good is not None
    assert good.needs_review is False
    assert good.review_notes == ""
    assert as_utc(good.ai_reviewed_at) == NOW


def test_bad_counterparty_tax_id_checksum_is_flagged(company_id, monkeypatch):
    assert tax_id_checksum_ok(BAD_TAX_ID) is False
    monkeypatch.setattr(settings, "review_model", "")
    entry_id = make_entry(company_id, counterparty_tax_id=BAD_TAX_ID)

    summary = run_review()

    assert (summary.checked, summary.flagged) == (1, 1)
    saved = load_entry(entry_id)
    assert saved is not None
    assert saved.needs_review is True
    assert saved.review_notes == "夜间复核：对方税号校验不通过"


def test_rail_ticket_skips_tax_rate_check(company_id, monkeypatch):
    """铁路电子客票税额由规则计算，不参与「税额与税率不符」检查。"""
    monkeypatch.setattr(settings, "review_model", "")
    rail_id = make_entry(
        company_id,
        category="差旅费",
        item_summary="铁路旅客运输服务（上海—苏州）",
        amount=Decimal("100.00"),
        tax_rate=Decimal("0.09"),
        tax_amount=Decimal("30.00"),
        total=Decimal("130.00"),
    )
    other_id = make_entry(
        company_id,
        item_summary="办公用品",
        amount=Decimal("100.00"),
        tax_rate=Decimal("0.09"),
        tax_amount=Decimal("30.00"),
        total=Decimal("130.00"),
    )

    summary = run_review()

    assert (summary.checked, summary.flagged) == (2, 1)
    rail = load_entry(rail_id)
    assert rail is not None and rail.needs_review is False
    other = load_entry(other_id)
    assert other is not None
    assert other.needs_review is True
    assert other.review_notes == "夜间复核：税额与税率不符"


# ---------------------------------------------------------------------------
# 模型检查
# ---------------------------------------------------------------------------


def test_model_issue_flags_only_that_entry_and_unknown_ids_are_ignored(
    company_id, monkeypatch
):
    flagged_id = make_entry(
        company_id,
        counterparty_tax_id=GOOD_TAX_ID,
        invoice_number=INVOICE_NUMBER,
        review_notes="二维码已读取：发票号码",
    )
    other_id = make_entry(company_id)
    fake = use_model(
        monkeypatch,
        issues=[
            {"id": flagged_id, "problem": "分类与商品明细不符"},
            {"id": 999999, "problem": "不存在的账目"},
            {"id": "abc", "problem": "非法 id"},
        ],
    )

    summary = run_review()

    assert (summary.checked, summary.flagged) == (2, 1)
    assert summary.model_calls == 1 and summary.model_errors == 0

    flagged = load_entry(flagged_id)
    assert flagged is not None
    assert flagged.needs_review is True
    assert "夜间复核：分类与商品明细不符" in flagged.review_notes
    assert as_utc(flagged.ai_reviewed_at) == NOW

    other = load_entry(other_id)
    assert other is not None
    assert other.needs_review is False
    assert other.review_notes == ""
    assert as_utc(other.ai_reviewed_at) == NOW

    # 模型参数：模型名 / 超时，且提示词里绝不出现税号与发票号码
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["model"] == settings.review_model == REVIEW_MODEL
    assert call["timeout"] == 60
    sent = fake.sent_text()
    assert GOOD_TAX_ID not in sent
    assert INVOICE_NUMBER not in sent
    assert "上海虚构贸易有限公司" not in sent
    # 允许发送的字段确实在提示词里（行业、金额、分类、明细）
    assert "批发零售" in sent and "咨询服务费" in sent and "106.00" in sent


def test_empty_review_model_skips_model_but_keeps_deterministic_checks(
    company_id, monkeypatch
):
    monkeypatch.setattr(settings, "review_model", "")

    async def fail_if_called(messages, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("REVIEW_MODEL 为空时不允许调用模型")

    monkeypatch.setattr(llm, "chat_json", fail_if_called)
    bad_id = make_entry(company_id, total=Decimal("116.00"))

    summary = run_review()

    assert summary.model_calls == 0 and summary.model_errors == 0
    assert (summary.checked, summary.flagged) == (1, 1)
    saved = load_entry(bad_id)
    assert saved is not None and saved.review_notes == "夜间复核：金额 + 税额 ≠ 价税合计"


def test_model_error_keeps_deterministic_results_and_continues(
    company_id, monkeypatch, caplog
):
    bad_id = make_entry(company_id, total=Decimal("116.00"))
    good_id = make_entry(company_id)
    use_model(monkeypatch, error=llm.LLMError("虚构的模型故障"))

    caplog.set_level(logging.INFO)
    summary = run_review()

    assert summary.checked == 2
    assert summary.model_calls == 1 and summary.model_errors == 1
    assert summary.flagged == 1

    bad = load_entry(bad_id)
    assert bad is not None
    assert bad.needs_review is True
    assert "夜间复核：金额 + 税额 ≠ 价税合计" in bad.review_notes
    # 模型失败也必须写 ai_reviewed_at，避免每晚重复打爆失败批次
    assert as_utc(bad.ai_reviewed_at) == NOW

    good = load_entry(good_id)
    assert good is not None
    assert good.needs_review is False
    assert as_utc(good.ai_reviewed_at) == NOW

    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "夜间复核模型调用失败" in logged
    assert "LLMError" in logged
    assert "苏州虚构服务有限公司" not in logged
    assert "116.00" not in logged


def test_model_entries_are_sent_in_batches_of_at_most_20(company_id, monkeypatch):
    entry_ids = [make_entry(company_id) for _ in range(25)]
    fake = use_model(monkeypatch, issues=[{"id": entry_ids[-1], "problem": "金额偏高"}])

    summary = run_review()

    assert summary.model_calls == 2
    assert summary.model_errors == 0
    batch_sizes = []
    for call in fake.calls:
        payload = json.loads(call["messages"][-1]["content"])
        batch_sizes.append(len(payload["entries"]))
        assert len(payload["entries"]) <= 20
    assert batch_sizes == [20, 5]
    flagged = load_entry(entry_ids[-1])
    assert flagged is not None and flagged.needs_review is True


# ---------------------------------------------------------------------------
# 选取范围
# ---------------------------------------------------------------------------


def test_skips_manual_pending_failed_and_old_entries(company_id, monkeypatch):
    monkeypatch.setattr(settings, "review_model", "")
    fresh_id = make_entry(company_id)
    skipped_ids = {
        make_entry(company_id, ai_status="pending"),
        make_entry(company_id, ai_status="failed"),
        make_entry(company_id, source="manual"),
        make_entry(company_id, created_at=NOW - timedelta(days=8)),
    }

    summary = run_review()

    assert (summary.checked, summary.flagged) == (1, 0)
    fresh = load_entry(fresh_id)
    assert fresh is not None and fresh.ai_reviewed_at == as_utc(NOW)
    for entry_id in skipped_ids:
        entry = load_entry(entry_id)
        assert entry is not None
        assert entry.ai_reviewed_at is None, "不该复核的账目被处理了"


def test_already_reviewed_entries_are_not_picked_again_unless_updated(
    company_id, monkeypatch
):
    monkeypatch.setattr(settings, "review_model", "")
    untouched_id = make_entry(
        company_id,
        ai_reviewed_at=NOW - timedelta(hours=1),
        updated_at=NOW - timedelta(hours=2),
    )
    edited_id = make_entry(
        company_id,
        ai_reviewed_at=NOW - timedelta(hours=2),
        updated_at=NOW - timedelta(hours=1),
    )

    summary = run_review()

    assert (summary.checked, summary.flagged) == (1, 0)
    untouched = load_entry(untouched_id)
    assert untouched is not None
    assert as_utc(untouched.ai_reviewed_at) == NOW - timedelta(hours=1)
    edited = load_entry(edited_id)
    assert edited is not None
    assert as_utc(edited.ai_reviewed_at) == NOW


# ---------------------------------------------------------------------------
# 幂等 / 不重复
# ---------------------------------------------------------------------------


def test_running_twice_does_not_duplicate_notes(company_id, monkeypatch):
    monkeypatch.setattr(settings, "review_model", "")
    entry_id = make_entry(company_id, total=Decimal("116.00"))

    first = run_review()
    assert (first.checked, first.flagged) == (1, 1)
    notes_after_first = load_entry(entry_id).review_notes

    # 没有被修改：第二轮直接不选中
    second = run_review()
    assert (second.checked, second.flagged) == (0, 0)
    assert load_entry(entry_id).review_notes == notes_after_first

    # 用户改过（updated_at 更新）：重新复核，但同一问题不重复追加
    touch_updated_at(entry_id, NOW + timedelta(seconds=1))
    third = run_review()
    assert (third.checked, third.flagged) == (1, 1)
    final_notes = load_entry(entry_id).review_notes
    assert final_notes == notes_after_first
    assert final_notes.count("夜间复核：") == 1
    assert final_notes.count("金额 + 税额 ≠ 价税合计") == 1


def test_review_notes_are_capped_at_2000_chars(company_id, monkeypatch):
    monkeypatch.setattr(settings, "review_model", "")
    existing = "已有说明" * 500  # 正好 2000 字，追加内容必须被截断
    entry_id = make_entry(
        company_id,
        total=Decimal("116.00"),
        review_notes=existing,
    )
    use_model(monkeypatch, issues=[{"id": entry_id, "problem": "分类与商品明细不符"}])

    run_review()

    saved = load_entry(entry_id)
    assert saved is not None
    assert len(saved.review_notes) == 2000
    assert saved.review_notes.startswith("已有说明已有说明")