"""D31：报销明细（报销明细树 + 映射到 ALGO-4 费用分类）。

数据源：docs/design/expense-taxonomy-standard.md（6 个一级类目，125 个二级，
54 个三级，172 个可选末级）。报销明细只是录入辅助，不替代 ALGO-4 category；
台账仍保存 category；明细与分类的映射固定在本模块。

规则（D31 §1）：
- 销售费用/管理费用下按二级名称映射；三级默认继承二级，差旅费单独处理；
- <其他> 在销售费用下是「其他销售费用」，其余是「其他」；
- 财务费用→各项财务分类；固定资产→折旧摊销（附复核说明）；
- 4 个不可计入费用的末级：财务费用/补贴收入、财务费用/利息收入、
  财务费用/往来款、管理费用/押金。
"""

from __future__ import annotations

from typing import Any

from app.services.categories import EXPENSE_CATEGORIES

# (一级名称, ((二级, None 或三级元组), ...))；一级没有二级元组时自身是可选末级。
_RAW_TREE: tuple[tuple[str, tuple[Any, ...]], ...] = (('财务费用',
  (('主营业务税金及附加', None),
   ('所得税', None),
   ('补贴收入', None),
   ('工本手续费', None),
   ('利息收入', None),
   ('利息支出', None),
   ('信用卡手续费', None),
   ('汇兑损益', None),
   ('其他', None),
   ('往来款', None))),
 ('销售费用',
  (('工资', ('基本工资', '加班工资', '津贴', '佣金', '双薪', '年终奖', '绩效奖')),
   ('社会保险费', ('养老保险', '医疗保险', '工伤保险', '失业保险', '生育保险')),
   ('陈列费', ('包装费', '陈列用品', '橱窗道具', '海报制作费')),
   ('市场费', ('PR活动', '媒介公关', '广告投放', '促销费')),
   ('其他', None),
   ('职工福利费', None),
   ('住房公积金', None),
   ('职工培训费', None),
   ('职工教育经费', None),
   ('工会经费', None),
   ('非货币性福利', None),
   ('其他人事费用', None),
   ('办公费', None),
   ('差旅费', ('机票费', '车船费', '住宿费', '餐饮费', '交通费', '出差补助费', '其他')),
   ('通讯费', None),
   ('网络费', None),
   ('车辆费', None),
   ('水电费', None),
   ('修理费', None),
   ('安保费', None),
   ('劳务费', None),
   ('仓储费', None),
   ('保险费', None),
   ('清洁费', None),
   ('投标费', None),
   ('技术服务费', None),
   ('运输费', None),
   ('销售服务费', None),
   ('业务宣传费', None),
   ('广告费', None),
   ('会议费', None),
   ('招待费', None),
   ('董事会费', None),
   ('审计费', None),
   ('物料消耗', None),
   ('低值易耗品', None),
   ('测试化验加工费', None),
   ('折旧费', None),
   ('无形资产摊销', None),
   ('长期待摊费用', None),
   ('租赁费', None),
   ('物业管理费', None),
   ('交通费', None),
   ('咨询费', None),
   ('设计费', None),
   ('版权费', None),
   ('报关费', None),
   ('诉讼费', None),
   ('公证费', None),
   ('特许使用费', None),
   ('残疾人保障金', None),
   ('服装费', None),
   ('改衣费', None),
   ('洗衣费', None),
   ('商场管理费', None),
   ('辞退福利', None))),
 ('固定资产', ()),
 ('货品采购', ()),
 ('管理费用',
  (('住房公积金', None),
   ('职工培训费', None),
   ('职工教育经费', None),
   ('工会经费', None),
   ('非货币性福利', None),
   ('其他人事费用', None),
   ('办公费', None),
   ('差旅费', ('机票费', '车船费', '住宿费', '餐饮费', '交通费', '出差补助费', '其他')),
   ('通讯费', None),
   ('网络费', None),
   ('车辆费', None),
   ('水电费', None),
   ('修理费', None),
   ('安保费', None),
   ('劳务费', None),
   ('仓储费', None),
   ('保险费', None),
   ('清洁费', None),
   ('投标费', None),
   ('技术服务费', None),
   ('运输费', None),
   ('销售服务费', None),
   ('业务宣传费', None),
   ('广告费', None),
   ('会议费', None),
   ('招待费', None),
   ('董事会费', None),
   ('审计费', None),
   ('物料消耗', None),
   ('低值易耗品', None),
   ('测试化验加工费', None),
   ('折旧费', None),
   ('无形资产摊销', None),
   ('长期待摊费用摊销', None),
   ('租赁费', None),
   ('物业管理费', None),
   ('研发支出结转', None),
   ('交通费', None),
   ('咨询费', None),
   ('设计费', None),
   ('版权费', None),
   ('报关费', None),
   ('诉讼费', None),
   ('公证费', None),
   ('特许使用费', None),
   ('残疾人保障金', None),
   ('服装费', None),
   ('改衣费', None),
   ('洗衣费', None),
   ('商场管理费', None),
   ('辞退福利', None),
   ('工资', ('基本工资', '加班工资', '津贴', '佣金', '双薪', '年终奖', '绩效奖')),
   ('社会保险费', ('失业保险', '生育保险', '养老保险', '医疗保险', '工伤保险')),
   ('陈列费', ('陈列用品', '橱窗道具', '海报制作费', '包装费')),
   ('市场费', ('PR活动', '媒介公关', '广告投放', '促销费')),
   ('包装费', None),
   ('其他', None),
   ('押金', None),
   ('职工福利费', None))),
 ('随手记费用', ()))

