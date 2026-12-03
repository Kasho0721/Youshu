"""LLM 检索路由测试：全部 mock chat_json，不访问真实网络 / 真实 LLM。"""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from app.services import llm, prompts, retrieval, router
from app.services.retrieval import Doc, KnowledgeIndex, Section

VAT_QUESTION = "小规模纳税人季度销售额多少以内免增值税？"


@pytest.mark.parametrize(
    ("has_policy", "has_data_tools", "data_question", "numbers"),
    [
        (False, False, False, "①②③④⑤⑥⑦"),
        (False, True, True, "①②③④⑤⑥⑦⑧"),
        (True, False, False, "①②③④⑤⑥⑦⑧"),
        (True, True, False, "①②③④⑤⑥⑦⑧⑨"),
    ],
)
def test_answer_rules_keep_consecutive_numbers(has_policy, has_data_tools, data_question, numbers):
    rules = prompts.build_rules(
        has_policy, has_data_tools=has_data_tools, data_question=data_question
    )
    assert "".join(line[0] for line in rules.splitlines()) == numbers
    assert "③ 能一两句说清就一两句；最多200字，用户要求详细解释时除外。" in rules
    assert "回答尽量控制在300字以内" not in rules


def run(coro):
    return asyncio.run(coro)


def mock_chat_json(monkeypatch, *, result=None, error: Exception | None = None, sleep: float = 0.0):
    """替换 llm.chat_json，返回记录所有调用的列表。"""
    calls: list[dict] = []

    async def fake_chat_json(messages, **kwargs):
        calls.append({"messages": list(messages), "kwargs": kwargs})
        if sleep:
            await asyncio.sleep(sleep)
        if error is not None:
            raise error
        return result(messages) if callable(result) else result

    monkeypatch.setattr(llm, "chat_json", fake_chat_json)
    return calls


# ---------------------------------------------------------------------------
# LLM 路由结果校验
# ---------------------------------------------------------------------------


def test_route_returns_valid_llm_ids(monkeypatch):
    calls = mock_chat_json(
        monkeypatch, result={"ids": ["vat-small-threshold", "vat-small-rate"]}
    )

    result = run(router.route(VAT_QUESTION))

    assert result.doc_ids == ["vat-small-threshold", "vat-small-rate"]
    assert result.method == "llm"
    assert result.needs_data is False
    # 3 秒超时 + 关闭 thinking + 限制路由输出 tokens 透传给 chat_json
    assert calls[0]["kwargs"]["timeout"] == router.ROUTER_TIMEOUT_SECONDS
    assert calls[0]["kwargs"]["thinking"] is False
    assert router.ROUTER_MAX_TOKENS == 80
    assert calls[0]["kwargs"]["max_tokens"] == 80
    # system prompt = 路由指令 + 目录；D40-4 同时要求返回 data 字段
    system = calls[0]["messages"][0]["content"]
    assert system.startswith("你是检索路由器")
    assert '只输出 JSON：{"ids": [...], "data": true|false}' in system
    assert "\n\n目录：\n" in system
    assert "- vat-small-threshold：" in system


def test_route_filters_unknown_duplicate_and_extra_ids(monkeypatch):
    mock_chat_json(
        monkeypatch,
        result={
            "ids": [
                "no-such-policy",
                "vat-small-threshold",
                "vat-small-threshold",
                "vat-small-rate",
                "digital-invoice",
            ]
        },
    )

    result = run(router.route("小规模纳税人怎么免增值税"))

    # 不存在的丢弃、重复去重、最多 2 个（顺序保留）
    assert result.doc_ids == ["vat-small-threshold", "vat-small-rate"]
    assert result.method == "llm"


def test_route_keeps_empty_llm_result_without_bm25_fallback(monkeypatch):
    mock_chat_json(monkeypatch, result={"ids": []})

    result = run(router.route("怎么申请美国绿卡"))

    # 模型正常返回空数组 = 正确判断为超范围，不应再触发 BM25 回退
    assert result.doc_ids == []
    assert result.method == "llm"


