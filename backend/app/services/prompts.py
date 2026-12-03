"""财税问答 Prompt 拼装（D4.8 / D40-1）。

system prompt 按「稳定 → 变化」排列，便于服务端 prompt cache 命中：
角色 → 【回答规则】 → 【政策依据】（路由选中的每份文档的全部小节）→
【企业资料】 → 【经营数据摘要】（可选）→ 今天日期。

D40-1：
- 「最近 6 条历史」不再拼进 system prompt，改为独立的 user/assistant messages，
  放在当前问题之前；system prompt 因此只剩相对稳定的内容；
- 新增【经营数据摘要】（chat_context 用台账聚合出的数字）与配套规则：
  涉及本企业收入、支出、税额、申报时只能使用摘要或工具返回的数字。

D4.8：
- FIX-2.2：有政策依据时，涉及金额/税额的计算必须调用计算工具（Python 计算，模型只负责选工具）；
- FIX-3：用户描述与企业资料不一致时要同时说明两种情况，并提醒更新「企业设置」；
- FIX-4：general 回答把长度要求放到规则②最前，并在 chat.py 里配 max_tokens=400。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Sequence

from app.models import Company
from app.services.company_tier import CITY_TIER_LABELS, company_city_tier
from app.services.retrieval import Doc
from app.services.vat_period import VAT_PERIOD_LABELS, vat_judging_period

ROLE = "你是「小企有数」的财税助手，服务中国小微企业主。用通俗中文回答，先给结论再解释。不要寒暄，不要复述问题，不要在结尾总结或问\"还有什么可以帮你\"。"

_TAXPAYER_TYPE_LABELS = {
    "small": "小规模纳税人",
    "general": "一般纳税人",
}

_NO_POLICY_TEXT = "（本次未检索到相关政策依据，按【回答规则】②处理）"

# 规则①③④⑤ 固定；规则②按「有没有政策依据」二选一（D4.7 第 3 节）
_RULES_HEAD = (
    "① 有政策依据时，优先依据下面的政策原文回答；引用数字、比例、期限必须与依据完全一致，"
    "不得改写，也不能凭空编造。\n"
)
_RULE_2_POLICY = (
    "② 如果提供的政策原文没有覆盖用户问的具体点，可以补充一般性说明，但必须先写"
    "「（政策原文没写到，以下是一般做法）」，不得编造政策文号、条号或不确定的金额。\n"
)
_RULE_2_GENERAL = (
    "② 回答不超过200字（长度要求最优先）。当前没有政策依据："
    "如果问题涉及税、发票、社保、工资或经营，用一般性说明回答，"
    "不要编造文号、条号或不确定的金额；"
    "本企业的收入、支出、税额、申报情况等问题都属于财税范围，应结合【经营数据摘要】回答，"
    "不要回复「这个我答不了」；"
    "如果问题与财税无关（例如绿卡、天气），回答"
    "「这个我答不了，可以问我税、发票、社保或者你自己的账。」\n"
)
# D40-4：无政策依据但明确问本企业已录入的数据时，用 200 字数据版规则②
_RULE_2_DATA = (
    "② 本次问题与本企业已录入的数据有关，用工具结果和【经营数据摘要】回答，"
    "回答控制在200字以内；涉及政策的部分只做一般性说明，不要编造文号、条号。\n"
)
_RULES_TAIL = (
    "③ 能一两句说清就一两句；最多200字，用户要求详细解释时除外。\n"
    "④ 使用 Markdown 排版，关键金额、税率用 **加粗** 突出。\n"
    "⑤ 结尾不要写“仅供参考”“以税务机关为准”“具体以……为准”之类的话（前端会统一添加）。"
)
# FIX-2.2：有政策依据时涉及金额/税额计算必须调用计算工具（仅 policy 路径提供 tools）
_RULE_TOOLS = (
    "⑥ 涉及金额、税额的计算必须调用计算工具，回答中的数字以工具返回为准，不要自己心算；"
    "回答只给结论和关键数字；用户问\"怎么算的\"时再列出工具返回的 steps。"
    "调用计算工具前，先把所有金额统一换算成元（例如 368 万写成 3680000）；"
    "最终回答中的金额用元表示（如 204,800 元），不要用万元代替元。"
)
# FIX-3：用户描述与企业资料不一致时同时说明两种情况，并提醒更新企业资料（policy/general 都生效）
_RULE_CONFLICT_TEMPLATE = (
    "{number} 用户描述与企业资料不一致时，要同时说明两种情况"
    "（按企业资料登记的行业……；如果实际主营业务是……则……），"
    "并提醒用户到「企业设置」更新资料。"
)
# D40-1：涉及本企业自身数据时只能引用摘要/工具结果（禁止编造或跨期推算）
_RULE_DATA_ONLY = (
    "涉及本企业的收入、支出、税额、申报情况时，只能使用【经营数据摘要】或工具返回的数字，"
    "不要自己编造或推算其他期间的数字；摘要里没有的，请说明并引导用户到「台账」查看或补录。"
)
# D40-4：有数据查询工具时，要求模型先查工具而不是猜数
_RULE_DATA_TOOLS = (
    "需要本企业的明细、其他期间的数字或税额估算时，调用数据查询工具，不要猜测；"
    "工具按条件查不到记录时（结果带 hint），先放宽条件再查一次；"
    "仍查不到时说明「按××条件未查到」，不要断言金额为 0 或「没有花费」；"
    "工具报错时如实说明，并引导用户到「台账」补录。"
    "提到工具结果里的某一笔具体账目时，在该句末尾写上它的 ref，例如「…1,908.00 元 [L12]」；"
    "只写工具结果里出现过的 ref，一个回答最多 10 个；不要写发票号码或税号。"
)
# 规则编号按追加顺序取圈号（has_data_tools 的规则接在现有最后一条之后）
_CIRCLED_NUMBERS = "①②③④⑤⑥⑦⑧⑨⑩"

SUGGESTION_SYSTEM = (
    "你是财税问答助手。根据用户的问题和助手刚才的回答，生成 3 个用户可能想继续追问的问题，"
    "每个不超过 12 个字，口语化、不要编号。只输出 JSON 对象："
    '{"items": ["问题1", "问题2", "问题3"]}'
)


def build_rules(
    has_policy: bool,
    *,
    has_data_tools: bool = False,
    data_question: bool = False,
) -> str:
    """回答规则：有/无政策依据的规则②（数据问题另有 200 字版）+ 冲突处理 +
    企业数据规则（+ policy 的工具规则 / 数据查询工具规则）。"""
    if has_policy:
        rule_2 = _RULE_2_POLICY
    elif data_question:
        rule_2 = _RULE_2_DATA
    else:
        rule_2 = _RULE_2_GENERAL
    rules = [
        _RULES_HEAD.rstrip("\n"),
        rule_2.rstrip("\n"),
        _RULES_TAIL.rstrip("\n"),
    ]
    if has_policy:
        rules.append(_RULE_TOOLS)
        rules.append(_RULE_CONFLICT_TEMPLATE.format(number="⑦"))
        rules.append(f"⑧ {_RULE_DATA_ONLY}")
    else:
        rules.append(_RULE_CONFLICT_TEMPLATE.format(number="⑥"))
        rules.append(f"⑦ {_RULE_DATA_ONLY}")
    if has_data_tools:
        # _RULES_TAIL 一个字符串里包含 ③④⑤ 三条规则，所以圈号要 +2
        number = _CIRCLED_NUMBERS[len(rules) + 2]
        rules.append(f"{number} {_RULE_DATA_TOOLS}")
    return "\n".join(rules)


def _format_today(today: date | None = None) -> str:
    current = today if today is not None else date.today()
    return f"{current.year}年{current.month}月{current.day}日"


def _format_company(company: Company) -> str:
    label = _TAXPAYER_TYPE_LABELS.get(company.taxpayer_type, company.taxpayer_type or "未填写")
    city_tier = CITY_TIER_LABELS[company_city_tier(company)]
    vat_period = VAT_PERIOD_LABELS[vat_judging_period(company)]
    return (
        "【企业资料】\n"
        f"企业简称：{company.short_name or company.name or '未填写'}\n"
        f"纳税人类型：{label}\n"
        f"所属行业：{company.industry or '未填写'}\n"
        f"所在地区：{company.region or '未填写'}\n"
        f"企业所在地类型：{city_tier}\n"
        f"增值税申报周期：{vat_period}"
    )


def _format_policies(docs: Sequence[Doc]) -> str:
    """每份文档输出全部 ## 小节（不再只放命中的单个 chunk）。"""
    if not docs:
        return f"【政策依据】\n{_NO_POLICY_TEXT}"
    lines: list[str] = ["【政策依据】"]
    for index, doc in enumerate(docs, start=1):
        expires = doc.expires.isoformat() if doc.expires else "长期有效"
        source = doc.source or "政策原文"
        lines.append(f"【依据{index}】{doc.title}（{source}，有效期至{expires}）")
        for section in doc.sections:
            lines.append(f"## {section.heading}")
            lines.append(section.body)
    return "\n".join(lines)


