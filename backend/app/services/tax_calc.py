"""确定性的税额计算器（纯函数，不访问网络）。

设计目的（D4.8 FIX-2）：模型只负责判断「算什么」，所有金额一律由 Python 用 Decimal 精确计算，
避免模型心算出错（例如把 109500 ÷ 2 写成 42250）。金额统一用 Decimal 计算、
ROUND_HALF_UP 保留 2 位小数，最后转成 float 返回。

对外契约：
- TAX_CALC_TOOLS：全量 OpenAI tools schema（type=function，极简无 description），
  function.name 与本模块函数名完全一致，作为兜底 / 测试用。
- select_tools(policy_ids)：按本轮检索到的政策 id 动态返回需要下发的工具子集
  （只下发相关计算器 + 通用 calculate；无相关计算器时返回 []），用于压缩每轮 prompt、
  降低首 token 延迟。
- execute_tool(name, arguments)：校验参数类型与范围后分发到对应计算函数；
  未知工具名或参数非法时抛 TaxCalcError（message 为中文提示）。
- 每个计算函数返回 dict：
  {"result": float,            # 主要计算结果（金额保留 2 位小数）
   "steps": [中文可读的计算步骤],
   "basis": "政策 id（多个用英文逗号分隔）",
   "notes": [补充说明 / 风险提示]}
  部分函数额外返回结构化明细字段（如 small_vat 的 vat / surcharges / total，
  business_income_tax 的 tax_before_reduction / reduction），方便 tool calling 转述准确数字。

常量来源：backend/knowledge/*.md，逐项在注释中注明政策 id。
"""

from __future__ import annotations

import ast
import math
import re
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from typing import Any, Sequence

__all__ = [
    "TAX_CALC_TOOLS",
    "TaxCalcError",
    "business_income_tax",
    "calculate",
    "entertainment_deduction",
    "execute_tool",
    "select_tools",
    "small_vat",
    "sme_income_tax",
    "wage_iit_month",
]

# ---------------------------------------------------------------------------
# 常量（来源：backend/knowledge/ 对应政策文件）
# ---------------------------------------------------------------------------

_TWO_PLACES = Decimal("0.01")
_HUNDRED = Decimal("100")
_HALF = Decimal("0.5")
_ONE_PERCENT_DIVISOR = Decimal("1.01")  # 1 + 1%，含税销售额换算不含税用

# vat-small-threshold：小规模纳税人起征点（2026-01-01 ~ 2027-12-31）
VAT_THRESHOLD_QUARTER = Decimal("300000")  # 季度 30 万元
VAT_THRESHOLD_MONTH = Decimal("100000")  # 月度 10 万元

# vat-small-rate：3% 征收率减按 1%（不含销售/出租不动产、转让土地使用权）
VAT_SMALL_RATE = Decimal("0.01")

# six-taxes-two-fees：城建税 7%/5%/1%，教育费附加 3%，地方教育附加 2%，六税两费减半
CITY_CONSTRUCTION_TAX_RATES: dict[str, Decimal] = {
    "urban": Decimal("0.07"),  # 市区 7%
    "county": Decimal("0.05"),  # 县城、镇 5%
    "other": Decimal("0.01"),  # 其他地区 1%
}
CITY_CONSTRUCTION_TAX_LABELS: dict[str, str] = {
    "urban": "市区",
    "county": "县城/镇",
    "other": "其他地区",
}
EDUCATION_SURCHARGE_RATE = Decimal("0.03")  # 教育费附加 3%
LOCAL_EDUCATION_SURCHARGE_RATE = Decimal("0.02")  # 地方教育附加 2%
SIX_TAXES_TWO_FEES_HALF = Decimal("0.5")  # 六税两费减半征收

# sme-income-tax：小型微利企业，年应纳税所得额 ≤300 万部分减按 25% 计入、按 20% 税率
SME_TAXABLE_INCOME_LIMIT = Decimal("3000000")
SME_ASSESSED_INCOME_RATE = Decimal("0.25")
SME_INCOME_TAX_RATE = Decimal("0.20")
ENTERPRISE_INCOME_TAX_STATUTORY_RATE = Decimal("0.25")  # 企业所得税法定税率 25%

# individual-business-iit：经营所得五级超额累进税率表（全年应纳税所得额）
# 元组含义：（级距上限，税率，速算扣除数）；上限为 None 表示最高一级
BUSINESS_INCOME_TAX_BRACKETS: tuple[tuple[Decimal | None, Decimal, Decimal], ...] = (
    (Decimal("30000"), Decimal("0.05"), Decimal("0")),
    (Decimal("90000"), Decimal("0.10"), Decimal("1500")),
    (Decimal("300000"), Decimal("0.20"), Decimal("10500")),
    (Decimal("500000"), Decimal("0.30"), Decimal("40500")),
    (None, Decimal("0.35"), Decimal("65500")),
)
BUSINESS_INCOME_TAX_HALF_LIMIT = Decimal("2000000")  # 200 万元以内部分减半征收