# 一级直接可选的单层类目
_L1_SINGLE_CATEGORIES: dict[str, str] = {
    "固定资产": "折旧摊销",
    "货品采购": "采购成本",
    "随手记费用": "其他",
}

_EXCLUDED_REASONS: dict[str, str] = {
    "财务费用/补贴收入": "这是收入，请记为收入",
    "财务费用/利息收入": "这是收入，请记为收入",
    "财务费用/往来款": "不是费用，不计入台账",
    "管理费用/押金": "不是费用，不计入台账",
}

_NOTES: dict[str, str] = {
    "固定资产": "固定资产按折旧或一次性扣除处理，请与会计确认",
}

_FINANCIAL_L2: dict[str, str] = {
    "主营业务税金及附加": "城建税及附加",
    "所得税": "企业所得税",
    "工本手续费": "银行手续费",
    "信用卡手续费": "银行手续费",
    "利息支出": "利息支出",
    "汇兑损益": "汇兑损益",
    "其他": "其他财务费用",
}

_SALARY_L2 = frozenset(
    {"工资", "社会保险费", "住房公积金", "其他人事费用", "辞退福利"}
)
_BENEFIT_L2 = frozenset({"职工福利费", "非货币性福利"})
_OTHER_L2 = frozenset(
    {
        "职工培训费",
        "职工教育经费",
        "工会经费",
        "修理费",
        "劳务费",
        "保险费",
        "会议费",
        "董事会费",
        "测试化验加工费",
        "研发支出结转",
        "特许使用费",
        "残疾人保障金",
        "服装费",
        "改衣费",
        "洗衣费",
        "包装费",
        "其他",
    }
)


def _other_category(level1: str) -> str:
    """<其他>：销售费用下用「其他销售费用」，其余用「其他」。"""
    return "其他销售费用" if level1 == "销售费用" else "其他"


def _map_leaf(path: str) -> str | None:
    parts = path.split("/")
    level1 = parts[0]
    if len(parts) == 1:
        return _L1_SINGLE_CATEGORIES.get(level1)
    level2 = parts[1]
    level3 = parts[2] if len(parts) > 2 else None

    if path in _EXCLUDED_REASONS:
        return None
    if level1 == "财务费用":
        return _FINANCIAL_L2.get(level2)
    if level1 not in ("销售费用", "管理费用"):
        return None

    if level2 in _SALARY_L2:
        return "销售人员薪酬" if level1 == "销售费用" else "人工薪酬"
    if level2 in _BENEFIT_L2:
        return "职工福利费"
    if level2 in _OTHER_L2:
        return _other_category(level1)
    if level2 == "差旅费":
        return "餐饮" if level3 == "餐饮费" else "差旅交通"
    if level2 in ("办公费", "物料消耗", "低值易耗品"):
        return "办公用品"
    if level2 in ("交通费", "车辆费"):
        return "差旅交通"
    if level2 in ("通讯费", "网络费"):
        return "通讯网络"
    if level2 == "水电费":
        return "水电"
    if level2 in ("租赁费", "物业管理费", "商场管理费", "安保费", "清洁费"):
        return "房租物业"
    if level2 == "招待费":
        return "业务招待"
    if level2 in ("广告费", "业务宣传费", "陈列费", "市场费"):
        return "广告宣传"
    if level2 in ("运输费", "仓储费", "报关费"):
        return "运输费"
    if level2 in ("销售服务费", "投标费"):
        return "其他销售费用"
    if level2 in ("技术服务费", "版权费"):
        return "软件/信息服务采购"
    if level2 in ("咨询费", "审计费", "诉讼费", "公证费", "设计费"):
        return "咨询服务"
    if level2 in ("折旧费", "无形资产摊销", "长期待摊费用", "长期待摊费用摊销"):
        return "折旧摊销"
    return None


