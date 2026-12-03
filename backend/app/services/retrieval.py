"""政策知识库检索（BM25 + jieba 分词）。

知识库位于 backend/knowledge/，每个 .md 文件是一份政策：
- YAML front matter：id / title / source / effective / expires / tags；
- 正文按 `##` 分节，每一节是一个检索 chunk；
- chunk 文本 = title + section heading + body。

约定：
- 跳过 README.md；不加载 knowledge/data/ 下的数据文件；
- expires 为空（None）表示永不过期；effective/expires 兼容 date 与字符串；
- 相关问题的 BM25 得分一般在 5–20，闲聊约 2，因此以 MIN_SCORE=3.0 过滤；
- 查询词命中 tags 时该 chunk 得分 x1.5。

索引在模块级缓存，首次使用（或 FastAPI 启动预热）时构建。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

import frontmatter
import jieba
from rank_bm25 import BM25Okapi

from app.config import BACKEND_DIR

logger = logging.getLogger(__name__)

# 知识库目录（测试可通过 build_index(knowledge_dir=tmp_path) 传入临时目录）
KNOWLEDGE_DIR = BACKEND_DIR / "knowledge"

# 得分低于该阈值的 chunk 丢弃（真实知识库上：相关问题 5–20，无关问题约 2）
MIN_SCORE = 3.0
# 查询词命中 tags 时的加分倍率
TAG_BOOST = 1.5
# 默认返回条数
DEFAULT_K = 3

# 税务专有词：注册进 jieba 自定义词典，避免被切碎（顺序即文档约定顺序）
TAX_TERMS: tuple[str, ...] = (
    "小规模纳税人",
    "一般纳税人",
    "小型微利企业",
    "应纳税所得额",
    "六税两费",
    "进项税额",
    "价税合计",
    "征收率",
    "个体工商户",
    # D4.6 FIX-2：口语税务词（用户常说「开专票」「普票」，不加会切成一个匹配不到的 token）
    "专票",
    "普票",
    "开票",
    "起征点",
    "业务招待费",
)

_INDEX_FILE_GLOB = "*.md"
_SKIPPED_FILENAMES = {"readme.md"}

_tokenizer_ready = False


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Section:
    """政策文档里的一个 `##` 小节。"""

    heading: str
    body: str


@dataclass(frozen=True)
class Doc:
    """一份政策文档（一个 .md 文件），供 /api/knowledge/{doc_id} 使用。"""

    id: str
    title: str
    source: str
    effective: date | None
    expires: date | None
    tags: tuple[str, ...]
    sections: tuple[Section, ...]


@dataclass(frozen=True)
class Chunk:
    """一个检索单元（= 一份政策的一个小节）。

    score 只在 search() 返回时填充（索引缓存里的 chunk 恒为 0）。
    """

    doc_id: str
    title: str
    section: str
    body: str
    source: str
    effective: date | None
    expires: date | None
    tags: tuple[str, ...]
    score: float = 0.0

    @property
    def text(self) -> str:
        """用于索引/展示的完整文本：标题 + 小节标题 + 正文。"""
        return f"{self.title}\n{self.section}\n{self.body}"

    def citation(self) -> dict[str, str]:
        """SSE meta 与 Message.citations 使用的引用结构。"""
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "section": self.section,
            "source": self.source,
        }


@dataclass
class KnowledgeIndex:
    """一次构建出的知识库索引。"""

    docs: tuple[Doc, ...]
    chunks: tuple[Chunk, ...]
    bm25: BM25Okapi | None = None
    tokenized_chunks: tuple[tuple[str, ...], ...] = ()
    docs_by_id: dict[str, Doc] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 分词
# ---------------------------------------------------------------------------


def _ensure_tax_terms() -> None:
    """把税务专有词注册进 jieba（只做一次）。"""
    global _tokenizer_ready
    if _tokenizer_ready:
        return
    # jieba 默认带独立 DEBUG handler，加载词典时会往 stderr 刷屏；调到 WARNING
    jieba.setLogLevel(logging.WARNING)
    for term in TAX_TERMS:
        jieba.add_word(term)
    _tokenizer_ready = True


def tokenize(text: str) -> list[str]:
    """jieba 搜索模式分词，去掉空白与单字标点（保留单字汉字/数字/字母）。"""
    if not text:
        return []
    _ensure_tax_terms()
    tokens: list[str] = []
    for raw in jieba.lcut_for_search(text):
        token = raw.strip()
        if not token:
            continue
        # 单字标点（如 ，。？%、）丢弃；单字汉字（税/免）与字母数字保留
        if len(token) == 1 and not token.isalnum():
            continue
        tokens.append(token)
    return tokens


# ---------------------------------------------------------------------------
# 加载与切块
# ---------------------------------------------------------------------------


def _as_date(value: object) -> date | None:
    """front matter 里的日期可能是 date/datetime/字符串；空值返回 None（=永不过期）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            try:
                return datetime.fromisoformat(text).date()
            except ValueError:
                logger.warning("无法解析政策日期 %r，按未填写处理", text)
                return None
    return None


