"""Qwen（OpenAI 兼容接口）调用的唯一入口。

核心约定（来自 D1 探测结论）：
- 每次请求都必须显式传
  extra_body={"chat_template_kwargs": {"enable_thinking": thinking}}，
  否则模型默认开启 thinking，首 token 会等待 5-16 秒。
- 客户端为模块级 AsyncOpenAI 单例，max_retries=0（重试策略由本模块控制）。
- 可重试异常：APITimeoutError、RateLimitError(429)、5xx；最多重试一次，等待 1 秒。
  其余异常直接转 LLMError。
- 日志记录 model / 延迟 / token usage；绝不记录 api_key，prompt 只保留前 100 个字符。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
from typing import Any, AsyncIterator, Sequence

from openai import (
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    PermissionDeniedError,
    RateLimitError,
)
from PIL import Image, ImageOps

from app.config import settings

logger = logging.getLogger(__name__)

# 重试等待时长（秒）；测试中会被 monkeypatch 成 0 以避免真实等待
RETRY_DELAY_SECONDS = 1.0
_PROMPT_LOG_LIMIT = 100  # 日志中 prompt 最大展示字符数

_BUSY_MESSAGE = "AI 暂时繁忙，请稍后重试"
_AUTH_MESSAGE = "AI 服务鉴权失败，请联系管理员检查 API Key 配置"
_CONFIG_MESSAGE = "AI 服务尚未配置，请联系管理员检查 QWEN_BASE_URL / QWEN_API_KEY / QWEN_MODEL"
_JSON_MESSAGE = "AI 返回的数据格式异常，请稍后重试"

_FENCE_PATTERN = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

_client: AsyncOpenAI | None = None


class LLMError(Exception):
    """LLM 调用异常，message 为可直接展示给用户的中文提示。"""

    def __init__(self, message: str = _BUSY_MESSAGE) -> None:
        super().__init__(message)
        self.message = message


class LLMTimeoutError(LLMError):
    """调用超时（实时科目建议据此区分降级原因）。"""


def get_client() -> AsyncOpenAI:
    """返回模块级 AsyncOpenAI 单例（首次调用时创建，max_retries=0）。"""
    global _client
    if _client is None:
        if not settings.qwen_base_url or not settings.qwen_api_key or not settings.qwen_model:
            raise LLMError(_CONFIG_MESSAGE)
        _client = AsyncOpenAI(
            base_url=settings.qwen_base_url,
            api_key=settings.qwen_api_key,
            max_retries=0,
        )
    return _client


def reset_client() -> None:
    """销毁单例（主要供测试使用）。"""
    global _client
    _client = None


def _is_retryable(exc: Exception) -> bool:
    """超时 / 429 / 5xx 可重试。"""
    if isinstance(exc, (APITimeoutError, RateLimitError)):
        return True
    if isinstance(exc, APIStatusError):
        status_code = getattr(exc, "status_code", None)
        return isinstance(status_code, int) and 500 <= status_code < 600
    return False


def _friendly_message(exc: Exception) -> str:
    """把底层异常映射成用户可读的中文提示。"""
    if isinstance(exc, (AuthenticationError, PermissionDeniedError)):
        return _AUTH_MESSAGE
    return _BUSY_MESSAGE


def _prompt_preview(messages: Sequence[dict[str, Any]]) -> str:
    """日志用 prompt 摘要：只保留前 100 个字符。"""
    try:
        text = " | ".join(str(message.get("content", "")) for message in messages)
    except Exception:  # pragma: no cover - 防御性兜底
        text = ""
    return text[:_PROMPT_LOG_LIMIT]


def _usage_text(response: Any) -> str:
    usage = getattr(response, "usage", None)
    if usage is None:
        return "n/a"
    try:
        return (
            f"prompt={usage.prompt_tokens},completion={usage.completion_tokens},"
            f"total={usage.total_tokens}"
        )
    except AttributeError:  # pragma: no cover - usage 结构异常时不影响主流程
        return "n/a"


def _request_kwargs(
    messages: Sequence[dict[str, Any]],
    *,
    thinking: bool,
    temperature: float,
    timeout: float,
    model: str | None = None,
) -> dict[str, Any]:
    """构造请求参数；thinking 开关必须通过 chat_template_kwargs 传递。

    model 为空时用 settings.qwen_model；D32-4 夜间复核用 DeepSeek 模型名覆盖。
    """
    return {
        "model": model or settings.qwen_model,
        "messages": list(messages),
        "temperature": temperature,
        "timeout": timeout,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": thinking}},
    }


async def _create_completion(
    *,
    log_prompt: bool = True,
    retry: bool = True,
    model: str | None = None,
    **kwargs: Any,
) -> Any:
    """调用非流式接口；默认对可重试异常最多重试一次。

    - retry=False：单次尝试（实时科目建议用，避免最坏延迟翻倍）；
    - log_prompt=False：日志里不出现 prompt 原文（避免记录摘要/对方单位）；
    - model：覆盖请求里的模型名（默认 settings.qwen_model），日志记录实际使用的模型。
    """
    if model is not None:
        kwargs["model"] = model
    used_model = str(kwargs.get("model") or settings.qwen_model)
    preview = _prompt_preview(kwargs.get("messages", [])) if log_prompt else "<hidden>"
    attempts = (1, 2) if retry else (1,)
    for attempt in attempts:
        started = time.perf_counter()
        try:
            response = await get_client().chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 统一转换成 LLMError
            elapsed = time.perf_counter() - started
            if retry and _is_retryable(exc) and attempt == 1:
                logger.warning(
                    "LLM 调用可重试异常 model=%s attempt=%s latency=%.2fs error=%s prompt=%r",
                    used_model,
                    attempt,
                    elapsed,
                    type(exc).__name__,
                    preview,
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                continue
            logger.error(
                "LLM 调用失败 model=%s attempt=%s latency=%.2fs error=%s prompt=%r",
                used_model,
                attempt,
                elapsed,
                type(exc).__name__,
                preview,
            )
            if isinstance(exc, APITimeoutError):
                raise LLMTimeoutError(_BUSY_MESSAGE) from exc
            raise LLMError(_friendly_message(exc)) from exc
        elapsed = time.perf_counter() - started
        logger.info(
            "LLM 调用成功 model=%s latency=%.2fs usage=%s prompt=%r",
            used_model,
            elapsed,
            _usage_text(response),
            preview,
        )
        return response
    raise LLMError(_BUSY_MESSAGE)  # pragma: no cover - for 循环内已覆盖


async def chat(
    messages: Sequence[dict[str, Any]],
    *,
    thinking: bool = False,
    json_mode: bool = False,
    temperature: float = 0.3,
    timeout: float = 30,
    max_tokens: int | None = None,
    log_prompt: bool = True,
    retry: bool = True,
    model: str | None = None,
) -> str:
    """非流式对话，返回模型输出的纯文本（去掉首尾空白）。

    max_tokens 可选：general 一般性说明等场景用来限制回答长度。
    log_prompt=False / retry=False 供实时科目建议等隐私、低延迟场景使用。
    model 可选：覆盖 settings.qwen_model（D32-4 夜间复核用 DeepSeek）。
    """
    kwargs = _request_kwargs(
        messages,
        thinking=thinking,
        temperature=temperature,
        timeout=timeout,
        model=model,
    )
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    response = await _create_completion(
        log_prompt=log_prompt, retry=retry, **kwargs
    )
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise LLMError(_BUSY_MESSAGE)
    content = getattr(choices[0].message, "content", None) or ""
    return content.strip()


async def stream_chat(
    messages: Sequence[dict[str, Any]],
    *,
    thinking: bool = False,
    temperature: float = 0.3,
    timeout: float = 60,
    max_tokens: int | None = None,
) -> AsyncIterator[str]:
    """流式对话：只产出非空文本片段。

    只有在「尚未 yield 任何内容」前发生可重试异常才会重试一次；
    已经开始输出后出错直接抛 LLMError，避免前端收到重复内容。
    max_tokens 可选：general 一般性说明等场景用来限制回答长度。
    """
    kwargs = _request_kwargs(
        messages, thinking=thinking, temperature=temperature, timeout=timeout
    )
    kwargs["stream"] = True
    # FIX-6：要求端点返回 usage —— 最后一个 chunk 带 usage 且 choices 为空
    kwargs["stream_options"] = {"include_usage": True}
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    preview = _prompt_preview(messages)

    for attempt in (1, 2):
        started = time.perf_counter()
        yielded = False
        usage_text = "n/a"
        try:
            stream = await get_client().chat.completions.create(**kwargs)
            async for chunk in stream:
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    usage_text = _usage_text(chunk)
                choices = getattr(chunk, "choices", None) or []
                delta = choices[0].delta if choices else None
                text = (getattr(delta, "content", None) or "") if delta is not None else ""
                if text:
                    yielded = True
                    yield text
        except Exception as exc:  # noqa: BLE001 - 统一转换成 LLMError
            elapsed = time.perf_counter() - started
            if _is_retryable(exc) and not yielded and attempt == 1:
                logger.warning(
                    "LLM 流式调用可重试异常 model=%s attempt=%s latency=%.2fs error=%s prompt=%r",
                    settings.qwen_model,
                    attempt,
                    elapsed,
                    type(exc).__name__,
                    preview,
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                continue
            logger.error(
                "LLM 流式调用失败 model=%s attempt=%s latency=%.2fs error=%s yielded=%s prompt=%r",
                settings.qwen_model,
                attempt,
                elapsed,
                type(exc).__name__,
                yielded,
                preview,
            )
            raise LLMError(_friendly_message(exc)) from exc
        elapsed = time.perf_counter() - started
        logger.info(
            "LLM 流式调用完成 model=%s latency=%.2fs usage=%s prompt=%r",
            settings.qwen_model,
            elapsed,
            usage_text,
            preview,
        )
        return
    raise LLMError(_BUSY_MESSAGE)  # pragma: no cover


async def stream_with_tools(
    messages: Sequence[dict[str, Any]],
    tools: Sequence[dict[str, Any]],
    *,
    thinking: bool = False,
    temperature: float = 0.3,
    timeout: float = 60,
) -> AsyncIterator[tuple[str, Any]]:
    """带 tools 的流式调用：产出 ("text", str) 与 ("tool_calls", list[dict]) 两种事件。

    - 文本片段边到边发；tool_calls 只在流结束时组装好发一次；
    - tool call 分片按 delta.tool_calls[i].index 分组：id / function.name 通常在第一片，
      function.arguments 是字符串碎片，需要按到达顺序拼接；
    - arguments 不是合法 JSON 时也原样返回（交给调用方的工具执行层返回错误），这里不崩；
    - 重试规则同 stream_chat：只有尚未 yield 任何事件前、可重试异常才重试一次。
    """
    kwargs = _request_kwargs(
        messages, thinking=thinking, temperature=temperature, timeout=timeout
    )
    kwargs["stream"] = True
    # 与 stream_chat 一致：要求端点返回 usage（最后一个 chunk 带 usage 且 choices 为空）
    kwargs["stream_options"] = {"include_usage": True}
    kwargs["tools"] = list(tools)
    kwargs["tool_choice"] = "auto"
    preview = _prompt_preview(messages)

    for attempt in (1, 2):
        started = time.perf_counter()
        yielded = False
        usage_text = "n/a"
        # index -> {"id", "name", "arguments"}；每次重试都重新组装
        pending: dict[int, dict[str, str]] = {}
        try:
            stream = await get_client().chat.completions.create(**kwargs)
            async for chunk in stream:
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    usage_text = _usage_text(chunk)
                choices = getattr(chunk, "choices", None) or []
                delta = choices[0].delta if choices else None
                if delta is None:
                    continue

                text = getattr(delta, "content", None) or ""
                if text:
                    yielded = True
                    yield ("text", text)

                for tool_call_delta in getattr(delta, "tool_calls", None) or []:
                    index = getattr(tool_call_delta, "index", 0)
                    if not isinstance(index, int):
                        index = 0
                    entry = pending.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    call_id = getattr(tool_call_delta, "id", None)
                    if call_id:
                        entry["id"] = entry["id"] or call_id
                    function = getattr(tool_call_delta, "function", None)
                    if function is not None:
                        name_part = getattr(function, "name", None) or ""
                        arguments_part = getattr(function, "arguments", None) or ""
                        if name_part:
                            entry["name"] += name_part
                        if arguments_part:
                            entry["arguments"] += arguments_part
        except Exception as exc:  # noqa: BLE001 - 统一转换成 LLMError
            elapsed = time.perf_counter() - started
            if _is_retryable(exc) and not yielded and attempt == 1:
                logger.warning(
                    "LLM 工具轮流式调用可重试异常 model=%s attempt=%s latency=%.2fs error=%s prompt=%r",
                    settings.qwen_model,
                    attempt,
                    elapsed,
                    type(exc).__name__,
                    preview,
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                continue
            logger.error(
                "LLM 工具轮流式调用失败 model=%s attempt=%s latency=%.2fs error=%s yielded=%s prompt=%r",
                settings.qwen_model,
                attempt,
                elapsed,
                type(exc).__name__,
                yielded,
                preview,
            )
            raise LLMError(_friendly_message(exc)) from exc

        elapsed = time.perf_counter() - started
        logger.info(
            "LLM 工具轮流式调用完成 model=%s latency=%.2fs usage=%s prompt=%r",
            settings.qwen_model,
            elapsed,
            usage_text,
            preview,
        )
        if pending:
            assembled: list[dict[str, str]] = []
            for index in sorted(pending):
                entry = pending[index]
                raw_arguments = entry["arguments"] or "{}"
                try:
                    json.loads(raw_arguments)
                except (json.JSONDecodeError, TypeError):
                    # 非法参数不在这里崩：原样交给 _execute_single_tool 返回错误给模型
                    logger.warning(
                        "工具调用参数不是合法 JSON tool=%s（原样交给调用方处理）",
                        entry["name"],
                    )
                assembled.append(
                    {
                        "id": entry["id"],
                        "name": entry["name"],
                        "arguments": raw_arguments,
                    }
                )
            yield ("tool_calls", assembled)
        return
    raise LLMError(_BUSY_MESSAGE)  # pragma: no cover


def _strip_code_fence(text: str) -> str:
    """删除 markdown 代码块围栏（```json ... ```）。"""
    match = _FENCE_PATTERN.search(text)
    return (match.group(1) if match else text).strip()


def _parse_json_object(text: str) -> dict[str, Any]:
    """把模型文本解析成 JSON 对象；不合法时抛 ValueError/JSONDecodeError。"""
    data = json.loads(_strip_code_fence(text))
    if not isinstance(data, dict):
        raise ValueError("JSON 顶层不是对象")
    return data


async def chat_json(
    messages: Sequence[dict[str, Any]],
    *,
    thinking: bool = False,
    timeout: float = 30,
    max_tokens: int | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """要求模型返回 JSON 对象；解析失败会重试一次，仍失败则抛 LLMError。

    timeout / max_tokens 透传给底层非流式 chat（含 JSON 解析失败后的重试路径），
    供检索路由这类需要严格超时与输出长度限制的调用方使用。
    model 可选：覆盖 settings.qwen_model（D32-4 夜间复核用 DeepSeek）。
    """
    used_model = model or settings.qwen_model
    text = await chat(
        messages,
        thinking=thinking,
        json_mode=True,
        timeout=timeout,
        max_tokens=max_tokens,
        model=model,
    )
    for attempt in (1, 2):
        try:
            return _parse_json_object(text)
        except (json.JSONDecodeError, ValueError) as exc:
            if attempt == 2:
                logger.error(
                    "LLM JSON 解析失败（重试后仍失败）model=%s error=%s",
                    used_model,
                    type(exc).__name__,
                )
                raise LLMError(_JSON_MESSAGE) from exc
            logger.warning(
                "LLM JSON 解析失败，重试一次 model=%s error=%s",
                used_model,
                type(exc).__name__,
            )
            text = await chat(
                messages,
                thinking=thinking,
                json_mode=True,
                timeout=timeout,
                max_tokens=max_tokens,
                model=model,
            )
    raise LLMError(_JSON_MESSAGE)  # pragma: no cover


def image_part(data: bytes) -> dict[str, Any]:
    """把图片字节压缩成 OpenAI 兼容的 image_url 内容块。

    处理流程（复用 probe_qwen.py 的 encode_image 思路）：
    EXIF 方向校正 → 转 RGB → 长边 ≤1600 → JPEG 质量 85 → base64 data URL。
    """
    with Image.open(io.BytesIO(data)) as img:
        fixed = ImageOps.exif_transpose(img).convert("RGB")
        if max(fixed.size) > 1600:
            fixed.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        fixed.save(buffer, format="JPEG", quality=85)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
    }
