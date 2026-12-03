"""LLM 封装测试：全部 mock 客户端，绝不发起真实网络请求。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from types import SimpleNamespace

import pytest
from PIL import Image

from app.config import settings
from app.services import llm


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


def make_completion(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def make_chunk(content: str | None) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])


class FakeStream:
    """可迭代对象列表；列表中的 Exception 会在迭代时抛出。"""

    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        async def generator():
            for item in self._items:
                if isinstance(item, Exception):
                    raise item
                yield item

        return generator()


class FakeCompletions:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        # 最后一项会被重复使用（用于连续失败场景）
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, outcomes):
        self.completions = FakeCompletions(outcomes)
        self.chat = SimpleNamespace(completions=self.completions)


def use_fake_client(monkeypatch, *outcomes) -> FakeClient:
    client = FakeClient(outcomes)
    monkeypatch.setattr(llm, "_client", client)
    monkeypatch.setattr(llm, "RETRY_DELAY_SECONDS", 0)
    return client


def make_timeout_error() -> Exception:
    from openai import APITimeoutError

    return APITimeoutError(request=object())


def make_status_error(status_code: int) -> Exception:
    from unittest.mock import MagicMock

    if status_code == 429:
        from openai import RateLimitError

        response = MagicMock()
        response.status_code = 429
        response.headers = {}
        response.request = object()
        return RateLimitError("rate limited", response=response, body=None)
    from openai import APIStatusError

    response = MagicMock()
    response.status_code = status_code
    response.headers = {}
    response.request = object()
    return APIStatusError("server error", response=response, body=None)


def collect_stream(messages) -> list[str]:
    async def collect() -> list[str]:
        return [part async for part in llm.stream_chat(messages)]

    return asyncio.run(collect())


MESSAGES = [{"role": "user", "content": "小规模纳税人增值税征收率是多少？"}]


# ---------------------------------------------------------------------------
# chat / thinking 开关
# ---------------------------------------------------------------------------


def test_chat_passes_enable_thinking_false_by_default(monkeypatch):
    client = use_fake_client(monkeypatch, make_completion("1%"))
    result = asyncio.run(llm.chat(MESSAGES, timeout=5))

    assert result == "1%"
    assert len(client.completions.calls) == 1
    call = client.completions.calls[0]
    assert call["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert call["model"] == settings.qwen_model
    assert call["messages"] == MESSAGES
    assert "stream" not in call
    assert "stream_options" not in call
    assert "response_format" not in call


def test_chat_can_enable_thinking(monkeypatch):
    client = use_fake_client(monkeypatch, make_completion("好的"))
    asyncio.run(llm.chat(MESSAGES, thinking=True))

    call = client.completions.calls[0]
    assert call["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}


def test_chat_timeout_retries_once_then_raises_llm_error(monkeypatch):
    client = use_fake_client(monkeypatch, make_timeout_error(), make_timeout_error())

    with pytest.raises(llm.LLMError) as excinfo:
        asyncio.run(llm.chat(MESSAGES))

    assert len(client.completions.calls) == 2  # 原始 1 次 + 重试 1 次
    assert "AI 暂时繁忙" in str(excinfo.value)
    # 重试也必须带 thinking=False
    for call in client.completions.calls:
        assert call["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False


def test_chat_timeout_then_success(monkeypatch):
    client = use_fake_client(monkeypatch, make_timeout_error(), make_completion("重试成功"))

    result = asyncio.run(llm.chat(MESSAGES))

    assert result == "重试成功"
    assert len(client.completions.calls) == 2


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_chat_retries_once_on_rate_limit_and_5xx(monkeypatch, status_code):
    client = use_fake_client(
        monkeypatch,
        make_status_error(status_code),
        make_completion("重试成功"),
    )

    result = asyncio.run(llm.chat(MESSAGES))

    assert result == "重试成功"
    # 429 / 5xx 最多重试一次：总共 2 次调用
    assert len(client.completions.calls) == 2
    # 重试请求仍必须携带 thinking=False
    for call in client.completions.calls:
        assert call["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False


def test_chat_non_retryable_error_becomes_llm_error(monkeypatch):
    client = use_fake_client(monkeypatch, ValueError("boom"))

    with pytest.raises(llm.LLMError):
        asyncio.run(llm.chat(MESSAGES))

    assert len(client.completions.calls) == 1


def test_chat_retry_false_single_attempt_and_timeout_type(monkeypatch):
    """ALGO-4：实时建议用单次尝试，超时要能被识别（不重试、不变成通用错误）。"""
    client = use_fake_client(monkeypatch, make_timeout_error(), make_completion("ok"))

    with pytest.raises(llm.LLMTimeoutError):
        asyncio.run(llm.chat(MESSAGES, retry=False))

    assert len(client.completions.calls) == 1


# ---------------------------------------------------------------------------
# chat_json
# ---------------------------------------------------------------------------


def test_chat_json_parses_fenced_json(monkeypatch):
    fenced = '```json\n{"answer": "1%", "confidence": 0.9}\n```'
    client = use_fake_client(monkeypatch, make_completion(fenced))

    result = asyncio.run(llm.chat_json(MESSAGES))

    assert result == {"answer": "1%", "confidence": 0.9}
    call = client.completions.calls[0]
    assert call["response_format"] == {"type": "json_object"}
    assert call["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False
    # 默认不限制 max_tokens
    assert "max_tokens" not in call


def test_chat_json_retries_once_after_invalid_json(monkeypatch):
    client = use_fake_client(
        monkeypatch,
        make_completion("这不是 JSON"),
        make_completion('{"ok": true}'),
    )

    result = asyncio.run(llm.chat_json(MESSAGES))

    assert result == {"ok": True}
    assert len(client.completions.calls) == 2


def test_chat_json_raises_llm_error_after_two_failures(monkeypatch):
    client = use_fake_client(monkeypatch, make_completion("坏"), make_completion("还是坏"))

    with pytest.raises(llm.LLMError) as excinfo:
        asyncio.run(llm.chat_json(MESSAGES))

    assert len(client.completions.calls) == 2
    assert "格式" in str(excinfo.value)


def test_chat_json_passes_max_tokens(monkeypatch):
    client = use_fake_client(
        monkeypatch, make_completion('{"ids": ["vat-small-threshold"]}')
    )

    result = asyncio.run(llm.chat_json(MESSAGES, max_tokens=64))

    assert result == {"ids": ["vat-small-threshold"]}
    assert client.completions.calls[0]["max_tokens"] == 64


def test_chat_json_passes_max_tokens_on_retry(monkeypatch):
    client = use_fake_client(
        monkeypatch,
        make_completion("这不是 JSON"),
        make_completion('{"ids": []}'),
    )

    result = asyncio.run(llm.chat_json(MESSAGES, max_tokens=64))

    assert result == {"ids": []}
    assert len(client.completions.calls) == 2
    # JSON 解析失败后的重试路径也要透传 max_tokens
    assert all(call["max_tokens"] == 64 for call in client.completions.calls)


def test_chat_json_model_override_is_forwarded_and_logged(monkeypatch, caplog):
    """D32-4：夜间复核用 REVIEW_MODEL 覆盖模型名，日志记录实际使用的模型。"""
    client = use_fake_client(monkeypatch, make_completion('{"issues": []}'))

    caplog.set_level(logging.INFO)
    result = asyncio.run(
        llm.chat_json(MESSAGES, model="deepseek-review-test", timeout=60)
    )

    assert result == {"issues": []}
    call = client.completions.calls[0]
    assert call["model"] == "deepseek-review-test"
    assert call["timeout"] == 60
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "model=deepseek-review-test" in logged
    # 默认路径不受影响：没有传 model 时仍用 QWEN_MODEL
    use_fake_client(monkeypatch, make_completion('{"issues": []}'))
    asyncio.run(llm.chat_json(MESSAGES))
    assert llm.get_client().completions.calls[0]["model"] == settings.qwen_model


# ---------------------------------------------------------------------------
# stream_chat
# ---------------------------------------------------------------------------


def test_stream_chat_yields_only_non_empty_content(monkeypatch):
    stream = FakeStream(
        [make_chunk(None), make_chunk("你"), make_chunk(""), make_chunk("好"), make_chunk(None)]
    )
    client = use_fake_client(monkeypatch, stream)

    parts = collect_stream(MESSAGES)

    assert parts == ["你", "好"]
    call = client.completions.calls[0]
    assert call["stream"] is True
    # FIX-6：流式请求必须要求端点返回 usage
    assert call["stream_options"] == {"include_usage": True}
    assert call["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}


def test_stream_chat_handles_final_usage_only_chunk(monkeypatch):
    """include_usage 后最后一个 chunk 的 usage 非空、choices 为空，不应产出文本也不应报错。"""

    def make_usage_chunk() -> SimpleNamespace:
        return SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    stream = FakeStream([make_chunk("你"), make_chunk("好"), make_usage_chunk()])
    client = use_fake_client(monkeypatch, stream)

    parts = collect_stream(MESSAGES)

    assert parts == ["你", "好"]
    assert client.completions.calls[0]["stream_options"] == {"include_usage": True}


def test_stream_chat_retries_before_first_content(monkeypatch):
    client = use_fake_client(monkeypatch, make_timeout_error(), FakeStream([make_chunk("你好")]))

    parts = collect_stream(MESSAGES)

    assert parts == ["你好"]
    assert len(client.completions.calls) == 2


def test_stream_chat_does_not_retry_after_yielding(monkeypatch):
    client = use_fake_client(monkeypatch, FakeStream([make_chunk("你"), make_timeout_error()]))

    with pytest.raises(llm.LLMError):
        collect_stream(MESSAGES)

    assert len(client.completions.calls) == 1


# ---------------------------------------------------------------------------
# image_part
# ---------------------------------------------------------------------------


def test_image_part_compresses_to_jpeg_data_url():
    image = Image.new("RGB", (2400, 1200), color=(200, 30, 30))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    data = buffer.getvalue()

    part = llm.image_part(data)

    assert part["type"] == "image_url"
    url = part["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.mode == "RGB"
        assert max(decoded.size) <= 1600
        # 等比缩放：长边 1600，短边 800
        assert decoded.size == (1600, 800)


def test_image_part_keeps_small_image_size():
    image = Image.new("RGB", (320, 200), color=(10, 120, 220))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")

    part = llm.image_part(buffer.getvalue())

    raw = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as decoded:
        assert decoded.size == (320, 200)


# ---------------------------------------------------------------------------
# stream_with_tools（D4.9 流式工具轮）/ max_tokens（D4.8 FIX-4）
# ---------------------------------------------------------------------------


def make_delta(content=None, tool_calls=None) -> SimpleNamespace:
    """构造带 content / tool_calls 的流式 delta chunk。"""
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=content, tool_calls=tool_calls)
            )
        ]
    )


def make_tool_call_delta(index=0, call_id=None, name=None, arguments=None) -> SimpleNamespace:
    """构造 delta.tool_calls 的一个分片（id/name 通常首片、arguments 为碎片）。"""
    return SimpleNamespace(
        index=index,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "business_income_tax",
            "description": "个体工商户经营所得税",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


def collect_tool_events(tools=None):
    async def collect():
        return [event async for event in llm.stream_with_tools(MESSAGES, tools or TOOLS)]

    return asyncio.run(collect())


def test_stream_with_tools_yields_text_and_passes_tools(monkeypatch):
    client = use_fake_client(
        monkeypatch, FakeStream([make_chunk("你好"), make_chunk("世界")])
    )

    events = collect_tool_events()

    assert events == [("text", "你好"), ("text", "世界")]
    call = client.completions.calls[0]
    assert call["model"] == settings.qwen_model
    assert call["messages"] == MESSAGES
    assert call["tools"] == TOOLS
    assert call["tool_choice"] == "auto"
    assert call["stream"] is True
    assert call["stream_options"] == {"include_usage": True}
    assert call["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert "max_tokens" not in call


def test_stream_with_tools_assembles_fragmented_tool_call(monkeypatch):
    """tool call 跨 chunk：name 在首片，arguments 3 片按顺序拼接。"""
    chunks = [
        make_delta(
            tool_calls=[
                make_tool_call_delta(0, "call_1", "business_income_tax", '{"tax')
            ]
        ),
        make_delta(tool_calls=[make_tool_call_delta(0, None, None, 'able_income"')]),
        make_delta(tool_calls=[make_tool_call_delta(0, None, None, ": 500000}")]),
    ]
    use_fake_client(monkeypatch, FakeStream(chunks))

    events = collect_tool_events()

    assert events == [
        (
            "tool_calls",
            [
                {
                    "id": "call_1",
                    "name": "business_income_tax",
                    "arguments": '{"taxable_income": 500000}',
                }
            ],
        )
    ]


def test_stream_with_tools_assembles_two_calls_by_index(monkeypatch):
    """两个不同 index 的 tool call 分开组装，结果按 index 排序。"""
    chunks = [
        make_delta(
            tool_calls=[
                make_tool_call_delta(1, "call_b", "small_vat", '{"sales": 350000'),
                make_tool_call_delta(0, "call_a", "business_income_tax", '{"taxable'),
            ]
        ),
        make_delta(
            tool_calls=[
                make_tool_call_delta(0, None, None, '_income": 500000}'),
                make_tool_call_delta(1, None, None, ', "period": "quarter"}'),
            ]
        ),
    ]
    use_fake_client(monkeypatch, FakeStream(chunks))

    events = collect_tool_events()

    assert len(events) == 1
    assert events[0][0] == "tool_calls"
    assert events[0][1] == [
        {
            "id": "call_a",
            "name": "business_income_tax",
            "arguments": '{"taxable_income": 500000}',
        },
        {
            "id": "call_b",
            "name": "small_vat",
            "arguments": '{"sales": 350000, "period": "quarter"}',
        },
    ]


def test_stream_with_tools_keeps_invalid_arguments_raw(monkeypatch):
    """arguments 不是合法 JSON：不在这里崩，原样返回交给工具执行层处理。"""
    chunks = [
        make_delta(
            tool_calls=[
                make_tool_call_delta(0, "call_1", "business_income_tax", "{not-json")
            ]
        )
    ]
    use_fake_client(monkeypatch, FakeStream(chunks))

    events = collect_tool_events()

    assert events == [
        (
            "tool_calls",
            [
                {
                    "id": "call_1",
                    "name": "business_income_tax",
                    "arguments": "{not-json",
                }
            ],
        )
    ]


def test_stream_with_tools_text_then_tool_calls(monkeypatch):
    """先流式文本、再 tool_calls：text 事件先到，tool_calls 只在结束时发一次。"""
    chunks = [
        make_chunk("我先算一下"),
        make_delta(
            tool_calls=[make_tool_call_delta(0, "call_1", "small_vat", '{"sales": 1}')]
        ),
    ]
    use_fake_client(monkeypatch, FakeStream(chunks))

    events = collect_tool_events()

    assert events[0] == ("text", "我先算一下")
    assert events[1][0] == "tool_calls"


def test_stream_with_tools_retries_before_first_event(monkeypatch):
    client = use_fake_client(
        monkeypatch, make_timeout_error(), FakeStream([make_chunk("你好")])
    )

    events = collect_tool_events()

    assert events == [("text", "你好")]
    assert len(client.completions.calls) == 2


def test_stream_with_tools_does_not_retry_after_yielding(monkeypatch):
    client = use_fake_client(
        monkeypatch, FakeStream([make_chunk("你"), make_timeout_error()])
    )

    with pytest.raises(llm.LLMError):
        collect_tool_events()

    assert len(client.completions.calls) == 1


def test_chat_passes_max_tokens(monkeypatch):
    client = use_fake_client(monkeypatch, make_completion("ok"))

    asyncio.run(llm.chat(MESSAGES, max_tokens=400))

    assert client.completions.calls[0]["max_tokens"] == 400


def test_chat_omits_max_tokens_by_default(monkeypatch):
    client = use_fake_client(monkeypatch, make_completion("ok"))

    asyncio.run(llm.chat(MESSAGES))

    assert "max_tokens" not in client.completions.calls[0]


def test_stream_chat_passes_max_tokens(monkeypatch):
    client = use_fake_client(
        monkeypatch, FakeStream([make_chunk("你"), make_chunk("好")])
    )

    async def collect():
        return [part async for part in llm.stream_chat(MESSAGES, max_tokens=400)]

    parts = asyncio.run(collect())

    assert parts == ["你", "好"]
    assert client.completions.calls[0]["max_tokens"] == 400