def _as_text(value: object, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _as_tags(value: object) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        items: Iterable[object] = (value,)
    elif isinstance(value, (list, tuple, set)):
        items = value
    else:
        items = (value,)
    tags: list[str] = []
    for item in items:
        text = _as_text(item)
        if text and text not in tags:
            tags.append(text)
    return tuple(tags)


def _split_sections(content: str) -> list[Section]:
    """按 `## ` 标题切分正文；第一个标题前的内容忽略（政策文件没有导语）。"""
    sections: list[Section] = []
    heading: str | None = None
    body_lines: list[str] = []

    def _flush() -> None:
        nonlocal heading, body_lines
        if heading is not None:
            sections.append(Section(heading=heading, body="\n".join(body_lines).strip()))
        heading = None
        body_lines = []

    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            _flush()
            heading = stripped[3:].strip()
        elif heading is not None:
            body_lines.append(line.rstrip())
    _flush()
    return [section for section in sections if section.heading]


def parse_document(path: Path) -> Doc | None:
    """解析单个政策 .md；缺少 front matter 必需字段时返回 None。"""
    try:
        post = frontmatter.load(path)
    except Exception:  # noqa: BLE001 - 单个坏文件不应拖垮整个知识库
        logger.warning("政策文件解析失败，已跳过：%s", path.name)
        return None

    metadata = post.metadata or {}
    doc_id = _as_text(metadata.get("id"))
    title = _as_text(metadata.get("title"))
    if not doc_id or not title:
        logger.warning("政策文件缺少 id/title，已跳过：%s", path.name)
        return None

    sections = tuple(_split_sections(post.content or ""))
    if not sections:
        logger.warning("政策文件没有任何 ## 小节，已跳过：%s", path.name)
        return None

    return Doc(
        id=doc_id,
        title=title,
        source=_as_text(metadata.get("source")),
        effective=_as_date(metadata.get("effective")),
        expires=_as_date(metadata.get("expires")),
        tags=_as_tags(metadata.get("tags")),
        sections=sections,
    )


def _doc_to_chunks(doc: Doc) -> list[Chunk]:
    return [
        Chunk(
            doc_id=doc.id,
            title=doc.title,
            section=section.heading,
            body=section.body,
            source=doc.source,
            effective=doc.effective,
            expires=doc.expires,
            tags=doc.tags,
        )
        for section in doc.sections
    ]


def load_documents(knowledge_dir: Path | None = None) -> list[Doc]:
    """加载 knowledge_dir 下所有 *.md（跳过 README.md，不递归 data/）。"""
    directory = Path(knowledge_dir) if knowledge_dir is not None else KNOWLEDGE_DIR
    if not directory.is_dir():
        logger.error("知识库目录不存在，检索将返回空结果：%s", directory)
        return []

    docs: list[Doc] = []
    for path in sorted(directory.glob(_INDEX_FILE_GLOB)):
        if path.name.lower() in _SKIPPED_FILENAMES:
            continue
        doc = parse_document(path)
        if doc is not None:
            docs.append(doc)
    return docs


def build_index(knowledge_dir: Path | None = None) -> KnowledgeIndex:
    """加载知识库并构建 BM25 索引（不做缓存，便于测试临时目录）。"""
    _ensure_tax_terms()
    docs = tuple(load_documents(knowledge_dir))
    chunks = tuple(chunk for doc in docs for chunk in _doc_to_chunks(doc))
    tokenized = tuple(tuple(tokenize(chunk.text)) for chunk in chunks)
    bm25 = BM25Okapi(list(tokenized)) if tokenized else None
    index = KnowledgeIndex(
        docs=docs,
        chunks=chunks,
        bm25=bm25,
        tokenized_chunks=tokenized,
        docs_by_id={doc.id: doc for doc in docs},
    )
    logger.info("政策知识库已加载：%d 份政策，%d 个检索片段", len(docs), len(chunks))
    return index


# ---------------------------------------------------------------------------
# 模块级缓存
# ---------------------------------------------------------------------------

_index: KnowledgeIndex | None = None


def get_index() -> KnowledgeIndex:
    """返回模块级缓存的索引；首次调用时构建。"""
    global _index
    if _index is None:
        _index = build_index()
    return _index


def load_index(knowledge_dir: Path | None = None) -> KnowledgeIndex:
    """强制（重新）构建并缓存索引；测试与启动预热用。"""
    global _index
    _index = build_index(knowledge_dir)
    return _index


def reset_index() -> None:
    """清空缓存（测试用）。"""
    global _index
    _index = None


def warmup() -> None:
    """FastAPI 启动时预热索引；知识库异常不阻塞启动。"""
    try:
        get_index()
    except Exception:  # noqa: BLE001 - 检索不可用不应导致整个服务起不来
        logger.exception("政策知识库预热失败，检索将返回空结果")


# ---------------------------------------------------------------------------
# 检索
# ---------------------------------------------------------------------------


def is_expired(chunk: Chunk, *, today: date | None = None) -> bool:
    """expires 为空表示永不过期；expires < 今天才算过期。"""
    if chunk.expires is None:
        return False
    current = today if today is not None else date.today()
    return chunk.expires < current


def search(
    query: str,
    k: int = DEFAULT_K,
    *,
    index: KnowledgeIndex | None = None,
    today: date | None = None,
) -> list[Chunk]:
    """检索最相关的 k 个政策片段。

    - 过滤已过期政策（expires < today）；
    - 丢弃 score < MIN_SCORE 的片段；
    - 查询词命中 chunk.tags 时得分 x TAG_BOOST。
    """
    text = (query or "").strip()
    if not text or k <= 0:
        return []

    kb = index if index is not None else get_index()
    if kb.bm25 is None or not kb.chunks:
        return []

    tokens = tokenize(text)
    if not tokens:
        return []
    token_set = set(tokens)

    scores = kb.bm25.get_scores(tokens)
    ranked: list[tuple[float, int, Chunk]] = []
    for position, chunk in enumerate(kb.chunks):
        if is_expired(chunk, today=today):
            continue
        score = float(scores[position])
        if chunk.tags and token_set.intersection(chunk.tags):
            score *= TAG_BOOST
        if score >= MIN_SCORE:
            ranked.append((score, position, chunk))

    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [replace(chunk, score=score) for score, _, chunk in ranked[:k]]


def get_doc(doc_id: str, *, index: KnowledgeIndex | None = None) -> Doc | None:
    """按 front matter 的 id 取政策原文（供「查看政策原文」抽屉）。"""
    if not doc_id:
        return None
    kb = index if index is not None else get_index()
    return kb.docs_by_id.get(doc_id)