# iit-wage-withholding：工资薪金累计预扣法，每月减除费用 5000 元
WAGE_IIT_MONTHLY_DEDUCTION = Decimal("5000")
# 累计预扣预缴税率表（累计应纳税所得额上限，预扣率，速算扣除数）
WAGE_IIT_BRACKETS: tuple[tuple[Decimal | None, Decimal, Decimal], ...] = (
    (Decimal("36000"), Decimal("0.03"), Decimal("0")),
    (Decimal("144000"), Decimal("0.10"), Decimal("2520")),
    (Decimal("300000"), Decimal("0.20"), Decimal("16920")),
    (Decimal("420000"), Decimal("0.25"), Decimal("31920")),
    (Decimal("660000"), Decimal("0.30"), Decimal("52920")),
    (Decimal("960000"), Decimal("0.35"), Decimal("85920")),
    (None, Decimal("0.45"), Decimal("181920")),
)

# eit-expense-deduction：业务招待费按发生额 60% 扣除，且不超过当年销售（营业）收入 5‰
ENTERTAINMENT_DEDUCTION_RATE = Decimal("0.60")
ENTERTAINMENT_REVENUE_LIMIT_RATE = Decimal("0.005")

_MAX_EXPRESSION_LENGTH = 200  # calculate 允许的最大表达式长度
_PERCENT_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_EXPRESSION_CHARS_PATTERN = re.compile(r"[0-9+\-*/().\s]+")

# calculate 的 ast 白名单：只允许数字、+ - * /、括号、百分号（百分号预处理成 /100）
_ALLOWED_AST_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.USub,
    ast.UAdd,
)