def _leaf(path: str, name: str, level: int) -> dict[str, Any]:
    excluded = _EXCLUDED_REASONS.get(path)
    category = None if excluded else _map_leaf(path)
    if excluded is None and category is None:
        raise RuntimeError(f"报销明细没有映射到费用分类：{path}")
    if category is not None and category not in EXPENSE_CATEGORIES:
        raise RuntimeError(f"报销明细映射到未知费用分类：{path} -> {category}")
    return {
        "name": name,
        "path": path,
        "level": level,
        "selectable": excluded is None,
        "excluded_reason": excluded,
        "category": category,
        "note": _NOTES.get(path),
        "children": [],
    }


def _parent(name: str, path: str, level: int, children: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": name,
        "path": path,
        "level": level,
        "selectable": False,
        "excluded_reason": None,
        "category": None,
        "note": None,
        "children": children,
    }


def _build_tree() -> tuple[list[dict[str, Any]], tuple[str, ...], int, int]:
    roots: list[dict[str, Any]] = []
    leaves: list[str] = []
    level2_count = 0
    level3_count = 0
    for level1, level2s in _RAW_TREE:
        if not level2s:
            leaves.append(level1)
            roots.append(_leaf(level1, level1, 1))
            continue
        children: list[dict[str, Any]] = []
        for level2, level3s in level2s:
            level2_count += 1
            path2 = f"{level1}/{level2}"
            if level3s is None:
                leaves.append(path2)
                children.append(_leaf(path2, level2, 2))
                continue
            level3_children: list[dict[str, Any]] = []
            for level3 in level3s:
                level3_count += 1
                path3 = f"{path2}/{level3}"
                leaves.append(path3)
                level3_children.append(_leaf(path3, level3, 3))
            children.append(_parent(level2, path2, 2, level3_children))
        roots.append(_parent(level1, level1, 1, children))
    return roots, tuple(leaves), level2_count, level3_count


REIMBURSEMENT_TREE, REIMBURSEMENT_LEAVES, _LEVEL2_COUNT, _LEVEL3_COUNT = _build_tree()
_LEAF_CATEGORY: dict[str, str] = {}
REIMBURSEMENT_NOTES: dict[str, str] = dict(_NOTES)


def _iter_nodes(nodes: list[dict[str, Any]]):
    for node in nodes:
        yield node
        yield from _iter_nodes(node["children"])


for _root in REIMBURSEMENT_TREE:
    for _node in _iter_nodes([_root]):
        if _node["selectable"] and _node["excluded_reason"] is None:
            _LEAF_CATEGORY[_node["path"]] = _node["category"]

assert len(REIMBURSEMENT_TREE) == 6
assert len(REIMBURSEMENT_LEAVES) == 172
assert _LEVEL2_COUNT == 125
assert _LEVEL3_COUNT == 54


def category_for_detail(path: str) -> str | None:
    """报销明细末级 → ALGO-4 费用分类；不可计入/不是末级时返回 None。"""
    return _LEAF_CATEGORY.get(path)


def excluded_reason(path: str) -> str | None:
    """不可计入费用的末级返回中文原因；其他路径返回 None。"""
    return _EXCLUDED_REASONS.get(path)


def detail_note(path: str) -> str | None:
    """末级的复核说明（目前只有固定资产）。"""
    return _NOTES.get(path)
