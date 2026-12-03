"""政策检索测试：使用真实 backend/knowledge 内容 + 临时目录构造过期政策。

不访问网络、不改动知识库文件。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import frontmatter
import pytest

from app.config import BACKEND_DIR
from app.services import retrieval

KNOWLEDGE_DIR = BACKEND_DIR / "knowledge"


def _knowledge_files() -> list[Path]:
    """真实知识库文件（knowledge/*.md，排除 README；不递归 data/）。"""
    return [
        path
        for path in sorted(KNOWLEDGE_DIR.glob("*.md"))
        if path.name.lower() != "readme.md"
    ]


def _load_expected_doc_ids() -> set[str]:
    """从 knowledge/*.md 的 front matter 动态读取政策 id，避免知识库扩容后测试失效。"""
    doc_ids: set[str] = set()
    for path in _knowledge_files():
        doc_id = str(frontmatter.load(path).metadata.get("id", "")).strip()
        assert doc_id, f"{path.name} 缺少 front matter id"
        doc_ids.add(doc_id)
    return doc_ids


def _load_expected_chunk_count() -> int:
    """动态统计 ## 小节总数（= 检索 chunk 数）。"""
    total = 0
    for path in _knowledge_files():
        content = frontmatter.load(path).content or ""
        total += sum(
            1 for line in content.splitlines() if line.strip().startswith("## ")
        )
    return total


REAL_DOC_IDS = _load_expected_doc_ids()
REAL_CHUNK_COUNT = _load_expected_chunk_count()


@pytest.fixture(scope="module")
def real_index():
    return retrieval.build_index()


def _write_policy(
    directory: Path,
    filename: str,
    *,
    doc_id: str,
    title: str,
    expires: str = "",
    tags: tuple[str, ...] = (),
    heading: str = "测试小节",
    body: str = "测试正文",
) -> None:
    """在临时目录写一份带 front matter 的政策文件。"""
    tag_text = ", ".join(tags)
    (directory / filename).write_text(
        (
            "---\n"
            f"id: {doc_id}\n"
            f"title: {title}\n"
            "source: 测试来源\n"
            "effective: 2020-01-01\n"
            f"expires: {expires}\n"
            f"tags: [{tag_text}]\n"
            "---\n"
            f"## {heading}\n"
            f"{body}\n"
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 真实知识库：验收问句
# ---------------------------------------------------------------------------


def test_small_scale_quarter_threshold_query_hits_vat_small_threshold(real_index):
    results = retrieval.search(
        "小规模纳税人季度销售额多少以内免增值税？", index=real_index
    )
    assert results, "该问题应命中政策"
    assert results[0].doc_id == "vat-small-threshold"


def test_entertainment_expense_query_hits_eit_expense_deduction(real_index):
    results = retrieval.search("业务招待费能扣多少", index=real_index)
    assert results, "该问题应命中政策"
    assert results[0].doc_id == "eit-expense-deduction"


def test_golf_special_invoice_query_hits_vat_input_nondeductible(real_index):
    results = retrieval.search("请客户打高尔夫的专票能抵扣吗", index=real_index)
    assert results, "该问题应命中政策"
    assert results[0].doc_id == "vat-input-nondeductible"


def test_colloquial_open_special_invoice_query_hits_vat_small_threshold(real_index):
    # D4.6 FIX-2：口语「专票/开票」已注册进 jieba 词典，并通过 tags 加权命中起征点政策
    results = retrieval.search("能开专票吗", index=real_index)
    assert results, "该问题应命中政策"
    assert results[0].doc_id == "vat-small-threshold"


def test_general_vs_special_invoice_query_hits_digital_invoice(real_index):
    # D4.6 FIX-2：普票/专票是口语词，top1 应为数电发票政策（普通发票和专用发票的区别）
    results = retrieval.search("普票和专票有什么区别", index=real_index)
    assert results, "该问题应命中政策"
    assert results[0].doc_id == "digital-invoice"


def test_wage_withholding_query_hits_iit_wage_withholding(real_index):
    # D4.7：新增政策文件（员工工资代扣个税）
    results = retrieval.search("员工工资要代扣个税吗", index=real_index)
    assert results, "该问题应命中政策"
    assert results[0].doc_id == "iit-wage-withholding"


def test_red_letter_query_hits_invoice_red_letter(real_index):
    # D4.7：新增政策文件（发票开错红冲）
    results = retrieval.search("发票开错了怎么红冲", index=real_index)
    assert results, "该问题应命中政策"
    assert results[0].doc_id == "invoice-red-letter"


def test_off_topic_query_returns_empty(real_index):
    # 「怎么申请美国绿卡」与财税无关：最高分约 2 分，低于 MIN_SCORE=3，应返回空
    assert retrieval.search("怎么申请美国绿卡", index=real_index) == []


def test_search_drops_scores_below_min_and_honours_k(real_index):
    results = retrieval.search("小规模纳税人", k=2, index=real_index)
    assert len(results) <= 2
    assert all(chunk.score >= retrieval.MIN_SCORE for chunk in results)
    # 结果按得分降序
    assert [chunk.score for chunk in results] == sorted(
        (chunk.score for chunk in results), reverse=True
    )


def test_empty_query_returns_empty(real_index):
    assert retrieval.search("", index=real_index) == []
    assert retrieval.search("   ", index=real_index) == []
    assert retrieval.search("小规模纳税人", k=0, index=real_index) == []


# ---------------------------------------------------------------------------
# README / 文档加载
# ---------------------------------------------------------------------------


def test_readme_is_not_loaded(real_index):
    loaded_ids = {doc.id for doc in real_index.docs}
    assert loaded_ids == REAL_DOC_IDS
    # README 的正文不应出现在任何检索片段里
    all_body = "\n".join(chunk.body for chunk in real_index.chunks)
    assert "The retrieval source for tax Q&A" not in all_body
    assert "Policy knowledge base" not in all_body


def test_each_doc_is_split_into_sections(real_index):
    # 数量从 knowledge/*.md 动态读取，知识库扩容后不需要改测试
    assert len(real_index.docs) == len(REAL_DOC_IDS)
    assert len(real_index.chunks) == REAL_CHUNK_COUNT
    for doc in real_index.docs:
        assert doc.sections, f"{doc.id} 至少应有一个小节"
        for section in doc.sections:
            assert section.heading
            assert section.body


def test_get_doc_returns_sections_and_none_for_unknown(real_index):
    doc = retrieval.get_doc("vat-small-threshold", index=real_index)
    assert doc is not None
    assert doc.id == "vat-small-threshold"
    assert doc.title.startswith("小规模纳税人增值税起征点")
    assert doc.effective == date(2026, 1, 1)
    assert doc.expires == date(2027, 12, 31)
    assert len(doc.sections) == 4
    assert doc.sections[0].heading == "起征点标准"

    # 空 expires = 永不过期：解析为 None
    permanent = retrieval.get_doc("vat-input-nondeductible", index=real_index)
    assert permanent is not None
    assert permanent.expires is None

    assert retrieval.get_doc("no-such-policy", index=real_index) is None


# ---------------------------------------------------------------------------
# 过期过滤（tmp_path 临时知识库）
# ---------------------------------------------------------------------------


def test_expired_policy_is_filtered_out(tmp_path, monkeypatch):
    body = "小规模纳税人季度销售额未达到起征点免征增值税"
    _write_policy(
        tmp_path,
        "expired.md",
        doc_id="expired-policy",
        title="已过期政策",
        expires="2020-01-01",
        body=body,
    )
    _write_policy(
        tmp_path,
        "valid.md",
        doc_id="valid-policy",
        title="有效政策",
        expires="2099-12-31",
        body=body,
    )
    for index in (1, 2, 3):
        _write_policy(
            tmp_path,
            f"filler-{index}.md",
            doc_id=f"filler-{index}",
            title=f"无关政策{index}",
            expires="2099-12-31",
            body=f"数电发票报销流程说明第{index}版",
        )

    index = retrieval.build_index(tmp_path)
    assert {doc.id for doc in index.docs} == {
        "expired-policy",
        "valid-policy",
        "filler-1",
        "filler-2",
        "filler-3",
    }

    # 把阈值降到 0，确保「有没有结果」只由过期过滤决定
    monkeypatch.setattr(retrieval, "MIN_SCORE", 0.0)
    results = retrieval.search(
        "小规模纳税人季度销售额未达到起征点免征增值税",
        k=10,
        index=index,
        today=date(2026, 10, 18),
    )
    doc_ids = {chunk.doc_id for chunk in results}
    assert "valid-policy" in doc_ids
    assert "expired-policy" not in doc_ids


def test_blank_expires_is_never_filtered(tmp_path):
    _write_policy(
        tmp_path,
        "permanent.md",
        doc_id="permanent-policy",
        title="长期有效政策",
        expires="",
        body="小规模纳税人季度销售额未达到起征点免征增值税",
    )
    for number in (1, 2, 3):
        _write_policy(
            tmp_path,
            f"filler-{number}.md",
            doc_id=f"filler-{number}",
            title=f"无关政策{number}",
            expires="2099-12-31",
            body=f"数电发票报销流程说明第{number}版",
        )
    index = retrieval.build_index(tmp_path)
    assert retrieval.get_doc("permanent-policy", index=index).expires is None


# ---------------------------------------------------------------------------
# 分词 / 日期解析 / 标签加权 / 缓存
# ---------------------------------------------------------------------------


def test_tokenize_registers_tax_terms_and_drops_single_punctuation():
    tokens = retrieval.tokenize("小规模纳税人，季度销售额？")
    assert "小规模纳税人" in tokens
    assert "季度" in tokens
    assert "销售额" in tokens
    # 单字标点被丢弃
    assert "，" not in tokens
    assert "？" not in tokens


def test_as_date_handles_date_and_string_and_blank():
    assert retrieval._as_date(date(2027, 12, 31)) == date(2027, 12, 31)
    assert retrieval._as_date("2027-12-31") == date(2027, 12, 31)
    assert retrieval._as_date("") is None
    assert retrieval._as_date(None) is None


def test_tag_hit_multiplies_score_by_15(tmp_path, monkeypatch):
    _write_policy(
        tmp_path,
        "tagged.md",
        doc_id="tagged-policy",
        title="标签政策",
        expires="2099-12-31",
        tags=("小规模纳税人", "增值税"),
        body="小规模纳税人季度销售额免税相关规定",
    )
    for number in (1, 2, 3):
        _write_policy(
            tmp_path,
            f"filler-{number}.md",
            doc_id=f"filler-{number}",
            title=f"无关政策{number}",
            expires="2099-12-31",
            body=f"数电发票报销流程说明第{number}版",
        )
    index = retrieval.build_index(tmp_path)
    monkeypatch.setattr(retrieval, "MIN_SCORE", 0.0)

    monkeypatch.setattr(retrieval, "TAG_BOOST", 1.0)
    base_results = retrieval.search("小规模纳税人 增值税", k=10, index=index)
    base = {chunk.doc_id: chunk.score for chunk in base_results}["tagged-policy"]
    assert base > 0

    monkeypatch.setattr(retrieval, "TAG_BOOST", 1.5)
    boosted_results = retrieval.search("小规模纳税人 增值税", k=10, index=index)
    boosted = {chunk.doc_id: chunk.score for chunk in boosted_results}["tagged-policy"]
    assert boosted == pytest.approx(base * 1.5)


def test_index_is_cached_at_module_level(real_index):
    retrieval.reset_index()
    first = retrieval.get_index()
    second = retrieval.get_index()
    assert first is second
    assert {doc.id for doc in first.docs} == REAL_DOC_IDS
    # 恢复缓存，避免影响其它用例
    retrieval.load_index()