class TaxCalcError(Exception):
    """计算工具错误（未知工具名 / 参数非法 / 表达式非法），message 为中文提示。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _to_decimal(value: Any, field: str) -> Decimal:
    """把 int/float/Decimal/数字字符串安全地转成 Decimal（拒绝布尔值、NaN、Infinity）。"""
    if isinstance(value, bool):
        raise ValueError(f"{field}必须是数字，不能是布尔值")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field}必须是有限数字")
        result = Decimal(str(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except ArithmeticError as exc:  # InvalidOperation 属于 DecimalException
            raise ValueError(f"{field}必须是数字") from exc
    else:
        raise ValueError(f"{field}必须是数字")
    if not result.is_finite():
        raise ValueError(f"{field}必须是有限数字")
    return result


def _require_non_negative(value: Decimal, field: str) -> None:
    if value < 0:
        raise ValueError(f"{field}不能为负数")


def _money(value: Decimal) -> Decimal:
    """金额四舍五入（ROUND_HALF_UP）保留 2 位小数。"""
    return value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def _num(value: Decimal) -> float:
    """返回给外部（tool calling / JSON）的金额：先取 2 位小数再转 float。"""
    return float(_money(value))


def _fmt(value: Decimal) -> str:
    """把金额格式化成中文步骤里可读的字符串（去掉多余的 0，不使用科学计数法）。"""
    text = format(_money(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _fmt_pct(rate: Decimal) -> str:
    """把小数税率格式化成百分比文本，例如 0.07 -> "7%"。"""
    return f"{_fmt(rate * _HUNDRED)}%"


def _progressive_tax(
    amount: Decimal,
    brackets: Sequence[tuple[Decimal | None, Decimal, Decimal]],
) -> tuple[Decimal, Decimal, Decimal]:
    """按超额累进税率表计算税额，返回（税额，适用税率，速算扣除数）。"""
    if amount <= 0:
        _, rate, quick = brackets[0]
        return Decimal("0.00"), rate, quick
    for upper, rate, quick in brackets:
        if upper is None or amount <= upper:
            return _money(amount * rate - quick), rate, quick
    upper, rate, quick = brackets[-1]  # pragma: no cover - 最高一级上限为 None
    return _money(amount * rate - quick), rate, quick


# ---------------------------------------------------------------------------
# 1. 小规模纳税人增值税及附加税费
# ---------------------------------------------------------------------------


def small_vat(
    sales: Any,
    period: str = "quarter",
    tax_included: bool = False,
    city_tier: str = "urban",
) -> dict[str, Any]:
    """计算小规模纳税人应纳增值税及附加税费。

    - sales：销售额（默认不含税；tax_included=True 时按 ÷1.01 换算）
    - period：quarter=按季（起征点 30 万）、month=按月（起征点 10 万）
    - city_tier：城建税档次 urban=市区 7% / county=县城、镇 5% / other=其他地区 1%
    - result：应纳增值税（附加税费见 surcharges，合计见 total）
    """
    amount = _to_decimal(sales, "销售额")
    _require_non_negative(amount, "销售额")
    if period not in ("quarter", "month"):
        raise ValueError("period 只能是 quarter（按季度）或 month（按月）")
    if city_tier not in CITY_CONSTRUCTION_TAX_RATES:
        raise ValueError("city_tier 只能是 urban（市区）、county（县城/镇）或 other（其他地区）")
    if not isinstance(tax_included, bool):
        raise ValueError("tax_included 必须是布尔值")

    threshold = VAT_THRESHOLD_QUARTER if period == "quarter" else VAT_THRESHOLD_MONTH
    period_label = "季度" if period == "quarter" else "月度"
    city_rate = CITY_CONSTRUCTION_TAX_RATES[city_tier]
    city_label = CITY_CONSTRUCTION_TAX_LABELS[city_tier]

    steps: list[str] = []
    notes: list[str] = []
    basis = "vat-small-threshold,vat-small-rate,six-taxes-two-fees"

    if tax_included:
        excluding = amount / _ONE_PERCENT_DIVISOR
        steps.append(
            f"含税销售额 {_fmt(amount)} 元，换算不含税销售额："
            f"{_fmt(amount)} ÷ (1 + 1%) = {_fmt(excluding)} 元"
        )
    else:
        excluding = amount
        steps.append(f"不含税销售额：{_fmt(amount)} 元")
    steps.append(f"{period_label}起征点：{_fmt(threshold)} 元（以不含税销售额判断）")

    if excluding < threshold:
        vat = Decimal("0.00")
        surcharge = Decimal("0.00")
        steps.append(
            f"不含税销售额 {_fmt(excluding)} 元未达到起征点 {_fmt(threshold)} 元，免征增值税。"
        )
        steps.append("增值税为 0，附加税费以实际缴纳的增值税为计税依据，同样为 0 元。")
        notes.append(f"{period_label}销售额未达到起征点，免征增值税（来源：vat-small-threshold）。")
        notes.append(
            "未达起征点也可以开具增值税专用发票；若全部或部分应税交易放弃免税开具专票，"
            "该部分销售额需按 1% 计算缴纳增值税。"
        )
    else:
        vat = _money(excluding * VAT_SMALL_RATE)
        city_tax = _money(vat * city_rate * SIX_TAXES_TWO_FEES_HALF)
        education_surcharge = _money(vat * EDUCATION_SURCHARGE_RATE * SIX_TAXES_TWO_FEES_HALF)
        local_education_surcharge = _money(
            vat * LOCAL_EDUCATION_SURCHARGE_RATE * SIX_TAXES_TWO_FEES_HALF
        )
        surcharge = _money(city_tax + education_surcharge + local_education_surcharge)
        if excluding == threshold:
            # 增值税法第二十三条：达到起征点的，全额计算缴纳增值税；等于也属于「达到」。
            steps.append(
                f"不含税销售额 {_fmt(excluding)} 元恰好达到{period_label}起征点 {_fmt(threshold)} 元，"
                "应全额计税（不是只就超过起征点的部分纳税）。"
            )
            notes.append(
                "销售额恰好等于起征点按增值税法第二十三条“达到起征点”全额计税，"
                "申报前建议向主管税务机关确认。"
            )
        else:
            steps.append(
                f"不含税销售额 {_fmt(excluding)} 元超过{period_label}起征点 {_fmt(threshold)} 元，"
                "应全额计税（不是只就超过起征点的部分纳税）。"
            )
            notes.append(
                "销售额超过起征点时按全额计税，不是仅对超过起征点的部分计税（vat-small-threshold）。"
            )
        steps.append(
            f"应纳增值税 = {_fmt(excluding)} × 1% = {_fmt(vat)} 元（3% 征收率减按 1%）。"
        )
        steps.append(
            f"附加税费以实际缴纳的增值税 {_fmt(vat)} 元为计税依据，并享受「六税两费」减半："
        )
        steps.append(
            f"城建税（{city_label} {_fmt_pct(city_rate)}）："
            f"{_fmt(vat)} × {_fmt_pct(city_rate)} × 50% = {_fmt(city_tax)} 元"
        )
        steps.append(
            f"教育费附加（3%）：{_fmt(vat)} × 3% × 50% = {_fmt(education_surcharge)} 元"
        )
        steps.append(
            f"地方教育附加（2%）：{_fmt(vat)} × 2% × 50% = {_fmt(local_education_surcharge)} 元"
        )
        steps.append(
            f"附加税费合计：{_fmt(city_tax)} + {_fmt(education_surcharge)} + "
            f"{_fmt(local_education_surcharge)} = {_fmt(surcharge)} 元"
        )
        notes.append("附加税费已按「六税两费」政策对城建税、教育费附加、地方教育附加减半征收（six-taxes-two-fees）。")
        notes.append("若销售/出租不动产或转让土地使用权，不适用 3% 减按 1% 政策，需按对应征收率另行计算。")

    total = _money(vat + surcharge)
    steps.append(
        f"合计应缴：增值税 {_fmt(vat)} 元 + 附加税费 {_fmt(surcharge)} 元 = {_fmt(total)} 元。"
    )
    return {
        "result": _num(vat),
        "steps": steps,
        "basis": basis,
        "notes": notes,
        "vat": _num(vat),
        "surcharges": _num(surcharge),
        "total": _num(total),
        "sales_excluding_tax": _num(excluding),
        "threshold": _num(threshold),
        "period": period,
        "city_tier": city_tier,
    }


# ---------------------------------------------------------------------------
# 2. 小型微利企业所得税
# ---------------------------------------------------------------------------


def sme_income_tax(taxable_income: Any) -> dict[str, Any]:
    """计算小型微利企业所得税：≤300 万部分实际税负 5%；超过 300 万不再符合条件、按 25% 计算。"""
    income = _to_decimal(taxable_income, "年应纳税所得额")
    _require_non_negative(income, "年应纳税所得额")

    steps = [f"年应纳税所得额：{_fmt(income)} 元"]
    notes: list[str] = []
    if income <= SME_TAXABLE_INCOME_LIMIT:
        tax = _money(income * SME_ASSESSED_INCOME_RATE * SME_INCOME_TAX_RATE)
        steps.append("年应纳税所得额不超过 300 万元，符合小型微利企业条件：减按 25% 计算应纳税所得额，按 20% 税率缴纳。")
        steps.append(
            f"应纳企业所得税 = {_fmt(income)} × 25% × 20% = {_fmt(tax)} 元（实际税负 5%）。"
        )
        notes.append(
            "小型微利企业还须同时满足：从业人数不超过 300 人、资产总额不超过 5000 万元、"
            "从事国家非限制和禁止行业；是否适用以年度汇算清缴结果为准（sme-income-tax）。"
        )
    else:
        tax = _money(income * ENTERPRISE_INCOME_TAX_STATUTORY_RATE)
        steps.append(
            "年应纳税所得额超过 300 万元，不再符合小型微利企业条件，"
            "全部所得按 25% 法定税率计算（不能只对超过 300 万元的部分计税）。"
        )
        steps.append(f"应纳企业所得税 = {_fmt(income)} × 25% = {_fmt(tax)} 元。")
        notes.append("年应纳税所得额一旦超过 300 万元，全部所得都不能享受小型微利企业优惠（sme-income-tax）。")

    return {
        "result": _num(tax),
        "steps": steps,
        "basis": "sme-income-tax",
        "notes": notes,
        "taxable_income": _num(income),
    }


# ---------------------------------------------------------------------------
# 3. 个体工商户经营所得个人所得税
# ---------------------------------------------------------------------------


def business_income_tax(taxable_income: Any) -> dict[str, Any]:
    """计算个体工商户经营所得个税：五级超额累进；≤200 万部分减半；>200 万暂返回减半前税额。"""
    income = _to_decimal(taxable_income, "年应纳税所得额")
    _require_non_negative(income, "年应纳税所得额")

    tax_before, rate, quick_deduction = _progressive_tax(income, BUSINESS_INCOME_TAX_BRACKETS)

    # 财政部 税务总局公告2023年第12号：不超过 200 万元部分的应纳税额减半；
    # 超过 200 万元时只对不超过部分减半，不能把整体减免取消（避免 200 万处断崖）。
    reduced_income = min(income, BUSINESS_INCOME_TAX_HALF_LIMIT)
    if reduced_income == income:
        reduced_tax, reduced_rate, reduced_quick = tax_before, rate, quick_deduction
    else:
        reduced_tax, reduced_rate, reduced_quick = _progressive_tax(
            reduced_income, BUSINESS_INCOME_TAX_BRACKETS
        )
    reduction = _money(reduced_tax * _HALF)
    tax = _money(tax_before - reduction)

    steps = [
        f"年应纳税所得额：{_fmt(income)} 元",
        f"适用经营所得五级超额累进税率：{_fmt_pct(rate)}，速算扣除数 {_fmt(quick_deduction)} 元",
        f"减免前应纳税额 = {_fmt(income)} × {_fmt_pct(rate)} − {_fmt(quick_deduction)} = {_fmt(tax_before)} 元",
        f"不超过200万元部分应纳税额 = {_fmt(reduced_income)} × {_fmt_pct(reduced_rate)}"
        f" − {_fmt(reduced_quick)} = {_fmt(reduced_tax)} 元",
        f"减免税额 = {_fmt(reduced_tax)} × 50% = {_fmt(reduction)} 元",
        f"实际应纳个人所得税 = {_fmt(tax_before)} − {_fmt(reduction)} = {_fmt(tax)} 元",
    ]
    notes: list[str] = []
    notes.append(
        "个体工商户年应纳税所得额不超过 200 万元的部分减半征收个人所得税，"
        "政策执行至 2027-12-31（individual-business-iit）。"
    )
    if income > BUSINESS_INCOME_TAX_HALF_LIMIT:
        notes.append(
            "超过 200 万元的部分不享受减半优惠，减免税额按不超过 200 万元部分的应纳税额的 50% 计算；"
            "本工具已按该口径计算应纳个人所得税。"
        )

    return {
        "result": _num(tax),
        "steps": steps,
        "basis": "individual-business-iit",
        "notes": notes,
        "tax_before_reduction": _num(tax_before),
        "reduction": _num(reduction),
        "applicable_rate": float(rate),
        "quick_deduction": _num(quick_deduction),
    }


# ---------------------------------------------------------------------------
# 4. 工资薪金个人所得税（累计预扣法）
# ---------------------------------------------------------------------------


def wage_iit_month(
    monthly_salary: Any,
    social_insurance: Any,
    special_deductions: Any = 0,
    month: int = 1,
) -> dict[str, Any]:
    """计算本月工资薪金应预扣预缴个税（累计预扣法，假设每月工资相同）。"""
    salary = _to_decimal(monthly_salary, "月工资")
    social = _to_decimal(social_insurance, "社保公积金专项扣除")
    special = _to_decimal(special_deductions, "专项附加扣除")
    _require_non_negative(salary, "月工资")
    _require_non_negative(social, "社保公积金专项扣除")
    _require_non_negative(special, "专项附加扣除")
    if isinstance(month, bool) or not isinstance(month, int) or not 1 <= month <= 12:
        raise ValueError("month 必须是 1-12 的整数")

    monthly_taxable = salary - WAGE_IIT_MONTHLY_DEDUCTION - social - special
    if monthly_taxable < 0:
        monthly_taxable = Decimal("0.00")

    cumulative_taxable = monthly_taxable * month
    cumulative_tax, rate, quick_deduction = _progressive_tax(cumulative_taxable, WAGE_IIT_BRACKETS)
    previous_taxable = monthly_taxable * (month - 1)
    previous_tax, _, _ = _progressive_tax(previous_taxable, WAGE_IIT_BRACKETS)
    current_tax = _money(cumulative_tax - previous_tax)
    if current_tax < 0:
        current_tax = Decimal("0.00")

    cumulative_income = salary * month
    cumulative_basic_deduction = WAGE_IIT_MONTHLY_DEDUCTION * month
    cumulative_social = social * month
    cumulative_special = special * month
    steps = [
        f"累计收入：{_fmt(salary)} × {month} = {_fmt(cumulative_income)} 元；"
        f"累计减除费用：5000 × {month} = {_fmt(cumulative_basic_deduction)} 元；"
        f"累计专项扣除：{_fmt(social)} × {month} = {_fmt(cumulative_social)} 元；"
        f"累计专项附加扣除：{_fmt(special)} × {month} = {_fmt(cumulative_special)} 元",
        f"累计预扣预缴应纳税所得额 = {_fmt(cumulative_income)} − {_fmt(cumulative_basic_deduction)}"
        f" − {_fmt(cumulative_social)} − {_fmt(cumulative_special)} = {_fmt(cumulative_taxable)} 元",
        f"适用累计预扣率 {_fmt_pct(rate)}，速算扣除数 {_fmt(quick_deduction)} 元："
        f"累计应预扣预缴税额 = {_fmt(cumulative_taxable)} × {_fmt_pct(rate)}"
        f" − {_fmt(quick_deduction)} = {_fmt(cumulative_tax)} 元",
        f"前 {month - 1} 个月累计已预扣预缴：{_fmt(previous_tax)} 元",
        f"本月（{month} 月）应预扣预缴个人所得税 = {_fmt(cumulative_tax)} − "
        f"{_fmt(previous_tax)} = {_fmt(current_tax)} 元",
    ]
    notes = [
        "按累计预扣法计算，假设每月工资、社保公积金和专项附加扣除相同（iit-wage-withholding）。",
        "未考虑其他扣除（如企业年金、商业健康险等）和减免税额，实际以扣缴申报系统为准。",
    ]
    if cumulative_taxable <= 0:
        notes.append("累计预扣预缴应纳税所得额为 0，本月无需预扣预缴个人所得税。")

    return {
        "result": _num(current_tax),
        "steps": steps,
        "basis": "iit-wage-withholding",
        "notes": notes,
        "month": month,
        "monthly_taxable_income": _num(monthly_taxable),
        "cumulative_taxable_income": _num(cumulative_taxable),
        "cumulative_tax": _num(cumulative_tax),
        "previous_cumulative_tax": _num(previous_tax),
    }


# ---------------------------------------------------------------------------
# 5. 业务招待费税前扣除限额
# ---------------------------------------------------------------------------


def entertainment_deduction(expense: Any, revenue: Any) -> dict[str, Any]:
    """计算业务招待费可扣除金额与纳税调增金额：min(发生额×60%, 销售收入×5‰)。"""
    expense_amount = _to_decimal(expense, "业务招待费发生额")
    revenue_amount = _to_decimal(revenue, "销售（营业）收入")
    _require_non_negative(expense_amount, "业务招待费发生额")
    _require_non_negative(revenue_amount, "销售（营业）收入")

    limit_by_expense = _money(expense_amount * ENTERTAINMENT_DEDUCTION_RATE)
    limit_by_revenue = _money(revenue_amount * ENTERTAINMENT_REVENUE_LIMIT_RATE)
    deductible = min(limit_by_expense, limit_by_revenue)
    adjustment = _money(expense_amount - deductible)

    steps = [
        f"业务招待费发生额：{_fmt(expense_amount)} 元；当年销售（营业）收入：{_fmt(revenue_amount)} 元。",
        f"按发生额 60% 计算：{_fmt(expense_amount)} × 60% = {_fmt(limit_by_expense)} 元。",
        f"按销售（营业）收入 5‰ 计算：{_fmt(revenue_amount)} × 5‰ = {_fmt(limit_by_revenue)} 元。",
        f"两者取较小者，可税前扣除：min({_fmt(limit_by_expense)}, {_fmt(limit_by_revenue)}) = {_fmt(deductible)} 元。",
        f"纳税调增金额 = {_fmt(expense_amount)} − {_fmt(deductible)} = {_fmt(adjustment)} 元。",
    ]
    notes = [
        "业务招待费按发生额 60% 扣除，最高不得超过当年销售（营业）收入的 5‰，两个限额取较小者"
        "（eit-expense-deduction）。",
        "超过扣除限额的部分需在企业所得税汇算清缴时纳税调增。",
    ]
    return {
        "result": _num(deductible),
        "steps": steps,
        "basis": "eit-expense-deduction",
        "notes": notes,
        "deductible": _num(deductible),
        "adjustment": _num(adjustment),
        "limit_by_expense": _num(limit_by_expense),
        "limit_by_revenue": _num(limit_by_revenue),
    }


# ---------------------------------------------------------------------------
# 6. 通用四则运算（ast 解析，禁用 eval）
# ---------------------------------------------------------------------------


def _normalize_expression(expression: str) -> str:
    """统一全角符号，并把百分号转换成 /100，得到只含数字和四则运算符的表达式。"""
    text = expression
    for source, target in (
        ("×", "*"),
        ("÷", "/"),
        ("−", "-"),
        ("（", "("),
        ("）", ")"),
        ("＋", "+"),
        ("－", "-"),
        ("　", " "),
    ):
        text = text.replace(source, target)
    text = _PERCENT_PATTERN.sub(r"(\1/100)", text)
    if "%" in text:
        raise ValueError("百分号必须紧跟在数字后面，例如 1%")
    if not _EXPRESSION_CHARS_PATTERN.fullmatch(text):
        raise ValueError("表达式只能包含数字、+ - * /、括号和百分号")
    return text


def _eval_ast(node: ast.AST) -> Decimal:
    """递归计算 ast 表达式（只处理白名单节点）。"""
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body)
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("表达式只能包含数字")
        return Decimal(str(value))
    if isinstance(node, ast.UnaryOp):
        operand = _eval_ast(node.operand)
        if isinstance(node.op, ast.USub):
            return -operand
        if isinstance(node.op, ast.UAdd):
            return operand
        raise ValueError("表达式包含不支持的一元运算")
    if isinstance(node, ast.BinOp):
        left = _eval_ast(node.left)
        right = _eval_ast(node.right)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            if right == 0:
                raise ValueError("除数不能为零")
            return left / right
        raise ValueError("表达式包含不支持的运算（只支持 + - * / 和百分号）")
    raise ValueError("表达式包含不支持的内容（只支持数字、+ - * /、括号和百分号）")


def calculate(expression: Any) -> dict[str, Any]:
    """计算四则运算表达式（ast 解析，绝不使用 eval），结果保留 2 位小数。"""
    if not isinstance(expression, str):
        raise ValueError("表达式必须是字符串")
    original = expression.strip()
    if not original:
        raise ValueError("表达式不能为空")
    if len(original) > _MAX_EXPRESSION_LENGTH:
        raise ValueError(f"表达式过长（最多 {_MAX_EXPRESSION_LENGTH} 个字符）")

    normalized = _normalize_expression(original)
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError as exc:
        raise ValueError("表达式格式不正确，请检查括号和运算符") from exc
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST_NODES):
            raise ValueError("表达式包含不支持的运算符或内容（只支持数字、+ - * /、括号和百分号）")
    try:
        value = _eval_ast(tree)
    except DecimalException as exc:
        raise ValueError("表达式计算失败，请检查数字是否过大或除数为零") from exc

    result = _money(value)
    steps = [
        f"计算表达式：{original}",
        f"四则运算结果：{_fmt(result)} 元（金额按四舍五入保留 2 位小数）。",
    ]
    return {
        "result": _num(result),
        "steps": steps,
        "basis": "tax-calc",
        "notes": [
            "纯四则运算工具，不涉及具体政策依据。",
            "只支持数字、+ - * /、括号和百分号（例如 1% 表示 0.01），金额按四舍五入保留 2 位小数。",
        ],
        "expression": original,
    }


# ---------------------------------------------------------------------------
# Tool calling 对外契约：OpenAI tools schema + execute_tool 分发
# ---------------------------------------------------------------------------

# 极简 schema：只保留模型正确调用所必需的结构字段（名称/类型/必填/enum/上下限），
# 不写任何 description，以压缩每轮 prompt、降低首 token 延迟。
# 参数语义由系统提示中的计算规则与 execute_tool 的校验错误提示（中文）共同保证。
TAX_CALC_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "small_vat",
            "parameters": {
                "type": "object",
                "properties": {
                    "sales": {"type": "number", "minimum": 0},
                    "period": {"type": "string", "enum": ["quarter", "month"]},
                    "tax_included": {"type": "boolean"},
                    "city_tier": {"type": "string", "enum": ["urban", "county", "other"]},
                },
                "required": ["sales"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sme_income_tax",
            "parameters": {
                "type": "object",
                "properties": {"taxable_income": {"type": "number", "minimum": 0}},
                "required": ["taxable_income"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "business_income_tax",
            "parameters": {
                "type": "object",
                "properties": {"taxable_income": {"type": "number", "minimum": 0}},
                "required": ["taxable_income"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wage_iit_month",
            "parameters": {
                "type": "object",
                "properties": {
                    "monthly_salary": {"type": "number", "minimum": 0},
                    "social_insurance": {"type": "number", "minimum": 0},
                    "special_deductions": {"type": "number", "minimum": 0},
                    "month": {"type": "integer", "minimum": 1, "maximum": 12},
                },
                "required": ["monthly_salary", "social_insurance"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "entertainment_deduction",
            "parameters": {
                "type": "object",
                "properties": {
                    "expense": {"type": "number", "minimum": 0},
                    "revenue": {"type": "number", "minimum": 0},
                },
                "required": ["expense", "revenue"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "parameters": {
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"],
            },
        },
    },
]

# 政策 id → 计算工具名：policy 问答按检索结果只下发相关计算器，缩短每轮 prompt。
# 未出现在此表中的政策（发票、申报日历、社保等）不触发计算工具。
_POLICY_TO_CALC_TOOL: dict[str, str] = {
    "vat-small-threshold": "small_vat",
    "vat-small-rate": "small_vat",
    "six-taxes-two-fees": "small_vat",
    "sme-income-tax": "sme_income_tax",
    "individual-business-iit": "business_income_tax",
    "iit-wage-withholding": "wage_iit_month",
    "eit-expense-deduction": "entertainment_deduction",
}


def select_tools(policy_ids: Sequence[str] | None) -> list[dict[str, Any]]:
    """按检索到的政策 id 选择本轮需要下发的计算工具子集（纯函数，不访问网络）。

    规则（D6 §0 Step0：policy 回答始终给 calculate 兜底）：
    - policy_ids 为空 / None → []（general 回答不下发任何工具）；
    - policy_ids 非空时始终附带通用四则运算 calculate；
    - 命中的专用计算器按 policy_ids 中首次出现的顺序排列并去重，calculate 固定在末尾；
    - 即使没有任何专用计算器命中（如 vat-general-rates / owner-withdrawal-tax），也返回 [calculate]；
    - 返回值是 TAX_CALC_TOOLS 中被选中条目的引用，TAX_CALC_TOOLS 本身保持不变。
    """
    if not policy_ids:
        return []
    tools_by_name = {tool["function"]["name"]: tool for tool in TAX_CALC_TOOLS}
    selected: list[str] = []
    for policy_id in policy_ids:
        if not isinstance(policy_id, str):
            continue
        tool_name = _POLICY_TO_CALC_TOOL.get(policy_id.strip())
        if tool_name is not None and tool_name not in selected:
            selected.append(tool_name)
    selected.append("calculate")
    return [tools_by_name[name] for name in selected]


_TOOL_NAMES: tuple[str, ...] = tuple(tool["function"]["name"] for tool in TAX_CALC_TOOLS)
_TOOL_PARAMETERS: dict[str, dict[str, Any]] = {
    tool["function"]["name"]: tool["function"]["parameters"] for tool in TAX_CALC_TOOLS
}


def _number(arguments: dict[str, Any], key: str, tool: str) -> float:
    """校验并取出必填数字参数（拒绝布尔值、字符串、非有限数、负数）。"""
    value = arguments[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 必须是数字（不能是字符串、布尔值或对象）")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 必须是有限数字")
    if numeric < 0:
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 不能为负数（当前 {numeric:g}）")
    return numeric


def _optional_number(
    arguments: dict[str, Any], key: str, default: float, tool: str
) -> float:
    if key not in arguments:
        return default
    return _number(arguments, key, tool)


def _enum(
    arguments: dict[str, Any], key: str, allowed: tuple[str, ...], default: str, tool: str
) -> str:
    value = arguments.get(key, default)
    if value not in allowed:
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 只能是：{' / '.join(allowed)}")
    return value


def _boolean(arguments: dict[str, Any], key: str, default: bool, tool: str) -> bool:
    value = arguments.get(key, default)
    if not isinstance(value, bool):
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 必须是布尔值 true/false")
    return value


def _month(arguments: dict[str, Any], key: str, default: int, tool: str) -> int:
    value = arguments.get(key, default)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 必须是 1-12 的整数")
    if not 1 <= value <= 12:
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 必须在 1-12 之间（当前 {value}）")
    return value


def _expression(arguments: dict[str, Any], key: str, tool: str) -> str:
    value = arguments[key]
    if not isinstance(value, str) or not value.strip():
        raise TaxCalcError(f"工具 {tool} 的参数 {key} 必须是非空的字符串表达式")
    return value


def execute_tool(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    city_tier_override: str | None = None,
) -> dict[str, Any]:
    """校验参数并执行指定计算工具；未知工具名 / 参数非法时抛 TaxCalcError。

    arguments 是模型的 function.arguments 解析后的 JSON 对象（dict）。
    city_tier_override：企业资料里的城建税档次（D20），small_vat 以此为准，
    避免模型自行猜测地区。
    """
    if not isinstance(name, str) or name not in _TOOL_NAMES:
        raise TaxCalcError(f"未知的计算工具：{name!r}，可用工具：{', '.join(_TOOL_NAMES)}")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise TaxCalcError("工具参数必须是 JSON 对象（dict）")

    parameters = _TOOL_PARAMETERS[name]
    allowed = tuple(parameters.get("properties", {}))
    required = tuple(parameters.get("required", []))
    unknown = [key for key in arguments if key not in allowed]
    if unknown:
        raise TaxCalcError(
            f"工具 {name} 不支持参数：{', '.join(sorted(unknown))}；可用参数：{', '.join(allowed)}"
        )
    cleaned = {key: value for key, value in arguments.items() if value is not None}
    if city_tier_override and name == "small_vat":
        # 企业设置中的所在地类型优先于模型参数
        cleaned["city_tier"] = city_tier_override
    missing = [field for field in required if field not in cleaned]
    if missing:
        raise TaxCalcError(f"工具 {name} 缺少必填参数：{', '.join(missing)}")

    try:
        if name == "small_vat":
            return small_vat(
                _number(cleaned, "sales", name),
                period=_enum(cleaned, "period", ("quarter", "month"), "quarter", name),
                tax_included=_boolean(cleaned, "tax_included", False, name),
                city_tier=_enum(cleaned, "city_tier", ("urban", "county", "other"), "urban", name),
            )
        if name == "sme_income_tax":
            return sme_income_tax(_number(cleaned, "taxable_income", name))
        if name == "business_income_tax":
            return business_income_tax(_number(cleaned, "taxable_income", name))
        if name == "wage_iit_month":
            return wage_iit_month(
                _number(cleaned, "monthly_salary", name),
                _number(cleaned, "social_insurance", name),
                _optional_number(cleaned, "special_deductions", 0.0, name),
                _month(cleaned, "month", 1, name),
            )
        if name == "entertainment_deduction":
            return entertainment_deduction(
                _number(cleaned, "expense", name),
                _number(cleaned, "revenue", name),
            )
        if name == "calculate":
            return calculate(_expression(cleaned, "expression", name))
        raise TaxCalcError(f"未知的计算工具：{name!r}")  # pragma: no cover - 上面已拦截
    except TaxCalcError:
        raise
    except (ValueError, ArithmeticError) as exc:
        message = str(exc) or "参数不合法"
        raise TaxCalcError(f"计算失败：{message}") from exc
