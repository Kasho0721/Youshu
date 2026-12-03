"""ALGO-4 + D27：收支科目单一来源（收入按行业分类、成本/费用 8 个准则科目 + 业务二级小类）。

- 业务分类（category）是用户在录入/筛选里看到的名字；收入分类按企业行业给出（D27），
  未设置/未知行业回退到通用三类；支出的业务二级小类沿用 ALGO-4；
- 准则科目（subject）是《小企业会计准则》损益类科目；收入分类固定映射到
  主营业务收入 / 其他业务收入 / 营业外收入之一；
- business_tag 只做“主营 / 其他业务 / 营业外 / 不区分”标注，不限制可选范围。

旧数据迁移判定也放在这里（plan_entry_migration），保证迁移脚本与 init_db 用同一套规则。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# 兜底的收入分类（其他 / 未填写行业，以及旧库的通用收入分类）。
INCOME_CATEGORIES: tuple[str, ...] = (
    "主营业务收入",
    "其他业务收入",
    "其他收入",
)

# 与 frontend/src/views/SetupView.vue 的行业选项一致；顺序即收入下拉顺序，第一项是默认值。
# 其他 / 未填写行业回退到 INCOME_CATEGORIES。
INCOME_CATEGORIES_BY_INDUSTRY: dict[str, tuple[str, ...]] = {
    "批发零售": ("商品销售收入", "租赁收入", "其他收入"),
    "餐饮住宿": ("餐饮收入", "住宿收入", "其他收入"),
    "居民服务": ("服务收入", "商品销售收入", "其他收入"),
    "信息技术": ("软件服务", "产品收入", "维护收入", "租赁收入", "其他收入"),
    "制造加工": ("产品销售收入", "加工费收入", "其他收入"),
    "建筑装饰": ("工程收入", "设计服务收入", "其他收入"),
    "运输物流": ("运输收入", "仓储收入", "其他收入"),
    "文化教育": ("培训收入", "服务收入", "其他收入"),
}

# 收入校验的并集（所有行业列表 + 兜底列表，保持首次出现顺序）。
# 改行业后旧收入分类不会失效；新数据仍由用户从当前行业的列表里选。
ALL_INCOME_CATEGORIES: tuple[str, ...] = tuple(
    dict.fromkeys(
        category
        for categories in (INCOME_CATEGORIES, *INCOME_CATEGORIES_BY_INDUSTRY.values())
        for category in categories
    )
)

# ALGO-4 时期「营业外收入」的业务分类叫「其它收入」；D27 统一改名为「其他收入」。
# 别名只用于旧数据迁移和旧行派生科目，不在任何可选列表里。
_LEGACY_INCOME_ALIASES: dict[str, str] = {"其它收入": "其他收入"}


@dataclass(frozen=True)
class Subject:
    """一个准则科目及其业务二级小类。"""

    name: str
    business_tag: str
    description: str
    categories: tuple[str, ...]


# 收入准则科目 → 业务分类（并集，每个分类恰好属于一个科目）。
# 具体企业只显示自己行业列表里的分类，分组由 income_groups_for 过滤得到。
_INCOME_SUBJECT_CATEGORIES: dict[str, tuple[str, ...]] = {
    "主营业务收入": (
        "主营业务收入",
        "商品销售收入",
        "餐饮收入",
        "住宿收入",
        "服务收入",
        "软件服务",
        "产品收入",
        "维护收入",
        "产品销售收入",
        "加工费收入",
        "工程收入",
        "设计服务收入",
        "运输收入",
        "仓储收入",
        "培训收入",
    ),
    "其他业务收入": ("其他业务收入", "租赁收入"),
    "营业外收入": ("其他收入", "其它收入"),
}

INCOME_SUBJECTS: tuple[Subject, ...] = (
    Subject(
        "主营业务收入",
        "主营",
        "销售商品、提供主营服务等日常主营业务收到的钱",
        _INCOME_SUBJECT_CATEGORIES["主营业务收入"],
    ),
    Subject(
        "其他业务收入",
        "其他业务",
        "出租房屋、设备等兼营业务收到的钱",
        _INCOME_SUBJECT_CATEGORIES["其他业务收入"],
    ),
    Subject(
        "营业外收入",
        "营业外",
        "与日常经营没有直接关系的收入，如补贴、资产处置收益",
        _INCOME_SUBJECT_CATEGORIES["营业外收入"],
    ),
)

EXPENSE_SUBJECTS: tuple[Subject, ...] = (
    Subject(
        "主营业务成本",
        "主营",
        "卖主营产品或服务时直接发生的成本，如进货、原材料、外包实施",
        ("采购成本", "生产人工", "外包成本", "直接运输/仓储"),
    ),
    Subject(
        "其他业务成本",
        "其他业务",
        "做兼营业务时直接发生的成本，如出租资产折旧、出租资产维护",
        ("出租资产折旧", "出租资产维护", "其他业务材料"),
    ),
    Subject(
        "税金及附加",
        "主营",
        "城建税、教育费附加、印花税、房产税等小税种（不含增值税和企业所得税）",
        (
            "城建税及附加",
            "印花税",
            "房产税",
            "土地使用税",
            "车船税",
            "其他税费",
        ),
    ),
    Subject(
        "销售费用",
        "主营",
        "为了把东西卖出去花的钱，如广告、客户招待、销售薪酬、运输费",
        (
            "广告宣传",
            "业务招待",
            "餐饮",
            "销售人员薪酬",
            "运输费",
            "销售佣金",
            "其他销售费用",
        ),
    ),
    Subject(
        "管理费用",
        "不区分",
        "公司日常管理开销，如房租、水电、办公用品、行政薪酬、咨询费",
        (
            "人工薪酬",
            "房租物业",
            "水电",
            "办公用品",
            "通讯网络",
            "咨询服务",
            "软件/信息服务采购",
            "折旧摊销",
            "差旅交通",
            "职工福利费",
            "其他",
        ),
    ),
    Subject(
        "财务费用",
        "不区分",
        "跟资金往来有关的费用，如银行手续费、贷款利息、汇兑损失",
        ("银行手续费", "利息支出", "汇兑损益", "其他财务费用"),
    ),
    Subject(
        "营业外支出",
        "营业外",
        "跟日常经营没有直接关系的损失，如罚款、滞纳金、捐赠、资产报废",
        ("罚款滞纳金", "捐赠支出", "资产报废/盘亏", "其他营业外支出"),
    ),
    Subject(
        "所得税费用",
        "不区分",
        "按利润计算并预缴/缴纳的企业所得税",
        ("企业所得税",),
    ),
)

INCOME_CATEGORY_TO_SUBJECT: dict[str, str] = {
    category: subject.name for subject in INCOME_SUBJECTS for category in subject.categories
}
EXPENSE_CATEGORY_TO_SUBJECT: dict[str, str] = {
    category: subject.name for subject in EXPENSE_SUBJECTS for category in subject.categories
}
CATEGORY_TO_SUBJECT: dict[str, str] = {
    **INCOME_CATEGORY_TO_SUBJECT,
    **EXPENSE_CATEGORY_TO_SUBJECT,
}
SUBJECT_BUSINESS_TAG: dict[str, str] = {
    subject.name: subject.business_tag
    for subject in (*INCOME_SUBJECTS, *EXPENSE_SUBJECTS)
}

# 给 Qwen 的分类级提示：同一准则科目下的二级小类光看科目说明无法区分。
CATEGORY_HINTS: dict[str, str] = {
    # ---- 收入分类（兜底三类 + 8 个行业；第一项是行业默认值）----
    "主营业务收入": "主营业务的通用收入分类（未设置行业时使用）",
    "其他业务收入": "兼营业务的通用收入分类（未设置行业时使用）",
    "其他收入": "政府补贴、财政补助、资产处置收益、赔偿、捐赠收入等营业外收入",
    "商品销售收入": "销售商品、货物、库存商品收到的货款",
    "租赁收入": "出租房屋、设备、车辆、仓库等租金",
    "餐饮收入": "提供餐饮、宴席、外卖等服务收到的餐费",
    "住宿收入": "酒店、民宿、客房住宿收入",
    "服务收入": "提供居民服务、文化服务等日常服务收到的钱",
    "软件服务": "软件开发、实施、SaaS 订阅、云服务、平台/系统技术服务",
    "产品收入": "销售软件产品授权、硬件、自产商品、产品货款",
    "维护收入": "维护、维保、保修、技术支持、巡检、按次维修",
    "产品销售收入": "销售自产产品、加工成品收到的货款",
    "加工费收入": "受托加工、来料加工收取的加工费",
    "工程收入": "承接建筑工程、装修工程收到的工程款",
    "设计服务收入": "提供设计、装修设计等服务收到的设计费",
    "运输收入": "运输、配送货物收取的运费",
    "仓储收入": "提供仓库、存货保管服务收取的仓储费",
    "培训收入": "提供培训、课程服务收取的培训费",
    "采购成本": "采购商品、原材料、设备、服务器、配件等实物",
    "生产人工": "生产车间工人工资",
    "外包成本": "外包开发、外包实施项目款",
    "直接运输/仓储": "采购或生产环节的运输、仓储费（不含销售运费）",
    "出租资产折旧": "出租资产计提折旧",
    "出租资产维护": "出租资产维修维护",
    "其他业务材料": "出租业务耗用的材料",
    "城建税及附加": "城建税、教育费附加、地方教育附加",
    "印花税": "合同、账簿印花税",
    "房产税": "自有或出租房产的房产税",
    "土地使用税": "土地使用税",
    "车船税": "车船税",
    "其他税费": "资源税、环保税等其他小税种",
    "广告宣传": "广告投放、推广、宣传",
    "业务招待": "宴请、招待、交际应酬（含餐费、礼品、娱乐）",
    "餐饮": "客户日常用餐、餐费报销（非宴请招待）",
    "销售人员薪酬": "销售人员工资、提成",
    "运输费": "销售商品发生的运费",
    "销售佣金": "支付给销售渠道或个人的佣金",
    "其他销售费用": "展览、样品等其他销售费用",
    "人工薪酬": "行政、管理或未区分人员的工资",
    "房租物业": "办公用房租金、物业费",
    "水电": "办公用水电费",
    "办公用品": "办公用品、文具、耗材",
    "通讯网络": "话费、宽带、流量",
    "咨询服务": "管理咨询、顾问费",
    "软件/信息服务采购": "软件订阅、云服务、信息技术服务（不含硬件采购）",
    "折旧摊销": "办公设备、无形资产折旧摊销",
    "差旅交通": "员工出差机票、火车、住宿",
    "职工福利费": "员工团建、工作餐、福利",
    "其他": "无法判断的日常管理费用",
    "银行手续费": "银行转账、账户手续费",
    "利息支出": "贷款利息",
    "汇兑损益": "汇兑损失或收益",
    "其他财务费用": "现金折扣等其他财务费用",
    "罚款滞纳金": "税务滞纳金、行政罚款",
    "捐赠支出": "公益捐赠",
    "资产报废/盘亏": "固定资产报废、盘亏损失",
    "其他营业外支出": "其他非日常经营损失",
    "企业所得税": "企业所得税预缴、汇算清缴",
}

EXPENSE_CATEGORIES: tuple[str, ...] = tuple(
    category for subject in EXPENSE_SUBJECTS for category in subject.categories
)
ALL_CATEGORIES: tuple[str, ...] = tuple(
    dict.fromkeys((*ALL_INCOME_CATEGORIES, *EXPENSE_CATEGORIES))
)

# 迁移报告里单独列出“业务性质可能判断错”的旧支出分类。
_EXPENSE_CONFIDENCE: dict[str, str] = {
    "人工薪酬": "low",
    "差旅交通": "low",
    "其他": "low",
    "餐饮": "medium",
    "咨询服务": "medium",
    "房租物业": "medium",
    "水电": "medium",
}

def income_categories_for_industry(industry: str) -> tuple[str, ...]:
    """按行业返回收入分类（顺序即下拉顺序，第一项是发票识别默认值）。

    未知或空行业回退到兜底三类；「其他」行业同样走兜底。
    """
    return INCOME_CATEGORIES_BY_INDUSTRY.get(
        (industry or "").strip(), INCOME_CATEGORIES
    )


def income_categories_for(company: Any) -> tuple[str, ...]:
    """按企业行业返回收入分类（company.industry；None/未知行业回退兜底三类）。"""
    return income_categories_for_industry(getattr(company, "industry", "") or "")


def income_groups_for(company: Any) -> tuple[Subject, ...]:
    """该企业的收入分类按准则科目分组：只保留企业列表内的分类，空组省略。"""
    categories = income_categories_for(company)
    groups: list[Subject] = []
    for subject in INCOME_SUBJECTS:
        selected = tuple(
            category
            for category in categories
            if INCOME_CATEGORY_TO_SUBJECT.get(category) == subject.name
        )
        if selected:
            groups.append(
                Subject(
                    subject.name,
                    subject.business_tag,
                    subject.description,
                    selected,
                )
            )
    return tuple(groups)


def categories_for_direction(direction: str) -> tuple[str, ...]:
    """返回该收支方向的合法业务分类（收入为所有行业列表的并集）；未知方向返回空元组。"""
    if direction == "income":
        return ALL_INCOME_CATEGORIES
    if direction == "expense":
        return EXPENSE_CATEGORIES
    return ()


def subjects_for_direction(direction: str) -> tuple[Subject, ...]:
    if direction == "income":
        return INCOME_SUBJECTS
    if direction == "expense":
        return EXPENSE_SUBJECTS
    return ()


def category_subject(category: str) -> Subject | None:
    """按业务分类找准则科目；未知分类返回 None。"""
    subject_name = CATEGORY_TO_SUBJECT.get((category or "").strip())
    if subject_name is None:
        return None
    for subject in (*INCOME_SUBJECTS, *EXPENSE_SUBJECTS):
        if subject.name == subject_name:
            return subject
    return None  # pragma: no cover - 映射与科目表由上面的常量同时生成


def category_subject_name(category: str) -> str:
    return CATEGORY_TO_SUBJECT.get((category or "").strip(), "")


def category_business_tag(category: str) -> str:
    subject = category_subject(category)
    return subject.business_tag if subject is not None else ""


def category_direction(category: str) -> str:
    if category in INCOME_CATEGORY_TO_SUBJECT:
        return "income"
    if category in EXPENSE_CATEGORY_TO_SUBJECT:
        return "expense"
    return ""


def catalog_text(company: Any, direction: str) -> str:
    """给 Qwen 的科目目录（收入只含该企业行业列表；支出沿用 ALGO-4 全量目录）。

    分类级提示用于消歧；收入目录与下拉/校验使用同一份企业列表，模型不会建议别的行业的分类。
    """
    if direction == "income":
        groups = income_groups_for(company)
    else:
        groups = subjects_for_direction(direction)
    lines: list[str] = []
    for subject in groups:
        for category in subject.categories:
            hint = CATEGORY_HINTS.get(category, subject.description)
            lines.append(
                f"- {category}｜{subject.name}｜{subject.business_tag}：{hint}"
            )
    return "\n".join(lines)


@dataclass(frozen=True)
class MigrationDecision:
    category: str
    subject: str
    confidence: str  # high（直接对应）/ low（默认值兜底）
    reason: str


def migrate_income_category(category: str) -> MigrationDecision:
    """D27 收入分类迁移：并集内保留；旧「其它收入」改名；其他一律归主营业务收入。

    不做关键词改判：D18/D18-fix1 的收入分类已丢失业务性质，按行业列表也无法还原，
    统一落到主营业务收入并在迁移报告里列为低把握，交由用户后续在台账里修改。
    """
    old_category = (category or "").strip()
    if old_category in ALL_INCOME_CATEGORIES:
        return MigrationDecision(
            old_category,
            category_subject_name(old_category),
            "high",
            "已是收入分类",
        )
    renamed = _LEGACY_INCOME_ALIASES.get(old_category)
    if renamed is not None:
        return MigrationDecision(
            renamed,
            category_subject_name(renamed),
            "high",
            "旧「其它收入」统一改名为「其他收入」",
        )
    return MigrationDecision(
        "主营业务收入",
        category_subject_name("主营业务收入"),
        "low",
        "旧收入分类无法还原业务性质，统一归入主营业务收入",
    )


def _expense_decision(old_category: str, text: str) -> MigrationDecision:  # noqa: ARG001 - 保留签名便于以后加关键词
    if old_category == "软件服务":
        return MigrationDecision(
            "软件/信息服务采购",
            category_subject_name("软件/信息服务采购"),
            "medium",
            "旧「软件服务」支出改名为「软件/信息服务采购」，避免与收入分类重名",
        )
    if old_category in EXPENSE_CATEGORIES:
        confidence = _EXPENSE_CONFIDENCE.get(old_category, "high")
        reason = {
            "high": "旧业务分类直接对应新二级小类",
            "medium": "旧分类业务性质有歧义，按默认口径归入该二级小类",
            "low": "旧分类无法区分业务性质，按默认口径归入该二级小类",
        }[confidence]
        return MigrationDecision(
            old_category,
            category_subject_name(old_category),
            confidence,
            reason,
        )
    return MigrationDecision(
        "其他",
        category_subject_name("其他"),
        "low",
        "未知支出分类默认按管理费用—其他处理",
    )


def plan_entry_migration(
    direction: str,
    category: str,
    item_summary: str = "",
    note: str = "",
) -> MigrationDecision:
    """计算一条旧台账的分类/科目迁移结果（幂等：已是合法分类时原样保留）。

    收入按 D27 规则（并集内保留 / 旧「其它收入」改名 / 其他归主营业务收入）；
    支出沿用 ALGO-4 的关键词规则（item_summary/note 只给支出用）。
    """
    old_category = (category or "").strip()
    if direction == "income":
        return migrate_income_category(old_category)
    # 支出与方向异常（历史上按支出兜底）都走支出迁移，避免迁移丢数据
    text = f"{item_summary or ''} {note or ''}".lower()
    return _expense_decision(old_category, text)
