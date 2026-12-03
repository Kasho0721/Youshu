"""LLM 检索路由：用 Qwen 从政策目录里挑选相关文档，失败时回退 BM25。

背景（D4.7）：纯关键词检索对不同措辞的问题容易漏召回，且容易带出无关政策。
知识库只有 15 份政策，因此把「id + 标题 + 小节 + 全部 tags」做成目录交给模型挑选，
模型超时 / 报错 / 返回无效 JSON 时再用 BM25 兜底（保留 D4.5 的 in-scope 保护）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Sequence

from app.services import llm, retrieval

logger = logging.getLogger(__name__)

# 路由调用的硬超时（秒）；模型实测约 0.9s，超过 3s 直接回退 BM25
ROUTER_TIMEOUT_SECONDS = 3.0
# 路由需返回 {"ids": [...], "data": true|false}，限制输出 tokens 以缩短生成耗时
ROUTER_MAX_TOKENS = 80
# 最多选 2 份政策
MAX_ROUTED_DOCS = 2
# 日志里问题最多保留的字符数
_QUESTION_LOG_LIMIT = 50

# D40-4：问题里出现这些说法时，视为需要本企业自己的数据（模型 data 字段之外的关键词兜底）
_OWN_DATA_KEYWORDS = (
    "我的",
    "我们",
    "我司",
    "本公司",
    "本企业",
    "公司的",
    "这个月",
    "本月",
    "上个月",
    "这季度",
    "本季度",
    "上季度",
    "今年",
    "去年",
    "台账",
    "账上",
    "录入",
    "我这",
)

ROUTER_SYSTEM_PROMPT = (
    "你是检索路由器。下面是政策知识库目录。根据用户问题，选出能回答该问题的政策 id"
    "（最多2个，最相关的放前面）。只有确实相关才选；问题不在目录范围内就返回空数组。\n"
    "同时判断问题是否需要本企业自己记录的数据（本企业的收入、支出、发票、台账，"
    "某个期间的税额或申报状态）：需要时 data=true，否则 data=false。"
    "例如：「我这季度要交多少税」-> data=true；「上个月招待费花了多少」-> data=true；"
    "「小规模纳税人起征点多少」-> data=false。\n"
    '只输出 JSON：{"ids": [...], "data": true|false}'
)

_catalog: str | None = None


@dataclass(frozen=True)
class RouteResult:
    """路由结果：0–2 个 policy id（最相关在前）、来源方法与是否需要本企业数据。"""

    doc_ids: list[str] = field(default_factory=list)
    method: str = "none"  # llm | bm25 | none
    needs_data: bool = False


def _looks_like_own_data(question: str) -> bool:
    """关键词兜底：问题提及本企业 / 具体期间 / 台账时，视为需要本企业数据。"""
    text = question or ""
    return any(keyword in text for keyword in _OWN_DATA_KEYWORDS)


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------


def build_catalog(docs: Sequence[retrieval.Doc] | None = None) -> str:
    """把政策文档拼成目录：每份政策一行。

    行格式严格为：
    - {id}：{title}｜小节：{所有 section heading 用 ；连接}｜关键词：{全部 tags 用 、连接}
    """
    items = list(docs) if docs is not None else list(retrieval.get_index().docs)
    lines: list[str] = []
    for doc in items:
        headings = "；".join(section.heading for section in doc.sections)
        tags = "、".join(doc.tags)
        lines.append(f"- {doc.id}：{doc.title}｜小节：{headings}｜关键词：{tags}")
    return "\n".join(lines)


def get_catalog() -> str:
    """返回模块级缓存的目录（首次调用时从真实知识库构建）。"""
    global _catalog
    if _catalog is None:
        _catalog = build_catalog()
    return _catalog


def reset_catalog() -> None:
    """清空目录缓存（测试 / 知识库热更新用）。"""
    global _catalog
    _catalog = None


def _build_messages(
    question: str, previous_question: str | None = None
) -> list[dict[str, str]]:
    """路由 messages：system（指令 + 目录）+ user（带上一问时拼上上文）。"""
    if previous_question:
        user_content = f"上一个问题：{previous_question}\n当前问题：{question}"
    else:
        user_content = question
    system_content = ROUTER_SYSTEM_PROMPT + "\n\n目录：\n" + get_catalog()
    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]


# ---------------------------------------------------------------------------
# 校验 / 兜底
# ---------------------------------------------------------------------------


def _is_expired(doc: retrieval.Doc, today: date | None = None) -> bool:
    if doc.expires is None:
        return False
    return doc.expires < (today if today is not None else date.today())


def _normalize_ids(
    raw_ids: Any, index: retrieval.KnowledgeIndex, *, today: date | None = None
) -> list[str]:
    """只保留 index 中存在、未过期、去重后的 id，最多 MAX_ROUTED_DOCS 个。"""
    if not isinstance(raw_ids, list):
        return []
    result: list[str] = []
    for value in raw_ids:
        if not isinstance(value, str):
            continue
        doc_id = value.strip()
        if not doc_id or doc_id in result:
            continue
        doc = index.docs_by_id.get(doc_id)
        if doc is None or _is_expired(doc, today=today):
            continue
        result.append(doc_id)
        if len(result) >= MAX_ROUTED_DOCS:
            break
    return result


def _bm25_fallback(question: str, previous_question: str | None) -> list[str]:
    """BM25 兜底 + D4.5 的 in-scope 保护，返回去重后的 doc_ids（≤2）。

    - 当前问题单独检索为空 → 视为超范围，返回空；
    - 否则有上一问时用「上一问 + 当前问题」再检索（不合并两次结果）；
    - 结果按 doc_id 去重，最多 2 个。
    """
    try:
        current_results = retrieval.search(question, k=retrieval.DEFAULT_K)
        if not current_results:
            return []
        results = current_results
        if previous_question:
            results = retrieval.search(
                f"{previous_question}\n{question}", k=retrieval.DEFAULT_K
            )
        doc_ids: list[str] = []
        for chunk in results:
            if chunk.doc_id not in doc_ids:
                doc_ids.append(chunk.doc_id)
            if len(doc_ids) >= MAX_ROUTED_DOCS:
                break
        return doc_ids
    except Exception:  # noqa: BLE001 - 兜底失败也不能影响问答主流程
        logger.exception("BM25 兜底检索失败")
        return []


def _result_from_bm25(question: str, previous_question: str | None) -> RouteResult:
    doc_ids = _bm25_fallback(question, previous_question)
    return RouteResult(
        doc_ids=doc_ids,
        method="bm25" if doc_ids else "none",
        needs_data=_looks_like_own_data(question),
    )


# ---------------------------------------------------------------------------
# 路由入口
# ---------------------------------------------------------------------------


async def route(question: str, previous_question: str | None = None) -> RouteResult:
    """用 Qwen 路由政策文档；失败时回退 BM25。"""
    text = (question or "").strip()
    previous = (previous_question or "").strip() or None
    if not text:
        return RouteResult(doc_ids=[], method="none", needs_data=False)

    index = retrieval.get_index()
    started = time.perf_counter()
    try:
        data = await asyncio.wait_for(
            llm.chat_json(
                _build_messages(text, previous),
                thinking=False,
                timeout=ROUTER_TIMEOUT_SECONDS,
                max_tokens=ROUTER_MAX_TOKENS,
            ),
            timeout=ROUTER_TIMEOUT_SECONDS,
        )
    except (TimeoutError, llm.LLMError):
        result = _result_from_bm25(text, previous)
        logger.info(
            "路由回退 BM25 question=%r ids=%s method=%s needs_data=%s latency=%.2fs",
            text[:_QUESTION_LOG_LIMIT],
            result.doc_ids,
            result.method,
            result.needs_data,
            time.perf_counter() - started,
        )
        return result
    except Exception:  # noqa: BLE001 - 意外异常同样回退，绝不影响主流程
        logger.exception("路由异常，回退 BM25 question=%r", text[:_QUESTION_LOG_LIMIT])
        return _result_from_bm25(text, previous)

    raw_ids = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(raw_ids, list):
        # 模型返回了合法 JSON 但不是 {"ids": [...]} 结构：视为无效 JSON，回退 BM25
        logger.warning(
            "路由返回结构无效，回退 BM25 ids=%r needs_data=%s",
            raw_ids,
            _looks_like_own_data(text),
        )
        return _result_from_bm25(text, previous)

    # 只有明确的布尔 true 才算需要数据；缺失 / 非布尔按 false 处理（仍是合法 llm 结果）
    raw_data = data.get("data")
    needs_data = (raw_data if isinstance(raw_data, bool) else False) or (
        _looks_like_own_data(text)
    )
    doc_ids = _normalize_ids(raw_ids, index)
    logger.info(
        "路由完成 question=%r ids=%s method=llm needs_data=%s latency=%.2fs",
        text[:_QUESTION_LOG_LIMIT],
        doc_ids,
        needs_data,
        time.perf_counter() - started,
    )
    return RouteResult(doc_ids=doc_ids, method="llm", needs_data=needs_data)
