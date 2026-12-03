"""D16-B FIX-4：AI/OCR 接口按登录用户限流（不访问真实模型/OCR）。

限速契约来自 app/services/rate_limit.enforce：
- 每个 bucket+key 在 window_seconds 内允许 limit 次，第 limit+1 次抛 429；
- 429 detail 固定「请求过于频繁，请稍后再试」，带 Retry-After 头；
- conftest 已有 autouse fixture 在每个用例前后 reset_state，本文件不重复实现。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.legal import LEGAL_VERSION
from app.routers import chat as chat_router
from app.routers import health_check as health_router
from app.services import invoice_parse, invoice_recognize, rate_limit

# 满足 D16 FIX-3 口令策略（≥10 位、非纯数字/重复、不在常见弱口令名单）
PASSWORD = "AiLimit-D16B-2026"


def _register(client, username: str) -> dict[str, str]:
    """注册并创建企业资料，返回带 Bearer 的请求头（每个用例用不同用户名）。"""
    response = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION}
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": "Bearer " + response.json()["access_token"]}
    saved = client.put(
        "/api/company",
        json={
            "name": "限流测试有限公司",
            "short_name": "限流测试",
            "taxpayer_type": "small",
            "industry": "批发零售",
            "region": "浙江省杭州市",
            "tax_id": "91330100MA2D16B001",
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def _assert_429(response) -> None:
    assert response.status_code == 429, response.text
    assert response.json()["detail"] == rate_limit.AI_RATE_LIMIT_MESSAGE
    retry_after = response.headers.get("Retry-After")
    assert retry_after is not None, "429 必须带 Retry-After 头"
    assert int(retry_after) >= 1


# ---------------------------------------------------------------------------
# /api/invoices/recognize：RECOGNIZE_LIMIT（100）次 / 10 分钟 / 用户
# ---------------------------------------------------------------------------


def _patch_recognize(monkeypatch) -> None:
    async def fake_recognize(*args, **kwargs):
        raise invoice_parse.InvoiceParseError("不支持的文件类型")

    monkeypatch.setattr(invoice_recognize, "recognize_invoice", fake_recognize)


def _post_recognize(client, headers):
    return client.post(
        "/api/invoices/recognize",
        files={"file": ("fake.txt", b"not-an-invoice", "text/plain")},
        headers=headers,
    )


def test_recognize_rate_limit_per_user(client, monkeypatch):
    _patch_recognize(monkeypatch)
    headers = _register(client, "d16_limit_recognize")

    # 前 RECOGNIZE_LIMIT 次进入业务逻辑（stub 解析失败 -> 400），再下一次在模型调用前被 429
    assert rate_limit.RECOGNIZE_LIMIT == 100
    for _ in range(rate_limit.RECOGNIZE_LIMIT):
        response = _post_recognize(client, headers)
        assert response.status_code == 400, response.text
    _assert_429(_post_recognize(client, headers))

    # 另一个登录用户不受影响
    other = _register(client, "d16_limit_recognize_other")
    assert _post_recognize(client, other).status_code == 400


def test_recognize_rate_limit_window_resets(client, monkeypatch):
    _patch_recognize(monkeypatch)
    headers = _register(client, "d16_limit_window")
    clock = {"now": 1000.0}

    def fake_now(now=None):
        return clock["now"] if now is None else float(now)

    monkeypatch.setattr(rate_limit, "_now", fake_now)

    for _ in range(rate_limit.RECOGNIZE_LIMIT):
        assert _post_recognize(client, headers).status_code == 400
    _assert_429(_post_recognize(client, headers))

    # 窗口（600 秒）过去后重新可用
    clock["now"] += 601.0
    assert _post_recognize(client, headers).status_code == 400


# ---------------------------------------------------------------------------
# /api/chat/stream：30 次 / 10 分钟 / 用户
# ---------------------------------------------------------------------------


def test_chat_stream_rate_limit_per_user(client, monkeypatch):
    async def fake_route(question, previous_question=None):
        return SimpleNamespace(doc_ids=[], method="none")

    async def fake_stream(messages, **kwargs):
        yield "这是测试回答。"

    fake_suggestions_calls = {"count": 0}

    async def fast_suggestions(question, answer):
        fake_suggestions_calls["count"] += 1
        return []

    monkeypatch.setattr(chat_router.router_service, "route", fake_route)
    monkeypatch.setattr(chat_router.llm, "stream_chat", fake_stream)
    monkeypatch.setattr(chat_router, "_generate_suggestions", fast_suggestions)

    headers = _register(client, "d16_limit_chat")
    payload = {"message": "一季度增值税怎么算？"}

    for _ in range(30):
        response = client.post("/api/chat/stream", json=payload, headers=headers)
        assert response.status_code == 200, response.text
    _assert_429(
        client.post("/api/chat/stream", json={"message": "第 31 次"}, headers=headers)
    )

    other = _register(client, "d16_limit_chat_other")
    assert (
        client.post("/api/chat/stream", json=payload, headers=other).status_code == 200
    )
    assert fake_suggestions_calls["count"] >= 30


# ---------------------------------------------------------------------------
# /api/health-check/run：10 次 / 10 分钟 / 用户
# ---------------------------------------------------------------------------


def _patch_health_run(monkeypatch) -> None:
    async def fake_run(company, session):
        return {
            "status": "ok",
            "score": 100,
            "grade": "A",
            "findings": [],
            "created_at": "2026-01-01T00:00:00Z",
        }

    monkeypatch.setattr(health_router.health_check, "run_health_check", fake_run)


def test_health_check_run_rate_limit_per_user(client, monkeypatch):
    _patch_health_run(monkeypatch)
    headers = _register(client, "d16_limit_health")

    for _ in range(10):
        assert client.post("/api/health-check/run", headers=headers).status_code == 200
    _assert_429(client.post("/api/health-check/run", headers=headers))

    other = _register(client, "d16_limit_health_other")
    assert client.post("/api/health-check/run", headers=other).status_code == 200


def test_health_check_run_rate_limit_window_resets(client, monkeypatch):
    _patch_health_run(monkeypatch)
    headers = _register(client, "d16_limit_health_window")
    clock = {"now": 5000.0}

    def fake_now(now=None):
        return clock["now"] if now is None else float(now)

    monkeypatch.setattr(rate_limit, "_now", fake_now)

    for _ in range(10):
        assert client.post("/api/health-check/run", headers=headers).status_code == 200
    _assert_429(client.post("/api/health-check/run", headers=headers))

    clock["now"] += 601.0
    assert client.post("/api/health-check/run", headers=headers).status_code == 200
