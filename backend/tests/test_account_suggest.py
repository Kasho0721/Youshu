"""ALGO-4：Qwen 实时科目建议接口与输出校验测试（全部 mock，不访问真实模型）。"""

from __future__ import annotations

import logging

import pytest
from fastapi import HTTPException, status

from app.services import account_suggest, llm, rate_limit
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"


def register(
    client, username: str = "suggest_user", *, industry: str | None = None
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
    if industry is not None:
        saved = client.put(
            "/api/company",
            json={
                "name": "杭州示例贸易有限公司",
                "short_name": "示例贸易",
                "taxpayer_type": "small",
                "industry": industry,
                "region": "浙江省杭州市",
                "tax_id": "91330100MA2SUGGEST",
            },
            headers=headers,
        )
        assert saved.status_code == 200, saved.text
    return headers


def mock_chat(monkeypatch, *, content: str = "", error: Exception | None = None):
    calls: list[list[dict]] = []

    async def fake_chat(messages, **kwargs):
        calls.append(messages)
        if error is not None:
            raise error
        return content

    monkeypatch.setattr(account_suggest.llm, "chat", fake_chat)
    return calls


def suggest(client, headers, **overrides):
    payload = {
        "direction": "expense",
        "item_summary": "宴请客户餐费",
        "counterparty_name": "杭州示例餐饮有限公司",
        "amount": 800.0,
        "tax_rate": 0.06,
        "items": ["餐费"],
    }
    payload.update(overrides)
    return client.post("/api/ledger/suggest-account", json=payload, headers=headers)


def test_parse_model_output_accepts_known_category_and_fenced_json():
    suggestion = account_suggest.parse_model_output(
        '```json\n{"category": "业务招待", "reason": "客户餐叙，计入销售费用"}\n```',
        "expense",
    )
    assert suggestion == {
        "category": "业务招待",
        "subject": "销售费用",
        "business_tag": "主营",
        "reason": "客户餐叙，计入销售费用",
    }


def test_parse_model_output_rejects_unknown_or_wrong_direction():
    assert account_suggest.parse_model_output(
        '{"category": "自造分类", "reason": "随便"}', "expense"
    ) is None
    assert account_suggest.parse_model_output(
        '{"category": "业务招待", "reason": "方向不对"}', "income"
    ) is None
    assert account_suggest.parse_model_output("不是 JSON", "expense") is None
    assert account_suggest.parse_model_output(
        '{"category": null, "reason": "信息不足"}', "expense"
    ) is None


def test_parse_model_output_sanitizes_reason():
    suggestion = account_suggest.parse_model_output(
        '{"category": "广告宣传", "reason": "<b>投放广告</b> https://example.com 计入销售费用"}',
        "expense",
    )
    assert suggestion is not None
    assert "<b>" not in suggestion["reason"]
    assert "https://" not in suggestion["reason"]
    assert len(suggestion["reason"]) <= account_suggest.MAX_REASON_CHARS


def test_suggest_account_requires_auth(client):
    response = client.post(
        "/api/ledger/suggest-account",
        json={"direction": "expense", "item_summary": "客户餐费"},
    )
    assert response.status_code == 401


def test_suggest_account_returns_pinned_suggestion_fields(client, monkeypatch):
    headers = register(client)
    mock_chat(
        monkeypatch,
        content='{"category": "业务招待", "reason": "摘要为客户餐叙"}',
    )

    response = suggest(client, headers)

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "qwen"
    assert body["suggestion"] == {
        "category": "业务招待",
        "subject": "销售费用",
        "business_tag": "主营",
        "reason": "摘要为客户餐叙",
    }
    assert body["latency_ms"] >= 0


def test_suggest_account_discards_invalid_or_wrong_direction_output(client, monkeypatch):
    headers = register(client, "suggest_invalid")
    mock_chat(
        monkeypatch,
        content='{"category": "产品收入", "reason": "收入分类不能给支出"}',
    )

    response = suggest(client, headers, direction="expense")

    assert response.status_code == 200
    assert response.json()["suggestion"] is None


def test_suggest_account_degrades_on_timeout_without_blocking(client, monkeypatch):
    headers = register(client, "suggest_timeout")
    mock_chat(monkeypatch, error=llm.LLMTimeoutError("超时"))

    response = suggest(client, headers)

    assert response.status_code == 200
    assert response.json()["suggestion"] is None


def test_suggest_account_skips_llm_when_no_meaningful_input(client, monkeypatch):
    headers = register(client, "suggest_empty")
    calls = mock_chat(monkeypatch, content='{"category": "业务招待", "reason": "x"}')

    response = suggest(
        client, headers, item_summary="", counterparty_name="", items=[]
    )

    assert response.status_code == 200
    assert response.json()["suggestion"] is None
    assert calls == []


def test_suggest_account_sends_only_minimal_fields(client, monkeypatch):
    headers = register(client, "suggest_privacy")
    calls = mock_chat(
        monkeypatch,
        content='{"category": "业务招待", "reason": "客户餐叙"}',
    )

    suggest(client, headers)

    messages = calls[0]
    sent = " ".join(message["content"] for message in messages)
    assert "宴请客户餐费" in sent
    assert "杭州示例餐饮有限公司" in sent
    assert "91330100MA2CUST001" not in sent
    assert "invoice_number" not in sent
    assert "user" not in sent.lower()


def test_suggest_account_does_not_log_raw_input(client, monkeypatch, caplog):
    headers = register(client, "suggest_log")
    mock_chat(
        monkeypatch,
        content='{"category": "业务招待", "reason": "客户餐叙"}',
    )

    with caplog.at_level(logging.INFO, logger="app.services.account_suggest"):
        suggest(client, headers)

    assert "宴请客户餐费" not in caplog.text
    assert "杭州示例餐饮有限公司" not in caplog.text
    assert "status=ok" in caplog.text


def test_suggest_account_rate_limited(client, monkeypatch):
    headers = register(client, "suggest_rate")
    mock_chat(
        monkeypatch,
        content='{"category": "业务招待", "reason": "客户餐叙"}',
    )

    def always_limited(*args, **kwargs):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=rate_limit.AI_RATE_LIMIT_MESSAGE,
            headers={"Retry-After": "60"},
        )

    monkeypatch.setattr(rate_limit, "enforce", always_limited)
    response = suggest(client, headers)
    assert response.status_code == 429