def test_route_filters_expired_documents(monkeypatch):
    expired_doc = Doc(
        id="expired-doc",
        title="已过期政策",
        source="测试来源",
        effective=date(2020, 1, 1),
        expires=date(2020, 12, 31),
        tags=(),
        sections=(Section("过期小节", "过期正文"),),
    )
    fake_index = KnowledgeIndex(
        docs=(expired_doc,),
        chunks=(),
        bm25=None,
        docs_by_id={"expired-doc": expired_doc},
    )
    router.reset_catalog()
    monkeypatch.setattr(retrieval, "get_index", lambda: fake_index)
    try:
        mock_chat_json(monkeypatch, result={"ids": ["expired-doc"]})
        result = run(router.route("过期政策怎么算"))
        assert result.doc_ids == []
        assert result.method == "llm"
        # 目录也只包含测试索引里的文档
        assert "expired-doc" in router.get_catalog()
    finally:
        router.reset_catalog()


def test_route_empty_question_returns_none_without_llm_call(monkeypatch):
    calls = mock_chat_json(monkeypatch, result={"ids": ["vat-small-threshold"]})

    result = run(router.route("   "))

    assert result.doc_ids == []
    assert result.method == "none"
    assert calls == []


# ---------------------------------------------------------------------------
# D40-4：needs_data（模型 data 字段 + 关键词兜底）
# ---------------------------------------------------------------------------


def test_route_model_data_true_sets_needs_data(monkeypatch):
    mock_chat_json(monkeypatch, result={"ids": [], "data": True})

    result = run(router.route("房租多少钱"))

    assert result.doc_ids == []
    assert result.method == "llm"
    assert result.needs_data is True


def test_route_missing_data_key_is_false_without_heuristic(monkeypatch):
    mock_chat_json(monkeypatch, result={"ids": []})

    result = run(router.route("怎么申请美国绿卡"))

    # 缺 data 字段不是错误：仍按合法 llm 结果处理，needs_data 默认 false
    assert result.method == "llm"
    assert result.needs_data is False


def test_route_missing_data_key_uses_heuristic(monkeypatch):
    mock_chat_json(monkeypatch, result={"ids": []})

    result = run(router.route("上个月招待费花了多少"))

    assert result.method == "llm"
    assert result.needs_data is True


def test_route_non_bool_data_is_treated_as_false(monkeypatch):
    mock_chat_json(monkeypatch, result={"ids": [], "data": "true"})

    result = run(router.route("怎么申请美国绿卡"))

    # 非布尔 data 不算 true，也不回退 BM25 / 不报错
    assert result.method == "llm"
    assert result.needs_data is False


def test_route_bm25_fallback_uses_heuristic(monkeypatch):
    mock_chat_json(monkeypatch, error=llm.LLMError("AI 暂时繁忙"))

    own_data = run(router.route("我们公司上个月招待费花了多少"))
    general = run(router.route(VAT_QUESTION))

    assert own_data.method == "bm25"
    assert own_data.needs_data is True
    assert general.method == "bm25"
    assert general.needs_data is False


@pytest.mark.parametrize(
    "question",
    [
        "我的收入是多少",
        "我们公司利润多少",
        "我司这季度交多少税",
        "本公司的税负",
        "本企业还有哪些票没入账",
        "公司的账上还有多少钱",
        "这个月开销多少",
        "本月进项多少",
        "上个月招待费花了多少",
        "这季度增值税多少",
        "本季度利润多少",
        "上季度申报了吗",
        "今年收入多少",
        "去年交了多少税",
        "台账里还有哪些没核对",
        "账上余额多少",
        "录入的发票有多少张",
        "我这季度要交多少税",
    ],
)
def test_looks_like_own_data_positives(question):
    assert router._looks_like_own_data(question) is True


