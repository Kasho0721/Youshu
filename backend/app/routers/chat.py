"""财税问答接口：SSE 流式回答、会话历史与政策原文。

约定：
- 全部接口需要登录；
- 会话/消息按当前用户的 company_id 隔离，跨公司一律 404；
- SSE 事件顺序严格为 meta → delta* → (reset → delta*)? → done → suggestions，异常时只发 error；
- 绝不把原始异常透传给客户端。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, AsyncIterator, Sequence

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, desc
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import engine, get_session
from app.models import Company, Conversation, LedgerEntry, Message, User, utcnow
from app.services import (
    chat_context,
    data_tools,
    llm,
    prompts,
    rate_limit,
    retrieval,
    router as router_service,
    tax_calc,
)
from app.services.company_tier import company_city_tier

logger = logging.getLogger(__name__)

router = APIRouter(tags=["财税问答"])

_COMPANY_REQUIRED_MESSAGE = "请先完善企业资料，再来进行财税问答"
_CONVERSATION_NOT_FOUND_MESSAGE = "会话不存在"
_EMPTY_MESSAGE = "问题不能为空"
_DOC_NOT_FOUND_MESSAGE = "政策不存在"
# 非 LLMError 的兜底文案：绝不透传原始异常
_DEFAULT_ERROR_DETAIL = "AI 暂时繁忙，请稍后重试"
_INTERRUPTED_SUFFIX = "（已中断）"
# 明显无关问题的固定开头（prompts 无依据规则②要求模型这样回复），此时不生成追问
_OFF_TOPIC_PREFIX = "这个我答不了"

_MAX_HISTORY_MESSAGES = 6
_MAX_SUGGESTIONS = 3
_MAX_SUGGESTION_LENGTH = 12
_MAX_TITLE_LENGTH = 30
_MAX_CONVERSATIONS = 50
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",  # 关闭 Nginx 缓冲，保证逐字流式
}

# FIX-4：general 一般性说明限长（配合 prompt 规则②的 200 字要求）
_GENERAL_MAX_TOKENS = 400
# D4.9：policy 路径文本先缓冲到 30 字再 flush，避免先发「我来帮您计算一下」再撤回
_TEXT_BUFFER_THRESHOLD = 30
# D40-4.1：最多两轮流式工具调用，仍未得到文本时走无工具普通流式
_MAX_TOOL_ROUNDS = 2
_TOOL_ARGUMENT_ERROR = "工具参数格式不正确，请重新调用"
_TOOL_UNAVAILABLE_ERROR = "计算工具暂时不可用，请稍后重试"


# ---------------------------------------------------------------------------
# 请求 / 响应模型
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    """POST /api/chat/stream 请求体。"""

    conversation_id: int | None = None
    message: str = Field(min_length=1, max_length=2000)


class Citation(BaseModel):
    doc_id: str
    title: str
    section: str
    source: str


class DataRefOut(BaseModel):
    ref: str
    date: str
    direction: str
    counterparty: str
    summary: str
    category: str
    total: float
    has_attachment: bool


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    created_at: datetime
    updated_at: datetime


class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    citations: list[Citation]
    data_refs: list[DataRefOut]
    # policy（有政策依据）| data（本企业数据）| general（无依据的一般性说明）
    basis: str
    created_at: datetime


class KnowledgeSectionOut(BaseModel):
    heading: str
    body: str


class KnowledgeDocOut(BaseModel):
    id: str
    title: str
    source: str
    effective: str | None
    expires: str | None
    sections: list[KnowledgeSectionOut]


# ---------------------------------------------------------------------------
# 公共依赖 / 小工具
# ---------------------------------------------------------------------------


def _require_company(session: Session, user: User) -> Company:
    """当前用户必须有企业资料，否则给出清晰的中文 4xx 提示。"""
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_COMPANY_REQUIRED_MESSAGE,
        )
    return company


def _get_owned_conversation(
    session: Session, conversation_id: int, company_id: int
) -> Conversation:
    """按 id 取会话，并用 company_id 校验归属；跨公司/不存在统一 404。"""
    conversation = session.get(Conversation, conversation_id)
    if conversation is None or conversation.company_id != company_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_CONVERSATION_NOT_FOUND_MESSAGE,
        )
    return conversation


def _recent_history(session: Session, conversation_id: int) -> list[Message]:
    """取最近 6 条消息（3 轮），按时间正序返回。"""
    rows = session.exec(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(desc(Message.created_at), desc(Message.id))
        .limit(_MAX_HISTORY_MESSAGES)
    ).all()
    return list(reversed(rows))


def _previous_user_question(history: Sequence[Message]) -> str | None:
    """取历史里最后一条 user 问题的文本（FIX-1 追问检索带上文）。"""
    for message in reversed(history):
        if message.role == "user" and message.content.strip():
            return message.content.strip()
    return None


def _parse_citations(raw: str | None) -> list[Citation]:
    """把 Message.citations（JSON 字符串）解析成引用列表；坏数据按空列表处理。"""
    try:
        data = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    citations: list[Citation] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        citations.append(
            Citation(
                doc_id=str(item.get("doc_id", "")),
                title=str(item.get("title", "")),
                section=str(item.get("section", "")),
                source=str(item.get("source", "")),
            )
        )
    return citations


def _parse_data_refs(raw: str | None) -> list[DataRefOut]:
    """把 Message.data_refs 解析成引用列表；坏数据或坏条目按空列表/跳过处理。"""
    try:
        data = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    refs: list[DataRefOut] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            refs.append(
                DataRefOut(
                    ref=str(item.get("ref", "")),
                    date=str(item.get("date", "")),
                    direction=str(item.get("direction", "")),
                    counterparty=str(item.get("counterparty", "")),
                    summary=str(item.get("summary", "")),
                    category=str(item.get("category", "")),
                    total=float(item.get("total", 0)),
                    has_attachment=bool(item.get("has_attachment", False)),
                )
            )
        except (TypeError, ValueError):
            continue
    return refs


def _message_out(message: Message) -> MessageOut:
    return MessageOut(
        id=int(message.id),
        role=message.role,
        content=message.content,
        citations=_parse_citations(message.citations),
        data_refs=_parse_data_refs(getattr(message, "data_refs", "[]")),
        basis=message.basis or "policy",
        created_at=message.created_at,
    )


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _sse(event: str, payload: dict) -> str:
    """SSE 帧：event: <name>\ndata: <JSON>\n\n（中文不转义）。"""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


_DATA_REF_PATTERN = re.compile(r" ?\[L(\d+)\]")
_MAX_DATA_REFS = 10


def _data_ref_item(entry: LedgerEntry) -> dict[str, Any]:
    """把台账行裁剪成前端引用白名单字段。"""
    total = Decimal(str(entry.total or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {
        "ref": f"L{entry.id}",
        "date": entry.date.isoformat(),
        "direction": entry.direction,
        "counterparty": entry.counterparty_name or "",
        "summary": entry.item_summary or "",
        "category": entry.category or "",
        "total": float(total),
        "has_attachment": bool((entry.file_id or "").strip()),
    }


def _resolve_data_refs(
    answer: str, seen_refs: set[str], company_id: int | None
) -> tuple[str, list[dict]]:
    """校验回答中的台账引用，返回清理后的文本和公司隔离后的引用项。"""
    cited_refs: list[str] = []
    for match in _DATA_REF_PATTERN.finditer(answer):
        ref = f"L{match.group(1)}"
        if ref in seen_refs and ref not in cited_refs:
            cited_refs.append(ref)
        if len(cited_refs) >= _MAX_DATA_REFS:
            break

    entries_by_ref: dict[str, dict] = {}
    if cited_refs and company_id is not None:
        ids = [int(ref[1:]) for ref in cited_refs]
        with Session(engine) as session:
            entries = session.exec(
                select(LedgerEntry).where(
                    LedgerEntry.company_id == company_id,
                    LedgerEntry.id.in_(ids),
                )
            ).all()
        entries_by_ref = {
            item["ref"]: item for item in (_data_ref_item(entry) for entry in entries)
        }

    valid_refs = set(entries_by_ref)

    def clean_marker(match: re.Match[str]) -> str:
        ref = f"L{match.group(1)}"
        return match.group(0) if ref in valid_refs else ""

    cleaned = _DATA_REF_PATTERN.sub(clean_marker, answer)
    return cleaned, [entries_by_ref[ref] for ref in cited_refs if ref in entries_by_ref]


def _save_assistant_message(
    conversation_id: int,
    content: str,
    citations: list[dict],
    basis: str = "policy",
    data_refs: list[dict] | None = None,
) -> int:
    """流结束后保存 assistant 消息（独立 Session，供流式生成器内使用）。"""
    with Session(engine) as session:
        message = Message(
            conversation_id=conversation_id,
            role="assistant",
            content=content,
            citations=json.dumps(citations, ensure_ascii=False),
            data_refs=json.dumps(data_refs or [], ensure_ascii=False),
            basis=basis,
        )
        session.add(message)
        conversation = session.get(Conversation, conversation_id)
        if conversation is not None:
            conversation.updated_at = utcnow()
            session.add(conversation)
        session.commit()
        session.refresh(message)
        return int(message.id)


def _save_interrupted_message(
    conversation_id: int,
    parts: list[str],
    citations: list[dict],
    basis: str = "policy",
) -> None:
    """客户端断开 / LLM 中途失败：保存已生成部分并追加「（已中断）」。

    一条内容都没生成时不保存，避免产生只有标记的空消息；保存失败只记日志。
    """
    generated = "".join(parts)
    if not generated:
        return
    try:
        _save_assistant_message(
            conversation_id, f"{generated}{_INTERRUPTED_SUFFIX}", citations, basis=basis
        )
    except Exception:  # noqa: BLE001 - 落库失败不能影响错误事件发送
        logger.exception("已中断的 assistant 消息保存失败 conversation_id=%s", conversation_id)


async def _generate_suggestions(question: str, answer: str) -> list[str]:
    """主回答结束后调用一次 chat_json 生成 3 个 ≤12 字追问；失败返回空数组。"""
    try:
        data = await llm.chat_json(prompts.build_suggestion_messages(question, answer))
    except Exception:  # noqa: BLE001 - 追问失败不影响主流程
        logger.warning("追问建议生成失败，发送空数组")
        return []

    raw: object = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        for key in ("questions", "suggestions"):
            candidate = data.get(key) if isinstance(data, dict) else None
            if isinstance(candidate, list):
                raw = candidate
                break
    if not isinstance(raw, list):
        return []

    items: list[str] = []
    for value in raw:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text or text in items:
            continue
        items.append(text[:_MAX_SUGGESTION_LENGTH])
        if len(items) >= _MAX_SUGGESTIONS:
            break
    return items


# ---------------------------------------------------------------------------
# 计算 / 数据工具调用（D4.9 计算工具；D40-4 台账数据工具）
# ---------------------------------------------------------------------------


def _tool_result_summary(result: object) -> str:
    """日志用工具结果摘要（截断，避免刷屏）。"""
    try:
        text = json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError):  # pragma: no cover - 防御性兜底
        text = str(result)
    return text[:200]


def _execute_single_tool(
    tool_name: str,
    raw_arguments: Any,
    *,
    city_tier_override: str | None = None,
    company_id: int | None = None,
    seen_refs: set[str] | None = None,
) -> dict:
    """执行一个 tool_call；未知工具/参数非法都转成 {"error": 中文} 交给模型重试。

    数据查询工具使用独立的 Session：流式生成时请求 Session 可能已经关闭。
    """
    if isinstance(raw_arguments, str):
        try:
            arguments = json.loads(raw_arguments)
        except (json.JSONDecodeError, TypeError):
            logger.warning("工具参数 JSON 解析失败 tool=%s", tool_name)
            return {"error": _TOOL_ARGUMENT_ERROR}
    else:
        arguments = raw_arguments
    if not isinstance(arguments, dict):
        logger.warning("工具参数不是 JSON 对象 tool=%s", tool_name)
        return {"error": "工具参数必须是 JSON 对象，请重新调用"}

    if tool_name in data_tools.DATA_TOOL_NAMES:
        try:
            with Session(engine) as db:
                result = data_tools.execute_data_tool(
                    tool_name,
                    arguments,
                    session=db,
                    company_id=company_id,
                    today=date.today(),
                )
        except data_tools.DataToolError as exc:
            logger.info(
                "数据工具执行失败 tool=%s args=%s error=%s",
                tool_name,
                arguments,
                exc.message,
            )
            return {"error": exc.message}
        except Exception:  # noqa: BLE001 - 工具异常不能拖垮问答主流程
            logger.exception("数据工具执行异常 tool=%s args=%s", tool_name, arguments)
            return {"error": _TOOL_UNAVAILABLE_ERROR}
    else:
        try:
            result = tax_calc.execute_tool(
                tool_name, arguments, city_tier_override=city_tier_override
            )
        except tax_calc.TaxCalcError as exc:
            logger.info("工具执行失败 tool=%s args=%s error=%s", tool_name, arguments, str(exc))
            return {"error": str(exc) or _TOOL_ARGUMENT_ERROR}
        except Exception:  # noqa: BLE001 - 工具异常不能拖垮问答主流程
            logger.exception("工具执行异常 tool=%s args=%s", tool_name, arguments)
            return {"error": _TOOL_UNAVAILABLE_ERROR}

    logger.info(
        "工具调用成功 tool=%s args=%s result=%s",
        tool_name,
        arguments,
        _tool_result_summary(result),
    )
    if (
        seen_refs is not None
        and tool_name == "query_ledger"
        and isinstance(result, dict)
        and isinstance(result.get("items"), list)
    ):
        for item in result["items"]:
            if isinstance(item, dict):
                ref = item.get("ref")
                if isinstance(ref, str) and re.fullmatch(r"L\d+", ref):
                    seen_refs.add(ref)
    return result if isinstance(result, dict) else {"result": result}


def _assistant_tool_call_message(tool_calls: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """把 stream_with_tools 组装好的 tool_calls 转成下一轮 messages 里的 assistant 结构。"""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call.get("id") or f"call_{index}",
                "type": "function",
                "function": {
                    "name": call.get("name", ""),
                    "arguments": call.get("arguments") or "{}",
                },
            }
            for index, call in enumerate(tool_calls)
        ],
    }


def _tool_messages(
    tool_calls: Sequence[dict[str, Any]],
    *,
    city_tier_override: str | None = None,
    company_id: int | None = None,
    seen_refs: set[str] | None = None,
) -> list[dict[str, Any]]:
    """逐个执行 tool_call，返回 role=tool 的消息列表（失败也返回 error JSON）。"""
    messages: list[dict[str, Any]] = []
    for index, call in enumerate(tool_calls):
        tool_name = call.get("name", "")
        raw_arguments = call.get("arguments", "") or "{}"
        payload = _execute_single_tool(
            tool_name,
            raw_arguments,
            city_tier_override=city_tier_override,
            company_id=company_id,
            seen_refs=seen_refs,
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.get("id") or f"call_{index}",
                "content": json.dumps(payload, ensure_ascii=False),
            }
        )
    return messages


async def _answer_stream(
    messages: list[dict[str, Any]],
    *,
    basis: str,
    tools: Sequence[dict[str, Any]],
    city_tier_override: str | None = None,
    company_id: int | None = None,
    seen_refs: set[str] | None = None,
) -> AsyncIterator[tuple[str, str]]:
    """产出最终回答事件：("text", 文本片段) 或 ("reset", "")。

    - 没有工具（general / 无计算器的 policy）：直接普通流式回答；
      basis="general" 时额外限制 max_tokens=400（FIX-4）；
    - 有工具（policy / data 路径）：用 stream_with_tools 做流式工具轮（D4.9）：
      文本先缓冲到 30 字再 flush，之后逐片直接转发；buffer 阶段收到 tool_calls
      则丢弃缓冲（不发文本），已发过文本后收到 tool_calls 则先发 reset 让前端清屏；
      随后执行工具、追加 assistant/tool 消息，最多重复 _MAX_TOOL_ROUNDS 轮
      （D40-4.1）；仍未得到文本时再用 stream_chat 流式输出最终答案。
    """
    stream_kwargs: dict[str, Any] = {}
    if basis == "general":
        stream_kwargs["max_tokens"] = _GENERAL_MAX_TOKENS

    if not tools:
        # D4.9 方案B：无工具直接普通流式（避免工具 schema 抬高 TTFT）
        async for piece in llm.stream_chat(messages, **stream_kwargs):
            if piece:
                yield ("text", piece)
        return

    buffer = ""
    sent_text = False
    extended_messages: list[dict[str, Any]] = list(messages)

    for round_index in range(1, _MAX_TOOL_ROUNDS + 1):
        buffer = ""
        tool_calls: list[dict[str, Any]] = []
        events_stream = llm.stream_with_tools(extended_messages, tools)
        try:
            try:
                async for event_name, payload in events_stream:
                    if event_name == "text":
                        piece = payload
                        if not piece:
                            continue
                        if sent_text:
                            yield ("text", piece)
                            continue
                        buffer += piece
                        if len(buffer) >= _TEXT_BUFFER_THRESHOLD:
                            sent_text = True
                            yield ("text", buffer)
                            buffer = ""
                    elif event_name == "tool_calls":
                        tool_calls = payload or []
                        break
            except llm.LLMError:
                # 尚未向客户端发送任何 delta / reset 时才降级；已发内容后交给上层 error 事件
                if sent_text:
                    raise
                fallback_messages = messages if round_index == 1 else extended_messages
                logger.warning(
                    "工具轮流式调用失败（尚未发送内容） round=%d，降级为普通流式回答",
                    round_index,
                )
                async for piece in llm.stream_chat(fallback_messages, **stream_kwargs):
                    if piece:
                        yield ("text", piece)
                return
        finally:
            await events_stream.aclose()

        logger.info("工具轮 round=%d tool_calls=%d", round_index, len(tool_calls))

        if tool_calls:
            # 缓冲中的引导语一律丢弃；已经发过文本时通知前端清屏（parts 由上层清空）
            if sent_text:
                yield ("reset", "")
                # reset 后前端已清空：下一轮重新缓冲，报错也按「尚未发送内容」处理
                sent_text = False
            buffer = ""
            extended_messages.append(_assistant_tool_call_message(tool_calls))
            extended_messages.extend(
                _tool_messages(
                    tool_calls,
                    city_tier_override=city_tier_override,
                    company_id=company_id,
                    seen_refs=seen_refs,
                )
            )
            continue

        # 没有 tool_calls：剩余缓冲作为最后一段发出（此前已 flush 的文本已直接转发）
        if buffer:
            yield ("text", buffer)
        return

    # D40-4.1：工具轮达到上限仍未产出文本，改为无工具普通流式输出最终答案
    logger.info("工具轮达到上限 round=%d，改用无工具流式输出最终答案", _MAX_TOOL_ROUNDS)
    async for piece in llm.stream_chat(extended_messages, **stream_kwargs):
        if piece:
            yield ("text", piece)


# ---------------------------------------------------------------------------
# SSE 事件流
# ---------------------------------------------------------------------------


async def _event_stream(
    *,
    conversation_id: int,
    messages: list[dict[str, str]],
    question: str,
    citations: list[dict],
    basis: str,
    tools: Sequence[dict[str, Any]],
    city_tier_override: str | None = None,
    company_id: int | None = None,
    seen_refs: set[str] | None = None,
) -> AsyncIterator[str]:
    """SSE 事件生成器：meta → delta* → (reset → delta*)? → done → suggestions（异常只发 error）。

    - FIX-2：done 在 assistant 消息落库后立即发送，前端可立刻解锁输入框；
      追问建议在 done 之后才生成，失败发空数组，不再阻塞主回答结束。
    - D4.7：meta 带 basis（policy/data/general）；无政策依据但属于正常财税问题时
      仍生成追问；明显无关问题（回复以固定拒答句开头）发空数组。
    - D40-4：data 路径下发只读台账查询工具，company_id 始终来自服务端。
    - 抽成模块级函数便于单测客户端中途断开的「（已中断）」保存逻辑。
    """
    parts: list[str] = []
    seen_refs = seen_refs if seen_refs is not None else set()
    saved_message_id: int | None = None
    try:
        # 1) meta：路由完成后立刻发送，前端先展示政策框 / 一般性说明标签
        yield _sse(
            "meta",
            {"conversation_id": conversation_id, "citations": citations, "basis": basis},
        )
        # 2) delta：逐字流式输出（policy 走流式工具轮，可能出现 reset；general 限长）
        try:
            async for event_name, piece in _answer_stream(
                messages,
                basis=basis,
                tools=tools,
                city_tier_override=city_tier_override,
                company_id=company_id,
                seen_refs=seen_refs,
            ):
                if event_name == "reset":
                    # 工具调用前发过的引导语作废：清空已展示文本与待落库 parts
                    parts.clear()
                    yield _sse("reset", {})
                elif piece:
                    parts.append(piece)
                    yield _sse("delta", {"text": piece})
        except llm.LLMError as exc:
            _save_interrupted_message(conversation_id, parts, citations, basis=basis)
            yield _sse("error", {"detail": exc.message})
            return

        answer = "".join(parts)
        cleaned_answer, data_refs = _resolve_data_refs(answer, seen_refs, company_id)
        if data_refs:
            yield _sse("data_refs", {"items": data_refs})
        # 3) done：先保存 assistant 消息并立刻发送 message_id（不等追问建议）
        saved_message_id = _save_assistant_message(
            conversation_id,
            cleaned_answer,
            citations,
            basis=basis,
            data_refs=data_refs,
        )
        yield _sse("done", {"message_id": saved_message_id})
        # 4) suggestions：done 之后生成；明显无关问题（固定拒答句开头）跳过
        if cleaned_answer.strip().startswith(_OFF_TOPIC_PREFIX):
            items = []
        else:
            items = await _generate_suggestions(question, cleaned_answer)
        yield _sse("suggestions", {"items": items})
    except (asyncio.CancelledError, GeneratorExit):
        # 客户端中途断开：assistant 已保存过时绝不重复写；否则保存已生成部分
        if saved_message_id is None:
            _save_interrupted_message(conversation_id, parts, citations, basis=basis)
        raise
    except Exception:  # noqa: BLE001 - 兜底：只发通用中文错误
        logger.exception("SSE 问答流异常 conversation_id=%s", conversation_id)
        if saved_message_id is None:
            _save_interrupted_message(conversation_id, parts, citations, basis=basis)
            try:
                yield _sse("error", {"detail": _DEFAULT_ERROR_DETAIL})
            except Exception:  # noqa: BLE001 - 客户端已断开时忽略
                pass


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------


@router.post("/chat/stream")
async def chat_stream(
    payload: ChatRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> StreamingResponse:
    """财税问答（SSE）：meta → delta* → (reset → delta*)? → done → suggestions。"""
    company = _require_company(session, current_user)
    # FIX-4：AI 问答按登录用户限速（在创建会话/检索/模型调用之前）
    rate_limit.enforce("ai:chat", str(current_user.id), limit=30, window_seconds=600)
    question = payload.message.strip()
    if not question:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_EMPTY_MESSAGE,
        )

    now = utcnow()
    if payload.conversation_id is not None:
        conversation = _get_owned_conversation(session, payload.conversation_id, company.id)
    else:
        conversation = Conversation(
            company_id=company.id,
            title=question[:_MAX_TITLE_LENGTH],
            created_at=now,
            updated_at=now,
        )
        session.add(conversation)
        session.commit()
        session.refresh(conversation)
    conversation_id = int(conversation.id)

    # 历史取「本次提问之前」的最近 6 条（避免把当前问题重复放进 system prompt）
    history = _recent_history(session, conversation_id)

    # FIX-4：上一次尝试失败后点「重试」会再次提交同一个问题；若最后一条已是同内容
    # 的 user 消息（说明上次没有回答），不再插入，直接复用，避免历史出现重复提问。
    is_retry = bool(history) and history[-1].role == "user" and history[-1].content == question
    prompt_history = history[:-1] if is_retry else history

    # 先保存 user 消息；assistant 消息在流结束后保存
    if not is_retry:
        session.add(Message(conversation_id=conversation_id, role="user", content=question))
    conversation.updated_at = now
    session.add(conversation)
    session.commit()

    # D4.7：用 LLM 路由从 15 份政策里选文档（超时/失败自动回退 BM25 并保留 in-scope
    # 保护）；重试去重时 previous 取再上一条「已答复」的 user 问题（FIX-4 逻辑不变）。
    previous_question = _previous_user_question(prompt_history)
    route_result = await router_service.route(question, previous_question)
    # 兼容只返回 doc_ids/method 的轻量路由替身；正常 RouteResult 一定带 needs_data
    needs_data = bool(getattr(route_result, "needs_data", False))

    # 选中文档放全文（prompt 里包含每份文档的全部 ## 小节），citations 每文档一条
    docs = [
        doc
        for doc_id in route_result.doc_ids
        if (doc := retrieval.get_doc(doc_id)) is not None
    ]
    citations = [
        {"doc_id": doc.id, "title": doc.title, "section": "", "source": doc.source}
        for doc in docs
    ]
    basis = "policy" if citations else "data" if needs_data else "general"

    # D4.9 方案B：按命中的政策动态下发计算工具子集
    # （如研发加计扣除没有对应计算器 -> 0 工具 -> 直接普通流式，降低 TTFT）
    tools: list[dict[str, Any]] = []
    if basis == "policy":
        try:
            tools = list(
                tax_calc.select_tools([citation["doc_id"] for citation in citations])
            )
        except Exception:  # noqa: BLE001 - 选工具失败按无工具降级，不影响问答
            logger.exception("计算工具选择失败，按无工具处理")
            tools = []
    # D40-4：需要本企业数据时（policy / data 两条路径）都下发只读数据查询工具
    if needs_data:
        try:
            # D40-4.1：把本企业已用分类追加到 query_ledger 描述，减少精确匹配猜错
            tools.extend(data_tools.build_data_tools(session, company.id))
        except Exception:  # noqa: BLE001 - 组装失败回退默认工具定义，不影响问答
            logger.exception("数据工具组装失败，回退为默认工具定义")
            tools.extend(data_tools.DATA_TOOLS)

    # D40-1：路由完成后取本企业台账的聚合摘要（失败返回 None，问答照常）
    data_summary = chat_context.load_data_summary(session, company, date.today())

    messages = prompts.build_messages(
        company,
        question,
        docs,
        history=prompt_history,
        data_summary=data_summary,
        has_data_tools=needs_data,
        data_question=basis == "data",
    )
    logger.info(
        "问答路由 question=%r ids=%s method=%s needs_data=%s basis=%s tools=%d",
        question[:50],
        route_result.doc_ids,
        route_result.method,
        needs_data,
        basis,
        len(tools),
    )

    return StreamingResponse(
        _event_stream(
            conversation_id=conversation_id,
            messages=messages,
            question=question,
            citations=citations,
            basis=basis,
            tools=tools,
            city_tier_override=company_city_tier(company),
            company_id=company.id,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/chat/conversations", response_model=list[ConversationOut])
def list_conversations(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[ConversationOut]:
    """当前企业的会话列表：最新在前，最多 50 条。"""
    company = _require_company(session, current_user)
    rows = session.exec(
        select(Conversation)
        .where(Conversation.company_id == company.id)
        .order_by(desc(Conversation.updated_at), desc(Conversation.id))
        .limit(_MAX_CONVERSATIONS)
    ).all()
    return [ConversationOut.model_validate(row) for row in rows]


@router.get("/chat/conversations/{conversation_id}/messages", response_model=list[MessageOut])
def list_messages(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[MessageOut]:
    """会话内消息：按时间正序。"""
    company = _require_company(session, current_user)
    conversation = _get_owned_conversation(session, conversation_id, company.id)
    rows = session.exec(
        select(Message)
        .where(Message.conversation_id == conversation.id)
        .order_by(Message.created_at, Message.id)
    ).all()
    return [_message_out(row) for row in rows]


@router.delete("/chat/conversations/{conversation_id}")
def delete_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """删除会话及其全部消息。"""
    company = _require_company(session, current_user)
    conversation = _get_owned_conversation(session, conversation_id, company.id)
    session.exec(delete(Message).where(Message.conversation_id == conversation.id))
    session.delete(conversation)
    session.commit()
    return {"ok": True}


@router.get("/knowledge/{doc_id}", response_model=KnowledgeDocOut)
def get_knowledge_doc(
    doc_id: str,
    current_user: User = Depends(get_current_user),
) -> KnowledgeDocOut:
    """政策原文（供前端「查看政策原文」抽屉）。"""
    doc = retrieval.get_doc(doc_id)
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_DOC_NOT_FOUND_MESSAGE,
        )
    return KnowledgeDocOut(
        id=doc.id,
        title=doc.title,
        source=doc.source,
        effective=_iso(doc.effective),
        expires=_iso(doc.expires),
        sections=[
            KnowledgeSectionOut(heading=section.heading, body=section.body)
            for section in doc.sections
        ],
    )
