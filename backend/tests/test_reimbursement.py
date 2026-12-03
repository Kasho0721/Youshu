"""D31：报销明细树/映射单元测试（虚构数据，仅校验设计文档结构）。"""

from __future__ import annotations

import pytest

from app.services.categories import EXPENSE_CATEGORIES
from app.services.reimbursement import (
    REIMBURSEMENT_LEAVES,
    REIMBURSEMENT_TREE,
    category_for_detail,
    detail_note,
    excluded_reason,
)

EXCLUDED = {
    "财务费用/补贴收入": "这是收入，请记为收入",
    "财务费用/利息收入": "这是收入，请记为收入",
    "财务费用/往来款": "不是费用，不计入台账",
    "管理费用/押金": "不是费用，不计入台账",
}


def _walk(nodes):
    for node in nodes:
        yield node
        yield from _walk(node["children"])


def test_tree_counts_and_shape():
    assert [root["name"] for root in REIMBURSEMENT_TREE] == [
        "财务费用",
        "销售费用",
        "固定资产",
        "货品采购",
        "管理费用",
        "随手记费用",
    ]
    nodes = list(_walk(REIMBURSEMENT_TREE))
    level2 = [node for node in nodes if node["level"] == 2]
    level3 = [node for node in nodes if node["level"] == 3]
    leaves = [node for node in nodes if node["selectable"]]
    assert len(nodes) == 6 + 125 + 54
    assert len(level2) == 125
    assert len(level3) == 54
    assert len(REIMBURSEMENT_LEAVES) == 172
    assert len(set(REIMBURSEMENT_LEAVES)) == 172
    assert len(leaves) == 168  # 172 末级 - 4 个不可计入
    for node in nodes:
        assert node["path"].endswith(node["name"])
        if node["selectable"]:
            assert node["children"] == []
            assert node["level"] in (1, 2, 3)
        elif node["excluded_reason"] is not None:
            assert node["children"] == []
            assert node["category"] is None
        else:
            assert node["children"]
            assert node["category"] is None


def test_excluded_leaves_exact():
    found = {
        path: excluded_reason(path)
        for path in REIMBURSEMENT_LEAVES
        if excluded_reason(path) is not None
    }
    assert found == EXCLUDED
    for path in EXCLUDED:
        node = next(node for node in _walk(REIMBURSEMENT_TREE) if node["path"] == path)
        assert node["selectable"] is False
        assert node["category"] is None
        assert node["excluded_reason"] == EXCLUDED[path]
        assert category_for_detail(path) is None


def test_every_nonexcluded_leaf_maps_to_current_expense_category():
    mapped = 0
    for path in REIMBURSEMENT_LEAVES:
        if excluded_reason(path) is not None:
            continue
        category = category_for_detail(path)
        assert category is not None, path
        assert category in EXPENSE_CATEGORIES, (path, category)
        mapped += 1
    assert mapped == 168


@pytest.mark.parametrize(
    ("path", "category"),
    [
        ("销售费用/招待费", "业务招待"),
        ("管理费用/招待费", "业务招待"),
        ("销售费用/差旅费/餐饮费", "餐饮"),
        ("管理费用/差旅费/餐饮费", "餐饮"),
        ("销售费用/差旅费/住宿费", "差旅交通"),
        ("管理费用/差旅费/住宿费", "差旅交通"),
        ("销售费用/工资/基本工资", "销售人员薪酬"),
        ("管理费用/工资/基本工资", "人工薪酬"),
        ("销售费用/社会保险费/养老保险", "销售人员薪酬"),
        ("管理费用/社会保险费/养老保险", "人工薪酬"),
        ("销售费用/其他", "其他销售费用"),
        ("管理费用/其他", "其他"),
        ("销售费用/职工福利费", "职工福利费"),
        ("财务费用/所得税", "企业所得税"),
        ("财务费用/利息支出", "利息支出"),
        ("货品采购", "采购成本"),
        ("随手记费用", "其他"),
    ],
)
def test_spot_mappings(path, category):
    assert category_for_detail(path) == category


def test_fixed_asset_mapping_and_note():
    assert category_for_detail("固定资产") == "折旧摊销"
    note = detail_note("固定资产") or ""
    assert "折旧" in note and "会计" in note


def test_non_leaf_and_unknown_paths_have_no_category():
    assert category_for_detail("管理费用/差旅费") is None
    assert category_for_detail("不存在的路径") is None
    assert excluded_reason("管理费用/差旅费") is None
    assert detail_note("管理费用/差旅费") is None