@pytest.mark.parametrize(
    "question",
    [
        VAT_QUESTION,
        "小规模纳税人起征点多少",
        "怎么申请美国绿卡",
        "今天天气怎么样",
        "一般纳税人增值税税率是多少？",
        "发票开错了怎么红冲？",
    ],
)
def test_looks_like_own_data_negatives(question):
    assert router._looks_like_own_data(question) is False


# ---------------------------------------------------------------------------
# 超时 / 异常 -> BM25 兜底
# ---------------------------------------------------------------------------


def test_route_timeout_falls_back_to_bm25(monkeypatch):
    mock_chat_json(monkeypatch, result={"ids": ["digital-invoice"]}, sleep=1.0)
    monkeypatch.setattr(router, "ROUTER_TIMEOUT_SECONDS", 0.02)

    result = run(router.route(VAT_QUESTION))

    assert result.method == "bm25"
    assert result.doc_ids[0] == "vat-small-threshold"
    assert len(result.doc_ids) <= router.MAX_ROUTED_DOCS


def test_route_llm_error_falls_back_to_bm25(monkeypatch):
    mock_chat_json(monkeypatch, error=llm.LLMError("AI 暂时繁忙"))

    result = run(router.route(VAT_QUESTION))

    assert result.method == "bm25"
    assert result.doc_ids[0] == "vat-small-threshold"


def test_route_invalid_json_structure_falls_back_to_bm25(monkeypatch):
    # 合法 JSON 但没有 ids 字段 = 无效路由结果 -> BM25 兜底
    mock_chat_json(monkeypatch, result={"items": ["绿卡能抵税吗"]})

    result = run(router.route(VAT_QUESTION))

    assert result.method == "bm25"
    assert "vat-small-threshold" in result.doc_ids


def test_route_bm25_fallback_respects_in_scope_guard(monkeypatch):
    """D4.5 in-scope 保护：当前问题单独检索为空 -> 即使有上一问也判超范围。"""
    mock_chat_json(monkeypatch, error=llm.LLMError("AI 暂时繁忙"))

    result = run(
        router.route("怎么申请美国绿卡", previous_question="小规模纳税人怎么免增值税？")
    )

    assert result.doc_ids == []
    assert result.method == "none"


# ---------------------------------------------------------------------------
# 上一问 / 目录
# ---------------------------------------------------------------------------


def test_previous_question_is_prepended_in_user_message(monkeypatch):
    calls = mock_chat_json(monkeypatch, result={"ids": ["vat-small-threshold"]})
    previous = "小规模纳税人季度销售额多少以内免增值税？"

    result = run(router.route("那开专票呢？", previous_question=previous))

    assert result.doc_ids == ["vat-small-threshold"]
    assert calls[0]["messages"][1] == {
        "role": "user",
        "content": f"上一个问题：{previous}\n当前问题：那开专票呢？",
    }

    # 没有上一问时只发当前问题
    calls_without_previous = mock_chat_json(monkeypatch, result={"ids": []})
    run(router.route("普票和专票有什么区别"))
    assert calls_without_previous[0]["messages"][1] == {
        "role": "user",
        "content": "普票和专票有什么区别",
    }


def test_catalog_contains_all_sections_and_all_tags(monkeypatch):
    router.reset_catalog()
    try:
        catalog = router.get_catalog()
        lines = catalog.splitlines()
        index = retrieval.get_index()
        assert len(lines) == len(index.docs)

        by_id = {line.split("：", 1)[0].removeprefix("- "): line for line in lines}
        doc = retrieval.get_doc("vat-small-rate")
        assert doc is not None
        line = by_id["vat-small-rate"]
        assert line.startswith(f"- {doc.id}：{doc.title}｜小节：")
        assert "｜关键词：" in line
        # 所有小节标题用 ；连接
        assert "；".join(section.heading for section in doc.sections) in line
        # 全部 tags 用 、连接（不只前 8 个）
        assert "、".join(doc.tags) in line
        assert doc.tags[-1] in line
    finally:
        router.reset_catalog()