def _history_content(message: object) -> tuple[str, str] | None:
    """取历史消息的 (role, content)；空内容返回 None（D40-1：历史改走 messages）。"""
    if isinstance(message, Mapping):
        role = str(message.get("role") or "")
        content = str(message.get("content") or "")
    else:
        role = str(getattr(message, "role", "") or "")
        content = str(getattr(message, "content", "") or "")
    if not content.strip():
        return None
    return ("assistant" if role == "assistant" else "user", content)


def build_system_prompt(
    company: Company,
    docs: Sequence[Doc],
    *,
    data_summary: str | None = None,
    today: date | None = None,
    has_data_tools: bool = False,
    data_question: bool = False,
) -> str:
    """拼装 system prompt：稳定内容在前（角色/规则/政策），变化内容在后（企业/摘要/日期）。"""
    has_policy = bool(docs)
    sections = [
        ROLE,
        "【回答规则】\n"
        + build_rules(
            has_policy, has_data_tools=has_data_tools, data_question=data_question
        ),
        _format_policies(docs),
        _format_company(company),
    ]
    if data_summary:
        sections.append(data_summary)
    sections.append(f"今天日期：{_format_today(today)}")
    return "\n\n".join(sections)


def build_messages(
    company: Company,
    question: str,
    docs: Sequence[Doc],
    *,
    history: Sequence[object] = (),
    data_summary: str | None = None,
    today: date | None = None,
    has_data_tools: bool = False,
    data_question: bool = False,
) -> list[dict[str, str]]:
    """调用 stream_chat 的 messages：system + 最近 6 条历史（独立消息）+ 当前问题。"""
    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": build_system_prompt(
                company,
                docs,
                data_summary=data_summary,
                today=today,
                has_data_tools=has_data_tools,
                data_question=data_question,
            ),
        }
    ]
    for message in list(history)[-6:]:
        item = _history_content(message)
        if item is None:
            continue
        role, content = item
        messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": question})
    return messages


def build_suggestion_messages(question: str, answer: str) -> list[dict[str, str]]:
    """生成 3 个追问建议的 messages（失败不影响主流程）。"""
    return [
        {"role": "system", "content": SUGGESTION_SYSTEM},
        {
            "role": "user",
            "content": f"用户问题：{question}\n\n助手回答：{answer[:800]}",
        },
    ]