def test_llm_chat_can_disable_prompt_log(monkeypatch, caplog):
    import asyncio
    from types import SimpleNamespace

    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )

    class FakeCompletions:
        async def create(self, **kwargs):
            assert "response_format" not in kwargs
            return completion

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    monkeypatch.setattr(llm, "_client", fake_client)
    with caplog.at_level(logging.INFO, logger="app.services.llm"):
        result = asyncio.run(
            llm.chat(
                [{"role": "user", "content": "敏感摘要：客户餐叙"}],
                log_prompt=False,
                retry=False,
            )
        )
    assert result == '{"ok": true}'
    assert "敏感摘要" not in caplog.text
    assert "<hidden>" in caplog.text



def test_parse_model_output_validates_against_company_income_list():
    """D27：收入建议必须命中本公司行业列表；不传 company 时回退兜底三类。"""
    from types import SimpleNamespace

    retail = SimpleNamespace(industry="批发零售")
    assert (
        account_suggest.parse_model_output(
            '{"category": "产品收入", "reason": "并集内但不在批发零售列表"}',
            "income",
            retail,
        )
        is None
    )
    suggestion = account_suggest.parse_model_output(
        '{"category": "商品销售收入", "reason": "销售商品"}', "income", retail
    )
    assert suggestion is not None
    assert suggestion["category"] == "商品销售收入"
    assert suggestion["subject"] == "主营业务收入"
    # 未建企业/未知行业 → 兜底三类
    fallback = account_suggest.parse_model_output(
        '{"category": "主营业务收入", "reason": "通用分类"}', "income"
    )
    assert fallback is not None
    assert fallback["subject"] == "主营业务收入"
    assert (
        account_suggest.parse_model_output(
            '{"category": "商品销售收入", "reason": "不在兜底列表"}', "income"
        )
        is None
    )


def test_suggest_account_income_candidates_come_from_company_list(client, monkeypatch):
    """D27：收入候选分类与输出校验都只按本公司行业列表，不泄露其他行业分类。"""
    headers = register(client, "suggest_income_retail", industry="批发零售")
    calls = mock_chat(
        monkeypatch,
        content='{"category": "产品收入", "reason": "并集内但不在批发零售列表"}',
    )
    response = suggest(
        client, headers, direction="income", item_summary="销售商品批次 A"
    )
    assert response.status_code == 200
    assert response.json()["suggestion"] is None
    sent = " ".join(message["content"] for message in calls[0])
    assert "商品销售收入" in sent
    assert "产品收入" not in sent

    mock_chat(
        monkeypatch,
        content='{"category": "商品销售收入", "reason": "摘要为销售商品"}',
    )
    response = suggest(
        client, headers, direction="income", item_summary="销售商品批次 A"
    )
    assert response.json()["suggestion"] == {
        "category": "商品销售收入",
        "subject": "主营业务收入",
        "business_tag": "主营",
        "reason": "摘要为销售商品",
    }

    # 信息技术企业的列表：软件服务 / 产品收入 / 维护收入 / 租赁收入 / 其他收入
    it_headers = register(client, "suggest_income_it", industry="信息技术")
    calls = mock_chat(
        monkeypatch,
        content='{"category": "产品收入", "reason": "销售软件产品授权"}',
    )
    response = suggest(
        client, it_headers, direction="income", item_summary="销售 10 套软件产品授权"
    )
    assert response.json()["suggestion"]["category"] == "产品收入"
    sent = " ".join(message["content"] for message in calls[0])
    for category in ("软件服务", "产品收入", "维护收入", "租赁收入", "其他收入"):
        assert category in sent
    assert "商品销售收入" not in sent

