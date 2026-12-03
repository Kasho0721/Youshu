"""财税问答接口测试：全部 mock stream_chat / chat_json，不访问真实网络。"""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest
from sqlmodel import Session, select

from app.services.legal import LEGAL_VERSION
from app.db import engine
from app.models import Conversation, Message
from app.routers import chat as chat_router
from app.services import data_tools, llm, retrieval

PASSWORD = "password123"
COMPANY_PAYLOAD = {
    "name": "测试商贸有限公司",
    "short_name": "测试商贸",
    "taxpayer_type": "small",
    "industry": "批发零售",
    "region": "广东省深圳市",
}

VAT_QUESTION = "小规模纳税人季度销售额多少以内免增值税？"
DEFAULT_DELTAS = ("小规模纳税人", "季度销售额为", "**30万元**")
DEFAULT_SUGGESTIONS = ("季度怎么申报？", "专票能开吗？", "超过30万怎么算？")


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def register_user(client, username: str, *, with_company: bool = True) -> dict[str, str]:
    """注册用户（可选填企业资料），返回 Authorization 头。"""
    response = client.post(
        "/api/auth/register",
        json={"username": username, "password": PASSWORD, "agree": True, "terms_version": LEGAL_VERSION},
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    if with_company:
        saved = client.put("/api/company", json=COMPANY_PAYLOAD, headers=headers)
        assert saved.status_code == 200, saved.text
    return headers


# 明显无关问题的固定拒答开头（与 prompts 无依据规则②一致）
OFF_TOPIC_PREFIX = "这个我答不了"
OFF_TOPIC_ANSWER = OFF_TOPIC_PREFIX + "，可以问我税、发票、社保或者你自己的账。"
_ROUTER_MARKER = "检索路由器"
# route_ids 默认值：让路由的 chat_json 抛 LLMError -> router 走真实 BM25 兜底
_FALLBACK = object()


class MockLLM:
    """记录调用参数的假 LLM（区分路由 / 追问建议 / 工具轮 / 最终流式）。"""

    def __init__(self) -> None:
        self.stream_calls: list[list[dict]] = []
        self.stream_kwargs: list[dict] = []
        self.json_calls: list[list[dict]] = []
        self.route_calls: list[list[dict]] = []
        self.suggestion_calls: list[list[dict]] = []
        self.stream_with_tools_calls: list[dict] = []


def mock_llm(
    monkeypatch,
    *,
    deltas=DEFAULT_DELTAS,
    suggestions=DEFAULT_SUGGESTIONS,
    stream_error: Exception | None = None,
    json_error: Exception | None = None,
    route_ids=_FALLBACK,
    route_data: bool | None = None,
    tool_events=None,
    tool_rounds=None,
    stream_with_tools_error=_FALLBACK,
) -> MockLLM:
    """替换 stream_chat / chat_json / stream_with_tools。

    - route_ids：控制路由 chat_json（默认抛 LLMError 让 router 走 BM25 兜底）；
    - route_data：路由结果的 data 字段（None = 不返回该字段，交给关键词兜底）；
    - tool_events：policy 路径流式工具轮要产出的事件列表，元素为
      ("text", str) 或 ("tool_calls", list[dict])；
    - tool_rounds：多轮工具调用的逐轮事件列表（优先于 tool_events），用于 D40-4.1
      的两轮工具调用测试；
    - stream_with_tools_error：默认 _FALLBACK = 抛 LLMError，chat.py 会降级为普通流式，
      因此既有 policy 测试不需要感知工具流程。
    """
    mock = MockLLM()

    async def fake_stream(messages, **kwargs):
        mock.stream_calls.append(list(messages))
        mock.stream_kwargs.append(dict(kwargs))
        for piece in deltas:
            yield piece
        if stream_error is not None:
            raise stream_error

    async def fake_json(messages, **kwargs):
        mock.json_calls.append(list(messages))
        system_content = messages[0].get("content", "") if messages else ""
        if _ROUTER_MARKER in system_content:
            mock.route_calls.append(list(messages))
            if route_ids is _FALLBACK:
                raise llm.LLMError("路由 mock：回退 BM25")
            selected = route_ids(messages) if callable(route_ids) else route_ids
            payload = {"ids": list(selected)}
            if route_data is not None:
                payload["data"] = route_data
            return payload
        mock.suggestion_calls.append(list(messages))
        if json_error is not None:
            raise json_error
        return {"items": list(suggestions)}

    async def fake_stream_with_tools(messages, tools, **kwargs):
        call_index = len(mock.stream_with_tools_calls)
        mock.stream_with_tools_calls.append(
            {"messages": list(messages), "tools": list(tools), "kwargs": kwargs}
        )
        if stream_with_tools_error is _FALLBACK:
            raise llm.LLMError("工具轮流式 mock：降级为普通流式")
        if stream_with_tools_error is not None:
            raise stream_with_tools_error
        if tool_rounds is not None:
            events = tool_rounds[call_index] if call_index < len(tool_rounds) else []
        elif call_index > 0:
            # 旧用例只用 tool_events 配置了单轮：第二轮模拟 LLMError，走 chat.py 的
            # 「后续轮次尚未发送内容 -> 用 extended_messages 普通流式」兜底路径，
            # 从而保持这些用例原有断言（最终答案仍由 stream_chat 产出）。
            raise llm.LLMError("工具轮流式 mock：单轮用例结束")
        else:
            events = tool_events or []
        for event in events:
            yield event

    monkeypatch.setattr(llm, "stream_chat", fake_stream)
    monkeypatch.setattr(llm, "chat_json", fake_json)
    monkeypatch.setattr(llm, "stream_with_tools", fake_stream_with_tools)
    return mock


class FakeTaxCalcError(Exception):
    """测试用 tax_calc.TaxCalcError。"""


class FakeTaxCalc:
    """测试用 tax_calc 模块替身。

    契约：TAX_CALC_TOOLS / select_tools(policy_ids) / execute_tool / TaxCalcError。
    select_tools 按命中的政策返回计算工具子集（无映射的政策返回 []），并附带 calculate。
    """

    TAX_CALC_TOOLS = [
        {
            "type": "function",
            "function": {
                "name": "business_income_tax",
                "description": "个体工商户经营所得个人所得税",
                "parameters": {
                    "type": "object",
                    "properties": {"taxable_income": {"type": "number"}},
                    "required": ["taxable_income"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "small_vat",
                "description": "小规模纳税人增值税及附加",
                "parameters": {
                    "type": "object",
                    "properties": {"sales": {"type": "number"}},
                    "required": ["sales"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "calculate",
                "description": "通用四则运算",
                "parameters": {
                    "type": "object",
                    "properties": {"expression": {"type": "string"}},
                    "required": ["expression"],
                },
            },
        },
    ]
    # 政策 id -> 计算器名（rd-super-deduction 等无计算器的政策不在映射里 -> 0 工具）
    POLICY_TOOL_NAMES = {
        "individual-business-iit": ["business_income_tax"],
        "vat-small-threshold": ["small_vat"],
        "vat-small-rate": ["small_vat"],
    }
    TaxCalcError = FakeTaxCalcError

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.select_tools_calls: list[list[str]] = []

    def _tool_by_name(self, name: str) -> dict:
        return next(
            tool for tool in self.TAX_CALC_TOOLS if tool["function"]["name"] == name
        )

    def select_tools(self, policy_ids) -> list[dict]:
        """按命中的政策 id 返回工具子集；无映射时返回 []。"""
        self.select_tools_calls.append(list(policy_ids))
        selected: list[dict] = []
        for doc_id in policy_ids:
            for name in self.POLICY_TOOL_NAMES.get(doc_id, []):
                tool = self._tool_by_name(name)
                if tool not in selected:
                    selected.append(tool)
        if selected:
            calculate_tool = self._tool_by_name("calculate")
            if calculate_tool not in selected:
                selected.append(calculate_tool)
        return selected

    def execute_tool(
        self,
        name: str,
        arguments: dict,
        *,
        city_tier_override: str | None = None,
    ) -> dict:
        if city_tier_override and name == "small_vat":
            arguments = {**arguments, "city_tier": city_tier_override}
        self.calls.append((name, arguments))
        if name == "business_income_tax":
            income = arguments.get("taxable_income")
            if not isinstance(income, (int, float)) or income < 0:
                raise FakeTaxCalcError("taxable_income 必须是非负数字")
            return {
                "result": 54750.0,
                "steps": ["500000 × 30% − 40500 = 109500", "109500 × 50% = 54750"],
                "basis": "individual-business-iit",
                "notes": ["超过200万元的部分不适用减半"],
            }
        if name == "small_vat":
            sales = arguments.get("sales")
            if not isinstance(sales, (int, float)) or sales < 0:
                raise FakeTaxCalcError("sales 必须是非负数字")
            return {
                "result": 3500.0,
                "steps": ["350000 × 1% = 3500"],
                "basis": "vat-small-threshold",
                "notes": [],
            }
        raise FakeTaxCalcError(f"未知工具：{name}")


@pytest.fixture(autouse=True)
def default_tax_calc(monkeypatch):
    """默认把 chat.tax_calc 换成 FakeTaxCalc，避免测试触达真实 tax_calc。

    需要自定义行为的用例可以在测试体内再次 monkeypatch 覆盖。
    """
    fake = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake)
    return fake


def parse_sse(text: str) -> list[tuple[str, dict]]:
    """把 SSE 响应文本解析成 [(event, data), ...]。"""
    events: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_text: str | None = None
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[len("event: ") :]
            elif line.startswith("data: "):
                data_text = line[len("data: ") :]
        assert event_name is not None, f"SSE 块缺少 event 行：{block!r}"
        assert data_text is not None, f"SSE 块缺少 data 行：{block!r}"
        events.append((event_name, json.loads(data_text)))
    return events


def stream_chat(client, headers, *, message=VAT_QUESTION, conversation_id=None):
    payload = {"message": message}
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    return client.post("/api/chat/stream", json=payload, headers=headers)


# ---------------------------------------------------------------------------
# SSE 主流程
# ---------------------------------------------------------------------------


def test_chat_stream_event_order_meta_delta_done_suggestions(client, monkeypatch):
    headers = register_user(client, "chat_owner")
    mock = mock_llm(monkeypatch)

    response = stream_chat(client, headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"

    events = parse_sse(response.text)
    names = [name for name, _ in events]
    # FIX-2：done 提前到 suggestions 之前，追问生成不再阻塞主回答结束
    assert names == ["meta", "delta", "delta", "delta", "done", "suggestions"]

    # meta：会话 id + 政策引用 + basis（默认路由 mock 抛错 -> BM25 兜底命中起征点政策）
    meta = events[0][1]
    conversation_id = meta["conversation_id"]
    assert isinstance(conversation_id, int)
    assert meta["basis"] == "policy"
    assert meta["citations"], "应带政策引用"
    assert len(mock.route_calls) == 1
    # citations 每文档一条，section 为空（整份文档作为依据）
    doc_ids = [citation["doc_id"] for citation in meta["citations"]]
    assert doc_ids[0] == "vat-small-threshold"
    assert len(doc_ids) == len(set(doc_ids))
    for citation in meta["citations"]:
        assert citation["section"] == ""
        assert set(citation) == {"doc_id", "title", "section", "source"}

    # delta：逐字拼接后与模型输出一致
    deltas = [payload["text"] for name, payload in events if name == "delta"]
    assert deltas == list(DEFAULT_DELTAS)
    answer = "".join(deltas)
    assert answer == "小规模纳税人季度销售额为**30万元**"

    # done：先于 suggestions 发送，带 assistant message_id（前端收到即可解锁输入框）
    done = events[-2][1]
    message_id = done["message_id"]
    assert isinstance(message_id, int)

    # suggestions：done 之后才生成 3 个 ≤12 字追问，只调用一次「追问」chat_json
    suggestions = events[-1][1]["items"]
    assert suggestions == list(DEFAULT_SUGGESTIONS)
    assert len(mock.suggestion_calls) == 1
    assert len(suggestions) == 3
    assert all(len(item) <= 12 for item in suggestions)

    # LLM 只调用一次，且 system prompt 带企业资料 / 全政策小节 / 回答规则
    assert len(mock.stream_calls) == 1
    system_prompt = mock.stream_calls[0][0]["content"]
    assert mock.stream_calls[0][0]["role"] == "system"
    assert "测试商贸" in system_prompt
    assert "今天日期：" in system_prompt
    assert "【依据1】" in system_prompt
    assert "【回答规则】" in system_prompt
    # D4.7：命中政策的完整原文——指定文档的每个 ## 小节都进 prompt
    routed_doc = retrieval.get_doc("vat-small-threshold")
    assert routed_doc is not None
    for section in routed_doc.sections:
        assert f"## {section.heading}" in system_prompt
        assert section.body in system_prompt
    # 有依据时用「政策优先」规则②；无依据规则不应出现
    assert "（政策原文没写到，以下是一般做法）" in system_prompt
    assert OFF_TOPIC_PREFIX not in system_prompt
    assert "这个问题不在我的服务范围内" not in system_prompt
    # FIX-2.2：policy 路径提示模型涉及金额/税额必须调用计算工具
    assert "必须调用计算工具" in system_prompt
    assert '回答只给结论和关键数字；用户问"怎么算的"时再列出工具返回的 steps。' in system_prompt
    assert "steps 可以直接展示给用户" not in system_prompt
    # Step0：计算前先换算成元、回答金额用元表示（避免 20.48 万元这类字面不符）
    assert "调用计算工具前，先把所有金额统一换算成元" in system_prompt
    assert "368 万写成 3680000" in system_prompt
    assert "不要用万元代替元" in system_prompt
    # FIX-3：用户描述与企业资料不一致时要说明两种情况并提醒更新企业设置
    assert "用户描述与企业资料不一致时" in system_prompt
    assert "企业设置" in system_prompt
    # D40-1：新增规则⑧，本企业数据只能引用摘要/工具结果
    assert "⑧ 涉及本企业的收入、支出、税额、申报情况时" in system_prompt
    assert "只能使用【经营数据摘要】或工具返回的数字" in system_prompt
    # D40-1：稳定部分在前（规则 → 政策 → 企业资料），变化部分在后（摘要 → 日期）
    assert system_prompt.index("【回答规则】") < system_prompt.index("【政策依据】")
    assert system_prompt.index("【政策依据】") < system_prompt.index("【企业资料】")
    assert system_prompt.index("【企业资料】") < system_prompt.index(
        "本企业尚未录入任何账目。"
    )
    assert system_prompt.index("本企业尚未录入任何账目。") < system_prompt.index(
        "今天日期："
    )
    # FIX-6：规则⑤ 明确禁止模型自己加免责声明（前端统一添加）
    assert "结尾不要写" in system_prompt
    assert "仅供参考" in system_prompt
    assert "以税务机关为准" in system_prompt
    assert "前端会统一添加" in system_prompt
    assert mock.stream_calls[0][-1] == {"role": "user", "content": VAT_QUESTION}

    # 消息落库：user + assistant，assistant 的 citations / basis 与 meta 一致
    messages = client.get(
        f"/api/chat/conversations/{conversation_id}/messages", headers=headers
    ).json()
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[0]["content"] == VAT_QUESTION
    assert messages[0]["basis"] == "policy"
    assert messages[1]["id"] == message_id
    assert messages[1]["content"] == answer
    assert messages[1]["basis"] == "policy"
    assert messages[1]["citations"] == meta["citations"]

    # 会话列表：标题 = 首个问题前 30 字
    conversations = client.get("/api/chat/conversations", headers=headers).json()
    assert len(conversations) == 1
    assert conversations[0]["id"] == conversation_id
    assert conversations[0]["title"] == VAT_QUESTION[:30]


def test_conversation_title_is_first_30_chars_of_question(client, monkeypatch):
    headers = register_user(client, "chat_title")
    mock_llm(monkeypatch)
    question = "小型微利企业所得税优惠的认定条件和实际税负到底应该怎么计算呢"

    response = stream_chat(client, headers, message=question)
    assert response.status_code == 200
    conversation_id = parse_sse(response.text)[0][1]["conversation_id"]

    conversations = client.get("/api/chat/conversations", headers=headers).json()
    assert conversations[0]["title"] == question[:30]
    assert len(conversations[0]["title"]) == 30


# ---------------------------------------------------------------------------
# 异常 / 降级
# ---------------------------------------------------------------------------


def test_llm_error_sends_error_event_and_stops(client, monkeypatch):
    headers = register_user(client, "chat_error")
    mock = mock_llm(
        monkeypatch,
        deltas=(),
        stream_error=llm.LLMError("AI 暂时繁忙，请稍后重试"),
    )

    response = stream_chat(client, headers)

    assert response.status_code == 200
    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "error"]
    assert events[-1][1] == {"detail": "AI 暂时繁忙，请稍后重试"}
    # 绝不泄漏原始异常 / traceback；出错后不再生成追问
    assert "Traceback" not in response.text
    assert len(mock.suggestion_calls) == 0

    # 没有任何 delta 时不保存空 assistant 消息
    conversation_id = events[0][1]["conversation_id"]
    messages = client.get(
        f"/api/chat/conversations/{conversation_id}/messages", headers=headers
    ).json()
    assert [message["role"] for message in messages] == ["user"]


def test_error_after_partial_output_saves_interrupted_message(client, monkeypatch):
    headers = register_user(client, "chat_partial")
    mock_llm(
        monkeypatch,
        deltas=("部分回答",),
        stream_error=llm.LLMError("AI 暂时繁忙，请稍后重试"),
    )

    response = stream_chat(client, headers)
    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "error"]
    assert events[-1][1]["detail"] == "AI 暂时繁忙，请稍后重试"

    conversation_id = events[0][1]["conversation_id"]
    messages = client.get(
        f"/api/chat/conversations/{conversation_id}/messages", headers=headers
    ).json()
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[-1]["content"] == "部分回答（已中断）"


def test_client_disconnect_saves_partial_message(client, monkeypatch):
    """客户端中途断开：保存已生成部分并追加「（已中断）」。"""
    with Session(engine) as session:
        conversation = Conversation(company_id=1, title="断开测试")
        session.add(conversation)
        session.commit()
        session.refresh(conversation)
        conversation_id = int(conversation.id)

    async def fake_stream(messages, **kwargs):
        yield "第一段"
        yield "第二段"

    monkeypatch.setattr(llm, "stream_chat", fake_stream)

    async def consume_then_close() -> None:
        generator = chat_router._event_stream(
            conversation_id=conversation_id,
            messages=[{"role": "user", "content": "断开测试"}],
            question="断开测试",
            citations=[],
            basis="general",
            tools=[],
        )
        assert (await generator.__anext__()).startswith("event: meta")
        assert (await generator.__anext__()).startswith("event: delta")
        # 模拟 Starlette 在客户端断开时抛 GeneratorExit / 取消任务
        await generator.aclose()

    asyncio.run(consume_then_close())

    with Session(engine) as session:
        messages = session.exec(
            select(Message).where(Message.conversation_id == conversation_id)
        ).all()
    assert [(message.role, message.content) for message in messages] == [
        ("assistant", "第一段（已中断）")
    ]


def test_empty_stream_disconnect_saves_nothing(client, monkeypatch):
    """还没生成任何内容就断开：不产生只有「（已中断）」的空消息。"""
    with Session(engine) as session:
        conversation = Conversation(company_id=1, title="空断开测试")
        session.add(conversation)
        session.commit()
        session.refresh(conversation)
        conversation_id = int(conversation.id)

    async def empty_stream(messages, **kwargs):
        if False:  # pragma: no cover - 只是为了让它成为 async generator
            yield ""

    monkeypatch.setattr(llm, "stream_chat", empty_stream)

    async def close_immediately() -> None:
        generator = chat_router._event_stream(
            conversation_id=conversation_id,
            messages=[{"role": "user", "content": "空断开测试"}],
            question="空断开测试",
            citations=[],
            basis="general",
            tools=[],
        )
        assert (await generator.__anext__()).startswith("event: meta")
        await generator.aclose()

    asyncio.run(close_immediately())

    with Session(engine) as session:
        messages = session.exec(
            select(Message).where(Message.conversation_id == conversation_id)
        ).all()
    assert messages == []


def test_disconnect_after_done_does_not_duplicate_assistant(client, monkeypatch):
    """done 之后客户端不再读 suggestions：已保存的 assistant 消息不能重复写成「已中断」。"""
    with Session(engine) as session:
        conversation = Conversation(company_id=1, title="done 后断开测试")
        session.add(conversation)
        session.commit()
        session.refresh(conversation)
        conversation_id = int(conversation.id)

    async def fake_stream(messages, **kwargs):
        yield "完整回答"

    async def fake_json(messages, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("无 citations 时不应调用 chat_json")

    monkeypatch.setattr(llm, "stream_chat", fake_stream)
    monkeypatch.setattr(llm, "chat_json", fake_json)

    async def consume_until_done_then_close() -> None:
        generator = chat_router._event_stream(
            conversation_id=conversation_id,
            messages=[{"role": "user", "content": "测试"}],
            question="测试",
            citations=[],
            basis="general",
            tools=[],
        )
        assert (await generator.__anext__()).startswith("event: meta")
        assert (await generator.__anext__()).startswith("event: delta")
        assert (await generator.__anext__()).startswith("event: done")
        # done 之后前端可能立即停止读取/断开；此时绝不能重复保存 assistant
        await generator.aclose()

    asyncio.run(consume_until_done_then_close())

    with Session(engine) as session:
        messages = session.exec(
            select(Message).where(Message.conversation_id == conversation_id)
        ).all()
    assert [(message.role, message.content) for message in messages] == [
        ("assistant", "完整回答")
    ]


def test_suggestions_failure_sends_empty_items_and_still_done(client, monkeypatch):
    headers = register_user(client, "chat_suggest_fail")
    mock_llm(monkeypatch, json_error=llm.LLMError("AI 返回的数据格式异常"))

    response = stream_chat(client, headers)

    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names == ["meta", "delta", "delta", "delta", "done", "suggestions"]
    # 追问生成失败不影响主回答：done 仍先到达，随后是空建议
    assert isinstance(events[-2][1]["message_id"], int)
    assert events[-1][1] == {"items": []}


def test_suggestion_items_are_truncated_to_12_chars(client, monkeypatch):
    headers = register_user(client, "chat_suggest_len")
    long_suggestion = "这是一个明显超过十二个字的追问问题"
    mock_llm(monkeypatch, suggestions=(long_suggestion, "短问题", ""))

    response = stream_chat(client, headers)
    events = parse_sse(response.text)
    suggestions = events[-1][1]["items"]
    assert suggestions == [long_suggestion[:12], "短问题"]


def test_general_answer_off_topic_has_no_citations_and_no_suggestions(client, monkeypatch):
    """D4.7：路由为空 -> basis=general、无政策框；模型固定拒答 -> 不发追问。"""
    headers = register_user(client, "chat_general_off_topic")
    mock = mock_llm(monkeypatch, route_ids=[], deltas=(OFF_TOPIC_ANSWER,))

    response = stream_chat(client, headers, message="怎么申请美国绿卡")

    events = parse_sse(response.text)
    meta = events[0][1]
    assert meta["citations"] == []
    assert meta["basis"] == "general"
    assert [name for name, _ in events] == ["meta", "delta", "done", "suggestions"]
    assert events[-1][1] == {"items": []}
    assert len(mock.suggestion_calls) == 0

    # 落库的 assistant 消息带 basis=general，历史接口也返回 basis
    messages = client.get(
        f"/api/chat/conversations/{meta['conversation_id']}/messages", headers=headers
    ).json()
    assert messages[-1]["basis"] == "general"
    assert messages[-1]["citations"] == []


def test_general_tax_question_still_generates_suggestions(client, monkeypatch):
    """D4.7：无政策依据但属于正常财税问题时，仍然生成追问建议。"""
    headers = register_user(client, "chat_general_tax")
    mock = mock_llm(monkeypatch, route_ids=[], deltas=("社保需要按月申报缴纳。",))

    response = stream_chat(client, headers, message="公司必须给员工交社保吗？")

    events = parse_sse(response.text)
    meta = events[0][1]
    assert meta["basis"] == "general"
    assert meta["citations"] == []
    assert events[-1][1]["items"] == list(DEFAULT_SUGGESTIONS)
    assert len(mock.suggestion_calls) == 1


def test_general_basis_prompt_uses_general_rules(client, monkeypatch):
    """D4.7：无政策依据时 system prompt 使用 general 版规则②。"""
    headers = register_user(client, "chat_general_rules")
    mock = mock_llm(monkeypatch, route_ids=[])

    stream_chat(client, headers, message="出口退税怎么办理？")

    system_prompt = mock.stream_calls[0][0]["content"]
    assert "未检索到相关政策依据" in system_prompt
    assert "具体以当地税务机关口径为准，可拨打12366咨询" not in system_prompt
    assert f"「{OFF_TOPIC_ANSWER}」" in system_prompt
    assert f"不要回复「{OFF_TOPIC_PREFIX}」" in system_prompt
    assert '不要寒暄，不要复述问题，不要在结尾总结或问"还有什么可以帮你"。' in system_prompt
    # FIX-4：长度要求放在规则②最前
    assert "② 回答不超过200字（长度要求最优先）" in system_prompt
    # FIX-3：general 场景同样要求处理企业资料冲突
    assert "用户描述与企业资料不一致时" in system_prompt
    assert "企业设置" in system_prompt
    # D40-1：general 版是企业自身的收入/支出/税额/申报问题属于服务范围
    assert "本企业的收入、支出、税额、申报情况等问题都属于财税范围" in system_prompt
    assert "⑦ 涉及本企业的收入、支出、税额、申报情况时" in system_prompt
    assert "⑧ 涉及本企业" not in system_prompt
    # 无依据场景不应出现「政策优先」的规则②，也不提供工具规则
    assert "（政策原文没写到，以下是一般做法）" not in system_prompt
    assert "以下内容政策原文未涉及，为一般性说明" not in system_prompt
    assert "必须调用计算工具" not in system_prompt


def test_route_selected_docs_full_sections_and_one_citation_per_doc(client, monkeypatch):
    """D4.7：路由选中的每份文档全部小节进 prompt；citations 每文档一条。"""
    headers = register_user(client, "chat_full_docs")
    mock = mock_llm(monkeypatch, route_ids=["vat-small-threshold", "vat-small-rate"])

    response = stream_chat(client, headers)
    events = parse_sse(response.text)
    meta = events[0][1]

    expected_docs = [
        retrieval.get_doc("vat-small-threshold"),
        retrieval.get_doc("vat-small-rate"),
    ]
    assert all(doc is not None for doc in expected_docs)
    # citations：每份文档一条、section 为空、顺序与路由一致
    assert [citation["doc_id"] for citation in meta["citations"]] == [
        "vat-small-threshold",
        "vat-small-rate",
    ]
    for citation, doc in zip(meta["citations"], expected_docs):
        assert citation == {
            "doc_id": doc.id,
            "title": doc.title,
            "section": "",
            "source": doc.source,
        }
    # prompt：两份文档的全部 ## 小节都在
    system_prompt = mock.stream_calls[0][0]["content"]
    for index, doc in enumerate(expected_docs, start=1):
        assert f"【依据{index}】{doc.title}" in system_prompt
        for section in doc.sections:
            assert f"## {section.heading}" in system_prompt
            assert section.body in system_prompt


def test_chat_data_summary_is_isolated_per_company(client, monkeypatch):
    """D40-1：两家公司各自的台账互不串数据（只出现本企业的收入合计）。"""
    headers_a = register_user(client, "chat_data_a")
    headers_b = register_user(client, "chat_data_b")
    entry_date = date.today().isoformat()

    def add_income(headers, amount):
        response = client.post(
            "/api/ledger",
            json={
                "direction": "income",
                "date": entry_date,
                "amount": amount,
                "total": amount,
                "category": "产品收入",
                "source": "manual",
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text

    add_income(headers_a, 123456.78)
    add_income(headers_b, 987654.32)

    mock_a = mock_llm(monkeypatch)
    response_a = stream_chat(client, headers_a, message="我这个季度收入多少？")
    assert response_a.status_code == 200
    system_a = mock_a.stream_calls[0][0]["content"]
    assert "【经营数据摘要】" in system_a
    assert "123,456.78" in system_a
    assert "987,654.32" not in system_a

    mock_b = mock_llm(monkeypatch)
    response_b = stream_chat(client, headers_b, message="我这个季度收入多少？")
    assert response_b.status_code == 200
    system_b = mock_b.stream_calls[0][0]["content"]
    assert "987,654.32" in system_b
    assert "123,456.78" not in system_b


# ---------------------------------------------------------------------------
# FIX-2.2 / FIX-3 / FIX-4 / D4.9：流式工具轮 + reset + general 限长
# ---------------------------------------------------------------------------


def _tool_call_dict(name="business_income_tax", arguments=None, call_id="call_1") -> dict:
    """构造 stream_with_tools 组装后的 tool_calls 元素。"""
    if isinstance(arguments, dict):
        argument_text = json.dumps(arguments, ensure_ascii=False)
    elif isinstance(arguments, str):
        argument_text = arguments
    else:
        argument_text = "{}"
    return {"id": call_id, "name": name, "arguments": argument_text}


def test_policy_flow_executes_tool_then_streams_final_answer(client, monkeypatch):
    """policy 路径：stream_with_tools 组装出 tool_call -> execute_tool -> 追加 tool 消息 -> 流式回答。"""
    headers = register_user(client, "chat_tool_flow")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(
        monkeypatch,
        route_ids=["individual-business-iit"],
        tool_events=[
            ("tool_calls", [_tool_call_dict(arguments={"taxable_income": 500000})])
        ],
        stream_with_tools_error=None,
        deltas=("109500 × 50% = ", "**54750元**"),
    )

    response = stream_chat(client, headers, message="个体户一年赚50万交多少税")

    assert response.status_code == 200
    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "delta", "done", "suggestions"]
    assert events[0][1]["basis"] == "policy"

    # 工具确实被执行（参数由 arguments JSON 字符串解析而来）
    assert fake_tax_calc.calls == [("business_income_tax", {"taxable_income": 500000})]
    assert fake_tax_calc.select_tools_calls == [["individual-business-iit"]]
    # D40-4.1：第一轮工具调用后会再问一轮；旧 mock 在第二轮抛 LLMError，走普通流式兜底
    assert len(mock.stream_with_tools_calls) == 2
    # D4.9 方案B：只下发该政策对应的工具子集（不是全量 TAX_CALC_TOOLS）
    expected_tools = fake_tax_calc.select_tools(["individual-business-iit"])
    assert mock.stream_with_tools_calls[0]["tools"] == expected_tools
    assert mock.stream_with_tools_calls[0]["tools"] != FakeTaxCalc.TAX_CALC_TOOLS

    # 最终答案通过 stream_chat(扩展后的 messages) 流式输出
    assert len(mock.stream_calls) == 1
    extended = mock.stream_calls[0]
    assert extended[0]["role"] == "system"
    assert extended[1] == {"role": "user", "content": "个体户一年赚50万交多少税"}
    assert extended[2]["role"] == "assistant"
    assert extended[2]["tool_calls"][0]["id"] == "call_1"
    assert extended[2]["tool_calls"][0]["function"]["name"] == "business_income_tax"
    tool_message = extended[3]
    assert tool_message["role"] == "tool"
    assert tool_message["tool_call_id"] == "call_1"
    tool_payload = json.loads(tool_message["content"])
    assert tool_payload["result"] == 54750.0
    assert tool_payload["basis"] == "individual-business-iit"
    # 工具路径的最终流式回答不传 general 的 max_tokens
    assert "max_tokens" not in mock.stream_kwargs[0]

    answer = "".join(payload["text"] for name, payload in events if name == "delta")
    assert answer == "109500 × 50% = **54750元**"
    messages = client.get(
        f"/api/chat/conversations/{events[0][1]['conversation_id']}/messages",
        headers=headers,
    ).json()
    assert messages[-1]["content"] == answer


def test_non_calc_policy_skips_tool_round(client, monkeypatch):
    """D4.9 方案B：命中的政策没有对应计算器（研发加计扣除）-> 0 工具，直接普通流式。"""
    headers = register_user(client, "chat_no_calc_tools")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(
        monkeypatch,
        route_ids=["rd-super-deduction"],
        deltas=("研发费用可以按规定加计扣除。",),
    )

    response = stream_chat(client, headers, message="研发人员工资能加计扣除吗")

    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "done", "suggestions"]
    assert events[0][1]["basis"] == "policy"
    # 路由命中 rd-super-deduction -> select_tools 返回 [] -> 不进入工具轮
    assert fake_tax_calc.select_tools_calls == [["rd-super-deduction"]]
    assert mock.stream_with_tools_calls == []
    assert len(mock.stream_calls) == 1
    # policy 无工具时走普通流式，不传 general 的 max_tokens
    assert "max_tokens" not in mock.stream_kwargs[0]
    answer = "".join(payload["text"] for name, payload in events if name == "delta")
    assert answer == "研发费用可以按规定加计扣除。"


def test_calc_policy_passes_selected_tool_subset(client, monkeypatch):
    """D4.9 方案B：计算类政策 -> select_tools 子集传给 stream_with_tools（非全量）。"""
    headers = register_user(client, "chat_calc_subset")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(
        monkeypatch,
        route_ids=["vat-small-threshold"],
        tool_events=[
            (
                "tool_calls",
                [
                    _tool_call_dict(
                        name="small_vat",
                        arguments={"sales": 350000, "period": "quarter"},
                    )
                ],
            )
        ],
        stream_with_tools_error=None,
        deltas=("应纳增值税 **3500元**，附加税费 **210元**。",),
    )

    response = stream_chat(
        client, headers, message="小规模纳税人季度不含税卖了35万，要交多少增值税和附加税"
    )

    events = parse_sse(response.text)
    assert events[0][1]["basis"] == "policy"
    # 先记录服务端实际调用，再在测试里调用 select_tools 计算预期子集
    recorded_select_calls = list(fake_tax_calc.select_tools_calls)
    expected_tools = fake_tax_calc.select_tools(["vat-small-threshold"])
    assert [tool["function"]["name"] for tool in expected_tools] == [
        "small_vat",
        "calculate",
    ]
    assert recorded_select_calls == [["vat-small-threshold"]]
    assert mock.stream_with_tools_calls[0]["tools"] == expected_tools
    assert mock.stream_with_tools_calls[0]["tools"] != FakeTaxCalc.TAX_CALC_TOOLS
    # D20：small_vat 的城建税档次以企业资料为准（默认市区）
    assert fake_tax_calc.calls == [
        ("small_vat", {"sales": 350000, "period": "quarter", "city_tier": "urban"})
    ]
    answer = "".join(payload["text"] for name, payload in events if name == "delta")
    assert answer == "应纳增值税 **3500元**，附加税费 **210元**。"


def test_select_tools_failure_falls_back_to_plain_stream(client, monkeypatch):
    """select_tools 抛异常：按无工具降级为普通流式，不影响问答主流程。"""
    headers = register_user(client, "chat_select_tools_fail")
    fake_tax_calc = FakeTaxCalc()

    def broken_select_tools(policy_ids):
        raise RuntimeError("tool mapping broken")

    monkeypatch.setattr(fake_tax_calc, "select_tools", broken_select_tools)
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(monkeypatch, route_ids=["vat-small-threshold"])

    response = stream_chat(client, headers, message="小规模纳税人季度销售额多少以内免增值税？")

    events = parse_sse(response.text)
    assert [name for name, _ in events] == [
        "meta",
        "delta",
        "delta",
        "delta",
        "done",
        "suggestions",
    ]
    assert "error" not in [name for name, _ in events]
    assert mock.stream_with_tools_calls == []
    assert len(mock.stream_calls) == 1


def test_unknown_tool_returns_error_message_to_model(client, monkeypatch):
    """未知工具名：把 {"error": 中文} 作为 tool 消息交给模型，不崩溃。"""
    headers = register_user(client, "chat_tool_unknown")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(
        monkeypatch,
        route_ids=["vat-small-threshold"],
        tool_events=[
            ("tool_calls", [_tool_call_dict(name="no_such_tool", arguments={"foo": 1})])
        ],
        stream_with_tools_error=None,
    )

    response = stream_chat(client, headers, message="小规模纳税人起征点是多少？")

    assert response.status_code == 200
    events = parse_sse(response.text)
    assert "error" not in [name for name, _ in events]
    assert [name for name, _ in events] == ["meta", "delta", "delta", "delta", "done", "suggestions"]

    tool_message = mock.stream_calls[0][-1]
    assert tool_message["role"] == "tool"
    payload = json.loads(tool_message["content"])
    assert "error" in payload
    assert "未知工具" in payload["error"]
    assert fake_tax_calc.calls == [("no_such_tool", {"foo": 1})]


def test_bad_tool_arguments_return_error_message_without_crashing(client, monkeypatch):
    """tool_call.arguments 不是合法 JSON：不执行工具，返回 error tool 消息给模型。"""
    headers = register_user(client, "chat_tool_bad_args")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(
        monkeypatch,
        route_ids=["vat-small-threshold"],
        tool_events=[
            (
                "tool_calls",
                [_tool_call_dict(arguments="{not-a-json")],
            )
        ],
        stream_with_tools_error=None,
    )

    response = stream_chat(client, headers, message="小规模纳税人起征点是多少？")

    assert response.status_code == 200
    events = parse_sse(response.text)
    assert "error" not in [name for name, _ in events]
    # 参数解析失败时绝不执行工具
    assert fake_tax_calc.calls == []
    tool_payload = json.loads(mock.stream_calls[0][-1]["content"])
    assert "error" in tool_payload


def test_short_lead_in_before_tool_call_is_discarded(client, monkeypatch):
    """<30 字引导语后收到 tool_calls：丢弃缓冲，不发文本、不发 reset。"""
    headers = register_user(client, "chat_tool_lead_in")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(
        monkeypatch,
        route_ids=["individual-business-iit"],
        tool_events=[
            ("text", "我来帮您计算一下"),
            ("tool_calls", [_tool_call_dict(arguments={"taxable_income": 500000})]),
        ],
        stream_with_tools_error=None,
        deltas=("最终答案：", "**54750元**"),
    )

    response = stream_chat(client, headers, message="个体户一年赚50万交多少税")

    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names == ["meta", "delta", "delta", "done", "suggestions"]
    assert "reset" not in names
    answer = "".join(payload["text"] for name, payload in events if name == "delta")
    assert answer == "最终答案：**54750元**"
    assert "我来帮您计算一下" not in answer
    assert mock.stream_with_tools_calls[0]["messages"][1] == {
        "role": "user",
        "content": "个体户一年赚50万交多少税",
    }
    assert fake_tax_calc.calls


def test_long_text_before_tool_call_sends_reset_and_clears_saved_parts(client, monkeypatch):
    """>=30 字文本后收到 tool_calls：先发 reset，再发最终答案；落库内容不含作废引导语。"""
    headers = register_user(client, "chat_tool_reset")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    lead_in = "根据您提供的销售额数据，我先判断是否达到起征点，再计算增值税和附加税。"
    assert len(lead_in) >= 30  # 会被 flush 给前端
    mock = mock_llm(
        monkeypatch,
        route_ids=["individual-business-iit"],
        tool_events=[
            ("text", lead_in),
            ("tool_calls", [_tool_call_dict(arguments={"taxable_income": 500000})]),
        ],
        stream_with_tools_error=None,
        deltas=("最终答案：", "**54750元**"),
    )

    response = stream_chat(client, headers, message="个体户一年赚50万交多少税")

    events = parse_sse(response.text)
    assert [name for name, _ in events] == [
        "meta",
        "delta",
        "reset",
        "delta",
        "delta",
        "done",
        "suggestions",
    ]
    # 第一条 delta 是已 flush 的引导语，reset 清屏后只保留最终答案
    assert events[1] == ("delta", {"text": lead_in})
    assert events[2] == ("reset", {})
    # 所有 delta 依次拼接 = 已 flush 的引导语 + reset 后的最终答案
    deltas_text = "".join(
        payload["text"] for name, payload in events if name == "delta"
    )
    assert deltas_text == f"{lead_in}最终答案：**54750元**"
    # 落库内容 == reset 之后的最终答案（parts 同步清空）
    messages = client.get(
        f"/api/chat/conversations/{events[0][1]['conversation_id']}/messages",
        headers=headers,
    ).json()
    assert messages[-1]["content"] == "最终答案：**54750元**"
    assert lead_in not in messages[-1]["content"]


def test_plain_text_without_tool_calls_is_streamed_without_reset(client, monkeypatch):
    """没有 tool_calls：文本正常流式（含结尾 flush），不调用第二次模型、无 reset。"""
    headers = register_user(client, "chat_tool_plain")
    monkeypatch.setattr(chat_router, "tax_calc", FakeTaxCalc())
    text = "政策原文结论：**季度30万元**以内免征增值税。"
    mock = mock_llm(
        monkeypatch,
        route_ids=["vat-small-threshold"],
        tool_events=[("text", text)],
        stream_with_tools_error=None,
    )

    response = stream_chat(client, headers, message="小规模纳税人季度销售额多少以内免增值税？")

    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names == ["meta", "delta", "done", "suggestions"]
    assert "reset" not in names
    answer = "".join(payload["text"] for name, payload in events if name == "delta")
    assert answer == text
    # 没有 tool_calls 时不再调用 stream_chat
    assert mock.stream_calls == []


def test_tool_round_failure_falls_back_to_plain_stream(client, monkeypatch):
    """stream_with_tools 首事件前抛 LLMError：降级为普通流式回答，不发 error 事件。"""
    headers = register_user(client, "chat_tool_fallback")
    monkeypatch.setattr(chat_router, "tax_calc", FakeTaxCalc())
    mock = mock_llm(
        monkeypatch,
        route_ids=["vat-small-threshold"],
        stream_with_tools_error=llm.LLMError("工具轮超时"),
    )

    response = stream_chat(client, headers, message="小规模纳税人季度销售额多少以内免增值税？")

    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "delta", "delta", "done", "suggestions"]
    assert "error" not in [name for name, _ in events]
    assert len(mock.stream_with_tools_calls) == 1
    assert len(mock.stream_calls) == 1
    # 降级时用原始 messages（不带 tool 消息）
    assert all(message.get("role") != "tool" for message in mock.stream_calls[0])


def test_llm_error_after_text_sent_uses_existing_error_event(client, monkeypatch):
    """已经给客户端发过文本后才报错：沿用现有 error 事件 + 保存「（已中断）」。"""
    headers = register_user(client, "chat_tool_error_after_text")
    mock_llm(monkeypatch, route_ids=["vat-small-threshold"])
    monkeypatch.setattr(chat_router, "tax_calc", FakeTaxCalc())

    async def failing_stream_with_tools(messages, tools, **kwargs):
        yield ("text", "x" * 30)
        raise llm.LLMError("AI 暂时繁忙，请稍后重试")

    monkeypatch.setattr(llm, "stream_with_tools", failing_stream_with_tools)

    response = stream_chat(client, headers, message="小规模纳税人季度销售额多少以内免增值税？")

    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "error"]
    assert events[-1][1]["detail"] == "AI 暂时繁忙，请稍后重试"
    messages = client.get(
        f"/api/chat/conversations/{events[0][1]['conversation_id']}/messages",
        headers=headers,
    ).json()
    assert messages[-1]["content"] == "x" * 30 + "（已中断）"


def test_general_basis_skips_tools_and_limits_max_tokens(client, monkeypatch):
    """basis=general：完全不调用流式工具轮，并用 max_tokens=400 限制长度（FIX-4）。"""
    headers = register_user(client, "chat_general_limit")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(monkeypatch, route_ids=[], deltas=("社保需要按月申报缴纳。",))

    response = stream_chat(client, headers, message="公司必须给员工交社保吗？")

    events = parse_sse(response.text)
    assert events[0][1]["basis"] == "general"
    assert fake_tax_calc.calls == []
    assert fake_tax_calc.select_tools_calls == []
    assert mock.stream_with_tools_calls == []
    assert mock.stream_kwargs[0].get("max_tokens") == 400


def test_answer_stream_flushes_30_chars_before_stream_ends(monkeypatch):
    """纯文本：缓冲到 30 字立即转发，不等待流结束（asyncio.wait_for 证明首事件提前到达）。"""
    monkeypatch.setattr(chat_router, "tax_calc", FakeTaxCalc())

    async def slow_stream_with_tools(messages, tools, **kwargs):
        yield ("text", "a" * 10)
        yield ("text", "b" * 25)  # 累计 35 字，达到阈值立即 flush
        await asyncio.sleep(30)  # 流还远未结束

    monkeypatch.setattr(llm, "stream_with_tools", slow_stream_with_tools)

    async def first_event():
        generator = chat_router._answer_stream(
            [{"role": "user", "content": "x"}],
            basis="policy",
            tools=FakeTaxCalc().select_tools(["individual-business-iit"]),
        )
        try:
            return await asyncio.wait_for(generator.__anext__(), timeout=1.0)
        finally:
            await generator.aclose()

    event = asyncio.run(first_event())

    assert event == ("text", "a" * 10 + "b" * 25)


def test_answer_stream_forwards_later_text_immediately(monkeypatch):
    """flush 之后的文本片段直接转发（不再受 30 字缓冲限制）。"""
    monkeypatch.setattr(chat_router, "tax_calc", FakeTaxCalc())

    async def stream_with_tools(messages, tools, **kwargs):
        yield ("text", "x" * 30)
        yield ("text", "后续")

    monkeypatch.setattr(llm, "stream_with_tools", stream_with_tools)

    async def collect():
        return [
            event
            async for event in chat_router._answer_stream(
                [{"role": "user", "content": "x"}],
                basis="policy",
                tools=FakeTaxCalc().select_tools(["individual-business-iit"]),
            )
        ]

    assert asyncio.run(collect()) == [("text", "x" * 30), ("text", "后续")]


# ---------------------------------------------------------------------------
# D40-4：data 路径 + 台账数据工具接入
# ---------------------------------------------------------------------------


def _add_ledger_expense(
    client,
    headers,
    *,
    amount: float,
    counterparty_name: str,
    category: str = "业务招待",
) -> None:
    """给指定企业手动记一笔当日支出（分类须在白名单内）。"""
    response = client.post(
        "/api/ledger",
        json={
            "direction": "expense",
            "date": date.today().isoformat(),
            "amount": amount,
            "total": amount,
            "category": category,
            "counterparty_name": counterparty_name,
            "source": "manual",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text


def _sent_to_llm(mock: MockLLM) -> str:
    """所有发给 LLM 的 messages（路由 / 工具轮 / 最终流式 / 追问）序列化后的大字符串。"""
    payloads = [
        mock.route_calls,
        [call["messages"] for call in mock.stream_with_tools_calls],
        mock.stream_calls,
        mock.suggestion_calls,
    ]
    return json.dumps(payloads, ensure_ascii=False)


def test_data_question_uses_data_basis_data_tools_without_general_limit(
    client, monkeypatch
):
    """无政策依据的本企业数据问题：basis=data、下发数据工具、不套 general 的 400 tokens。"""
    headers = register_user(client, "chat_data_basis")
    mock = mock_llm(
        monkeypatch,
        route_ids=[],
        route_data=True,
        deltas=("本季度房租共 **6000元**。",),
    )

    response = stream_chat(client, headers, message="房租付了多少")

    events = parse_sse(response.text)
    meta = events[0][1]
    assert meta["basis"] == "data"
    assert meta["citations"] == []

    # 数据工具确实下发给流式工具轮（不只 tax_calc 工具）
    assert len(mock.stream_with_tools_calls) == 1
    tool_names = [
        tool["function"]["name"]
        for tool in mock.stream_with_tools_calls[0]["tools"]
    ]
    assert "query_ledger" in tool_names
    assert set(data_tools.DATA_TOOL_NAMES).issubset(tool_names)

    # 工具轮降级为普通流式时也不能带 general 的 max_tokens=400
    assert mock.stream_kwargs[0].get("max_tokens") is None

    # data 版规则②（200 字）+ 数据工具规则；不使用 general 版规则②
    system_prompt = mock.stream_calls[0][0]["content"]
    assert "本次问题与本企业已录入的数据有关" in system_prompt
    assert "回答控制在200字以内" in system_prompt
    assert "回答控制在300字以内" not in system_prompt
    assert "回答不超过200字" not in system_prompt
    assert "⑧ 需要本企业的明细、其他期间的数字或税额估算时" in system_prompt

    # 落库 basis=data
    messages = client.get(
        f"/api/chat/conversations/{meta['conversation_id']}/messages", headers=headers
    ).json()
    assert messages[-1]["basis"] == "data"


def test_data_tool_returns_only_current_company_data(client, monkeypatch):
    """模型调用 query_ledger：tool 消息是本企业真实结果，另一家公司的数据绝不出现在任何发给 LLM 的消息里。"""
    headers_a = register_user(client, "chat_data_tool_a")
    headers_b = register_user(client, "chat_data_tool_b")
    _add_ledger_expense(
        client, headers_a, amount=500, counterparty_name="甲方专属对手方有限公司"
    )
    _add_ledger_expense(
        client, headers_b, amount=900, counterparty_name="乙方机密对手方有限公司"
    )

    mock = mock_llm(
        monkeypatch,
        route_ids=[],
        route_data=True,
        tool_events=[
            (
                "tool_calls",
                [
                    _tool_call_dict(
                        name="query_ledger",
                        arguments={"category": "业务招待"},
                        call_id="call_ledger",
                    )
                ],
            )
        ],
        stream_with_tools_error=None,
        deltas=("本季度业务招待费共 **500元**。",),
    )

    response = stream_chat(client, headers_a, message="招待费花了多少")

    events = parse_sse(response.text)
    assert events[0][1]["basis"] == "data"
    assert "error" not in [name for name, _ in events]

    # 最终 stream_chat 的 messages 里包含真实工具结果
    tool_messages = [
        message for message in mock.stream_calls[0] if message.get("role") == "tool"
    ]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "call_ledger"
    payload = json.loads(tool_messages[0]["content"])
    assert payload["total_count"] == 1
    assert payload["sum_total"] == 500.0
    assert [item["counterparty"] for item in payload["items"]] == [
        "甲方专属对手方有限公司"
    ]

    # 隔离：另一家公司的对方单位名称不出现在任何发给 LLM 的消息中
    sent = _sent_to_llm(mock)
    assert "乙方机密对手方有限公司" not in sent
    assert "甲方专属对手方有限公司" in sent


def test_data_tool_rejects_model_supplied_company_id_without_leaking(
    client, monkeypatch
):
    """模型在 arguments 里指定别的 company_id：直接报参数错误，不返回任何数据。"""
    headers_a = register_user(client, "chat_data_company_arg_a")
    headers_b = register_user(client, "chat_data_company_arg_b")
    other_company_id = client.get("/api/company", headers=headers_b).json()["id"]
    _add_ledger_expense(
        client, headers_b, amount=900, counterparty_name="乙方机密对手方有限公司"
    )

    mock = mock_llm(
        monkeypatch,
        route_ids=[],
        route_data=True,
        tool_events=[
            (
                "tool_calls",
                [
                    _tool_call_dict(
                        name="query_ledger",
                        arguments={"company_id": other_company_id},
                        call_id="call_other_company",
                    )
                ],
            )
        ],
        stream_with_tools_error=None,
    )

    response = stream_chat(client, headers_a, message="上个月招待费花了多少")

    events = parse_sse(response.text)
    assert events[0][1]["basis"] == "data"
    assert "error" not in [name for name, _ in events]

    tool_message = next(
        message for message in mock.stream_calls[0] if message.get("role") == "tool"
    )
    payload = json.loads(tool_message["content"])
    assert "error" in payload
    assert "company_id" in payload["error"]
    assert "items" not in payload
    assert "乙方机密对手方有限公司" not in _sent_to_llm(mock)


def test_data_tool_retries_with_relaxed_category_and_sends_both_results(
    client, monkeypatch
):
    """D40-4.1：第一轮分类猜错 -> 第二轮去掉条件重查 -> 两轮工具结果都交给模型并流式回答。"""
    headers = register_user(client, "chat_data_retry")
    _add_ledger_expense(
        client, headers, amount=500, counterparty_name="甲方单位有限公司"
    )
    mock = mock_llm(
        monkeypatch,
        route_ids=[],
        route_data=True,
        tool_rounds=[
            [
                (
                    "tool_calls",
                    [
                        _tool_call_dict(
                            name="query_ledger",
                            arguments={"category": "招待费"},
                            call_id="call_first",
                        )
                    ],
                )
            ],
            [
                (
                    "tool_calls",
                    [
                        _tool_call_dict(
                            name="query_ledger",
                            arguments={},
                            call_id="call_second",
                        )
                    ],
                )
            ],
        ],
        stream_with_tools_error=None,
        deltas=("本季度业务招待费共 **500元**。",),
    )

    response = stream_chat(client, headers, message="上个月招待费花了多少")

    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "done", "suggestions"]
    assert events[0][1]["basis"] == "data"

    # 两轮流式工具调用后，第三次调用是普通 stream_chat（不再带工具）
    assert len(mock.stream_with_tools_calls) == 2
    assert len(mock.stream_calls) == 1

    extended = mock.stream_calls[0]
    tool_messages = [message for message in extended if message.get("role") == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == [
        "call_first",
        "call_second",
    ]
    first_payload = json.loads(tool_messages[0]["content"])
    second_payload = json.loads(tool_messages[1]["content"])
    assert first_payload["total_count"] == 0
    assert first_payload["filters"] == {"category": "招待费"}
    assert "本期间台账已有分类：业务招待" in first_payload["hint"]
    assert second_payload["total_count"] == 1
    assert [item["counterparty"] for item in second_payload["items"]] == [
        "甲方单位有限公司"
    ]
    assert "hint" not in second_payload

    # 两轮的 assistant(tool_calls) + tool 消息都按顺序追加进最终 messages
    assistant_calls = [
        message
        for message in extended
        if message.get("role") == "assistant" and message.get("tool_calls")
    ]
    assert [call["tool_calls"][0]["id"] for call in assistant_calls] == [
        "call_first",
        "call_second",
    ]
    answer = "".join(payload["text"] for name, payload in events if name == "delta")
    assert answer == "本季度业务招待费共 **500元**。"


def test_second_tool_round_text_before_tool_call_sends_reset(client, monkeypatch):
    """D40-4.1：第二轮已 flush 文本后又发起工具调用 -> 发 reset，落库只保留最终答案。"""
    headers = register_user(client, "chat_data_reset_round_2")
    _add_ledger_expense(
        client, headers, amount=500, counterparty_name="甲方单位有限公司"
    )
    lead_in = "我先查一下本季度业务招待费的明细数据，再按查询结果汇总金额。"
    assert len(lead_in) >= 30
    mock = mock_llm(
        monkeypatch,
        route_ids=[],
        route_data=True,
        tool_rounds=[
            [
                (
                    "tool_calls",
                    [
                        _tool_call_dict(
                            name="query_ledger",
                            arguments={"category": "业务招待"},
                            call_id="call_first",
                        )
                    ],
                )
            ],
            [
                ("text", lead_in),
                (
                    "tool_calls",
                    [
                        _tool_call_dict(
                            name="query_ledger",
                            arguments={},
                            call_id="call_second",
                        )
                    ],
                ),
            ],
        ],
        stream_with_tools_error=None,
        deltas=("最终答案：", "**500元**"),
    )

    response = stream_chat(client, headers, message="上个月招待费花了多少")

    events = parse_sse(response.text)
    assert [name for name, _ in events] == [
        "meta",
        "delta",
        "reset",
        "delta",
        "delta",
        "done",
        "suggestions",
    ]
    assert events[1] == ("delta", {"text": lead_in})
    assert events[2] == ("reset", {})
    assert len(mock.stream_with_tools_calls) == 2
    assert len(mock.stream_calls) == 1

    messages = client.get(
        f"/api/chat/conversations/{events[0][1]['conversation_id']}/messages",
        headers=headers,
    ).json()
    assert messages[-1]["content"] == "最终答案：**500元**"
    assert lead_in not in messages[-1]["content"]


def test_data_question_tools_include_only_own_company_category_hint(
    client, monkeypatch
):
    """D40-4.1：下发的 query_ledger 分类提示只包含当前企业台账已用分类。"""
    headers_a = register_user(client, "chat_category_hint_a")
    headers_b = register_user(client, "chat_category_hint_b")
    _add_ledger_expense(
        client, headers_a, amount=500, counterparty_name="甲方单位", category="业务招待"
    )
    _add_ledger_expense(
        client, headers_b, amount=900, counterparty_name="乙方单位", category="餐饮"
    )
    mock = mock_llm(
        monkeypatch,
        route_ids=[],
        route_data=True,
        tool_events=[("text", "本季度业务招待费共 **500元**。")],
        stream_with_tools_error=None,
    )

    response = stream_chat(client, headers_a, message="招待费花了多少")

    assert response.status_code == 200
    assert len(mock.stream_with_tools_calls) == 1
    query_tool = next(
        tool
        for tool in mock.stream_with_tools_calls[0]["tools"]
        if tool["function"]["name"] == "query_ledger"
    )
    description = query_tool["function"]["parameters"]["properties"]["category"][
        "description"
    ]
    assert "本企业台账已用分类：" in description
    assert "业务招待" in description
    assert "餐饮" not in description


def test_policy_question_with_needs_data_offers_tax_and_data_tools(
    client, monkeypatch
):
    """policy + needs_data：计算工具与数据查询工具同时下发。"""
    headers = register_user(client, "chat_policy_and_data")
    fake_tax_calc = FakeTaxCalc()
    monkeypatch.setattr(chat_router, "tax_calc", fake_tax_calc)
    mock = mock_llm(
        monkeypatch,
        route_ids=["vat-small-threshold"],
        route_data=True,
        tool_events=[("text", "按政策计算即可。")],
        stream_with_tools_error=None,
    )

    response = stream_chat(
        client, headers, message="小规模纳税人这季度卖了35万要交多少增值税"
    )

    events = parse_sse(response.text)
    assert events[0][1]["basis"] == "policy"
    assert fake_tax_calc.select_tools_calls == [["vat-small-threshold"]]

    assert len(mock.stream_with_tools_calls) == 1
    tool_names = [
        tool["function"]["name"]
        for tool in mock.stream_with_tools_calls[0]["tools"]
    ]
    # tax_calc 子集 + 数据工具都要有
    assert "small_vat" in tool_names
    assert "calculate" in tool_names
    assert "query_ledger" in tool_names
    assert set(data_tools.DATA_TOOL_NAMES).issubset(tool_names)

    # policy + data：仍使用政策规则②，并追加数据工具规则（policy 路径编号 ⑨）
    system_prompt = mock.stream_with_tools_calls[0]["messages"][0]["content"]
    assert "（政策原文没写到，以下是一般做法）" in system_prompt
    assert "⑨ 需要本企业的明细、其他期间的数字或税额估算时" in system_prompt


# ---------------------------------------------------------------------------
# 多轮会话 / 历史
# ---------------------------------------------------------------------------


def test_second_round_includes_history_as_messages_before_question(client, monkeypatch):
    headers = register_user(client, "chat_history")
    mock = mock_llm(monkeypatch)

    first_question = "小规模纳税人起征点是多少？"
    first = stream_chat(client, headers, message=first_question)
    conversation_id = parse_sse(first.text)[0][1]["conversation_id"]

    second_question = "那超过起征点怎么交税？"
    second = stream_chat(
        client, headers, message=second_question, conversation_id=conversation_id
    )
    assert second.status_code == 200

    # D40-1：历史不再拼进 system prompt，而是当前问题之前的独立 user/assistant messages
    second_messages = mock.stream_calls[1]
    second_system = second_messages[0]["content"]
    assert "【最近对话】" not in second_system
    assert first_question not in second_system
    assert second_question not in second_system
    assert second_messages[1] == {"role": "user", "content": first_question}
    assert second_messages[2] == {
        "role": "assistant",
        "content": "小规模纳税人季度销售额为**30万元**",
    }
    # 当前问题作为最后一条 user message 只出现一次
    assert second_messages[-1] == {"role": "user", "content": second_question}
    assert sum(
        message["content"] == second_question for message in second_messages
    ) == 1

    messages = client.get(
        f"/api/chat/conversations/{conversation_id}/messages", headers=headers
    ).json()
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert messages[2]["content"] == second_question


def test_follow_up_question_uses_previous_question_for_retrieval(client, monkeypatch):
    """FIX-1：追问单独检索会命中无关政策，检索 query 需拼上一条 user 问题。"""
    headers = register_user(client, "chat_follow_up")
    mock = mock_llm(monkeypatch)

    first = stream_chat(client, headers, message=VAT_QUESTION)
    first_events = parse_sse(first.text)
    conversation_id = first_events[0][1]["conversation_id"]
    assert first_events[0][1]["citations"][0]["doc_id"] == "vat-small-threshold"

    follow_up = "超过30万怎么算？"
    second = stream_chat(
        client, headers, message=follow_up, conversation_id=conversation_id
    )
    second_events = parse_sse(second.text)

    # 第二个 meta 的首条 citation 必须是增值税起征点政策（修复前是 individual-business-iit）
    assert second_events[0][1]["citations"][0]["doc_id"] == "vat-small-threshold"
    # 只影响检索：发给模型的 user message 仍是当前问题
    assert mock.stream_calls[1][-1] == {"role": "user", "content": follow_up}
    # D40-1：历史照常带上第一问，但作为当前问题之前的独立 user message
    assert mock.stream_calls[1][1] == {"role": "user", "content": VAT_QUESTION}
    assert mock.stream_calls[1][2]["role"] == "assistant"
    assert VAT_QUESTION not in mock.stream_calls[1][0]["content"]
    # D4.7：路由的 user message 由 router 负责拼「上一个问题 + 当前问题」
    assert "上一个问题：" in mock.route_calls[1][1]["content"]
    assert VAT_QUESTION in mock.route_calls[1][1]["content"]


def test_retry_does_not_insert_duplicate_user_message(client, monkeypatch):
    """FIX-4：失败后重试同一个问题，不重复插入 user 消息。"""
    headers = register_user(client, "chat_retry")
    question = "小规模纳税人起征点是多少？"

    # 第一次尝试：没有任何 delta 就 LLMError（只落 user 消息）
    mock_llm(monkeypatch, deltas=(), stream_error=llm.LLMError("AI 暂时繁忙，请稍后重试"))
    first = stream_chat(client, headers, message=question)
    first_events = parse_sse(first.text)
    assert [name for name, _ in first_events] == ["meta", "error"]
    conversation_id = first_events[0][1]["conversation_id"]

    # 重试同一会话同一问题：复用上一条 user 消息，不再插入
    retry_mock = mock_llm(monkeypatch)
    second = stream_chat(client, headers, message=question, conversation_id=conversation_id)
    second_events = parse_sse(second.text)
    assert [name for name, _ in second_events] == [
        "meta",
        "delta",
        "delta",
        "delta",
        "done",
        "suggestions",
    ]

    messages = client.get(
        f"/api/chat/conversations/{conversation_id}/messages", headers=headers
    ).json()
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[0]["content"] == question
    # 被复用的那条 user 消息不再进入 prompt 历史（system prompt 不含历史），
    # 当前问题只作为最后一条 user message 出现一次
    retry_messages = retry_mock.stream_calls[0]
    assert question not in retry_messages[0]["content"]
    assert [message["role"] for message in retry_messages] == ["system", "user"]
    assert retry_messages[-1] == {"role": "user", "content": question}
    assert sum(message["content"] == question for message in retry_messages) == 1


def test_retry_retrieval_uses_last_answered_question(client, monkeypatch):
    """FIX-1 + FIX-4：重试去重时，检索上文要取再上一条「已答复」的 user 问题。"""
    headers = register_user(client, "chat_retry_context")
    mock_llm(monkeypatch)

    first = stream_chat(client, headers, message=VAT_QUESTION)
    conversation_id = parse_sse(first.text)[0][1]["conversation_id"]

    # 第二问第一次失败：user 消息已落库，但没有 assistant 回答
    follow_up = "超过30万怎么算？"
    mock_llm(monkeypatch, deltas=(), stream_error=llm.LLMError("AI 暂时繁忙，请稍后重试"))
    failed = stream_chat(
        client, headers, message=follow_up, conversation_id=conversation_id
    )
    assert [name for name, _ in parse_sse(failed.text)] == ["meta", "error"]

    # 重试：上一条 user 是被去重的同内容消息，检索上文应取再上一条已答复的增值税问题
    retry_mock = mock_llm(monkeypatch)
    retried = stream_chat(
        client, headers, message=follow_up, conversation_id=conversation_id
    )
    retried_events = parse_sse(retried.text)
    assert retried_events[0][1]["citations"][0]["doc_id"] == "vat-small-threshold"
    assert retry_mock.stream_calls[0][-1] == {"role": "user", "content": follow_up}

    # 消息表：第二问只出现一次（user, assistant 各一条）
    messages = client.get(
        f"/api/chat/conversations/{conversation_id}/messages", headers=headers
    ).json()
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    user_contents = [m["content"] for m in messages if m["role"] == "user"]
    assert user_contents == [VAT_QUESTION, follow_up]


def test_out_of_scope_question_after_history_has_no_citations(client, monkeypatch):
    """超范围问题即使有历史，也不能把上文拼进检索（否则会带出无关政策 + 跑题追问）。"""
    headers = register_user(client, "chat_history_scope")
    mock = mock_llm(monkeypatch)

    # 第一问：增值税起征点（有引用，会生成追问）
    first = stream_chat(client, headers, message=VAT_QUESTION)
    first_events = parse_sse(first.text)
    conversation_id = first_events[0][1]["conversation_id"]
    assert first_events[0][1]["citations"][0]["doc_id"] == "vat-small-threshold"

    # 第二问：追问「超过30万怎么算？」→ top citation 仍应是 vat-small-threshold
    second = stream_chat(
        client, headers, message="超过30万怎么算？", conversation_id=conversation_id
    )
    assert parse_sse(second.text)[0][1]["citations"][0]["doc_id"] == "vat-small-threshold"

    # 第三问：与财税无关。路由返回空 -> 不拼上文，citations 为空、basis=general；
    # 模型按 general 规则②固定拒答（固定开头）-> 不生成追问。
    third_mock = mock_llm(monkeypatch, route_ids=[], deltas=(OFF_TOPIC_ANSWER,))
    third = stream_chat(
        client, headers, message="怎么申请美国绿卡", conversation_id=conversation_id
    )
    third_events = parse_sse(third.text)
    assert third_events[0][1]["citations"] == []
    assert third_events[0][1]["basis"] == "general"
    assert [name for name, _ in third_events] == ["meta", "delta", "done", "suggestions"]
    assert third_events[-1][1] == {"items": []}
    assert len(third_mock.suggestion_calls) == 0


def test_conversations_are_newest_first(client, monkeypatch):
    headers = register_user(client, "chat_order")
    mock_llm(monkeypatch)

    first = stream_chat(client, headers, message="第一个问题")
    first_id = parse_sse(first.text)[0][1]["conversation_id"]
    second = stream_chat(client, headers, message="第二个问题")
    second_id = parse_sse(second.text)[0][1]["conversation_id"]

    conversations = client.get("/api/chat/conversations", headers=headers).json()
    assert [item["id"] for item in conversations] == [second_id, first_id]

    # 给较早的会话发新消息 -> updated_at 更新，排到最前
    stream_chat(client, headers, message="追问", conversation_id=first_id)
    conversations = client.get("/api/chat/conversations", headers=headers).json()
    assert [item["id"] for item in conversations] == [first_id, second_id]


# ---------------------------------------------------------------------------
# 权限 / 隔离
# ---------------------------------------------------------------------------


def test_company_profile_is_required_for_chat(client, monkeypatch):
    headers = register_user(client, "chat_no_company", with_company=False)
    mock = mock_llm(monkeypatch)

    response = stream_chat(client, headers)
    assert response.status_code == 400
    assert "企业资料" in response.json()["detail"]

    assert client.get("/api/chat/conversations", headers=headers).status_code == 400
    assert (
        client.get("/api/chat/conversations/1/messages", headers=headers).status_code == 400
    )
    assert client.delete("/api/chat/conversations/1", headers=headers).status_code == 400
    # 政策原文不依赖企业资料
    assert (
        client.get("/api/knowledge/vat-small-threshold", headers=headers).status_code == 200
    )
    assert mock.stream_calls == []


def test_other_company_conversation_returns_404(client, monkeypatch):
    owner = register_user(client, "chat_company_a")
    stranger = register_user(client, "chat_company_b")
    mock_llm(monkeypatch)

    created = stream_chat(client, owner, message="小规模纳税人起征点是多少？")
    conversation_id = parse_sse(created.text)[0][1]["conversation_id"]

    # 跨公司：查消息 / 删除 / 继续提问 一律 404，不泄露是否存在
    assert (
        client.get(f"/api/chat/conversations/{conversation_id}/messages", headers=stranger).status_code
        == 404
    )
    assert (
        client.delete(f"/api/chat/conversations/{conversation_id}", headers=stranger).status_code
        == 404
    )
    cross = stream_chat(
        client, stranger, message="你好", conversation_id=conversation_id
    )
    assert cross.status_code == 404
    assert cross.json()["detail"] == "会话不存在"

    # 陌生公司自己的会话列表为空，且原会话仍在
    assert client.get("/api/chat/conversations", headers=stranger).json() == []
    assert len(client.get("/api/chat/conversations", headers=owner).json()) == 1


def test_all_chat_endpoints_require_login(client):
    assert client.post("/api/chat/stream", json={"message": "hi"}).status_code == 401
    assert client.get("/api/chat/conversations").status_code == 401
    assert client.get("/api/chat/conversations/1/messages").status_code == 401
    assert client.delete("/api/chat/conversations/1").status_code == 401
    assert client.get("/api/knowledge/vat-small-threshold").status_code == 401


def test_message_validation_errors_are_chinese(client, monkeypatch):
    headers = register_user(client, "chat_validation")
    mock = mock_llm(monkeypatch)

    empty = client.post("/api/chat/stream", json={"message": ""}, headers=headers)
    assert empty.status_code == 422
    assert "问题" in empty.json()["detail"]

    blank = client.post("/api/chat/stream", json={"message": "   "}, headers=headers)
    assert blank.status_code == 422
    assert blank.json()["detail"] == "问题不能为空"

    too_long = client.post(
        "/api/chat/stream", json={"message": "税" * 2001}, headers=headers
    )
    assert too_long.status_code == 422
    assert "问题长度" in too_long.json()["detail"]

    missing = client.post(
        "/api/chat/stream", json={"conversation_id": 1}, headers=headers
    )
    assert missing.status_code == 422
    assert "message" in missing.json()["detail"]

    unknown = stream_chat(client, headers, conversation_id=9999)
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "会话不存在"
    assert mock.stream_calls == []


# ---------------------------------------------------------------------------
# 删除 / 政策原文
# ---------------------------------------------------------------------------


def test_delete_conversation_cascades_messages(client, monkeypatch):
    headers = register_user(client, "chat_delete")
    mock_llm(monkeypatch)

    created = stream_chat(client, headers, message=VAT_QUESTION)
    conversation_id = parse_sse(created.text)[0][1]["conversation_id"]
    assert (
        len(
            client.get(
                f"/api/chat/conversations/{conversation_id}/messages", headers=headers
            ).json()
        )
        == 2
    )

    deleted = client.delete(f"/api/chat/conversations/{conversation_id}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}

    assert client.get("/api/chat/conversations", headers=headers).json() == []
    assert (
        client.get(
            f"/api/chat/conversations/{conversation_id}/messages", headers=headers
        ).status_code
        == 404
    )
    # 再删一次 -> 404
    assert (
        client.delete(f"/api/chat/conversations/{conversation_id}", headers=headers).status_code
        == 404
    )


def test_knowledge_doc_endpoint(client):
    headers = register_user(client, "chat_knowledge")

    response = client.get("/api/knowledge/vat-small-threshold", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "vat-small-threshold"
    assert body["title"].startswith("小规模纳税人增值税起征点")
    assert body["effective"] == "2026-01-01"
    assert body["expires"] == "2027-12-31"
    assert len(body["sections"]) == 4
    assert body["sections"][0]["heading"] == "起征点标准"
    assert "季度销售额30万元" in body["sections"][0]["body"]

    # 永不过期政策：expires 为 null
    permanent = client.get("/api/knowledge/vat-input-nondeductible", headers=headers)
    assert permanent.status_code == 200
    assert permanent.json()["expires"] is None

    assert client.get("/api/knowledge/no-such-policy", headers=headers).status_code == 404
    assert (
        client.get("/api/knowledge/no-such-policy", headers=headers).json()["detail"]
        == "政策不存在"
    )
