"""税额计算器单元测试：用手算值逐条断言，纯函数、不访问网络（D4.8 FIX-2.1/2.3）。"""

from __future__ import annotations

import json

import pytest

from app.services.tax_calc import (
    TAX_CALC_TOOLS,
    TaxCalcError,
    business_income_tax,
    calculate,
    entertainment_deduction,
    execute_tool,
    select_tools,
    small_vat,
    sme_income_tax,
    wage_iit_month,
)

EXPECTED_TOOL_NAMES = {
    "small_vat",
    "sme_income_tax",
    "business_income_tax",
    "wage_iit_month",
    "entertainment_deduction",
    "calculate",
}

# 政策 id -> 期望命中工具（用于 select_tools 动态工具子集用例）
EXPECTED_POLICY_TOOLS = {
    "vat-small-threshold": ["small_vat", "calculate"],
    "vat-small-rate": ["small_vat", "calculate"],
    "six-taxes-two-fees": ["small_vat", "calculate"],
    "sme-income-tax": ["sme_income_tax", "calculate"],
    "individual-business-iit": ["business_income_tax", "calculate"],
    "iit-wage-withholding": ["wage_iit_month", "calculate"],
    "eit-expense-deduction": ["entertainment_deduction", "calculate"],
}

# 工具名 -> 参数名（顺序也属于对外契约，模型按名称传参，不能变）
EXPECTED_TOOL_PARAMS = {
    "small_vat": ["sales", "period", "tax_included", "city_tier"],
    "sme_income_tax": ["taxable_income"],
    "business_income_tax": ["taxable_income"],
    "wage_iit_month": ["monthly_salary", "social_insurance", "special_deductions", "month"],
    "entertainment_deduction": ["expense", "revenue"],
    "calculate": ["expression"],
}


def _assert_shape(result: dict) -> None:
    """断言统一的返回结构：{result: float, steps: [str], basis: str, notes: [str]}。"""
    for key in ("result", "steps", "basis", "notes"):
        assert key in result, f"缺少返回字段：{key}"
    assert isinstance(result["result"], float)
    assert isinstance(result["steps"], list) and result["steps"]
    assert all(isinstance(step, str) and step for step in result["steps"])
    assert isinstance(result["basis"], str) and result["basis"]
    assert isinstance(result["notes"], list)
    assert all(isinstance(note, str) and note for note in result["notes"])


# ---------------------------------------------------------------------------
# 个体工商户经营所得个税（任务书 2.3 手算值）
# ---------------------------------------------------------------------------


def test_business_income_tax_500k_is_54750_after_halving():
    out = business_income_tax(500000)
    assert out["result"] == 54750.0  # 500000 × 30% − 40500 = 109500，减半
    assert out["tax_before_reduction"] == 109500.0
    assert out["reduction"] == 54750.0
    assert out["basis"] == "individual-business-iit"
    _assert_shape(out)
    assert any("109500" in step for step in out["steps"])


def test_business_income_tax_400k_matches_knowledge_example():
    out = business_income_tax(400000)
    assert out["tax_before_reduction"] == 79500.0  # 400000 × 30% − 40500
    assert out["result"] == 39750.0  # 知识库示例：减半后 39750
    _assert_shape(out)


@pytest.mark.parametrize(
    ("income", "tax_before", "tax_after"),
    [
        (0, 0.0, 0.0),
        (30000, 1500.0, 750.0),
        (90000, 7500.0, 3750.0),
        (300000, 49500.0, 24750.0),
        (500000, 109500.0, 54750.0),
        (2000000, 634500.0, 317250.0),
    ],
)
def test_business_income_tax_brackets(income, tax_before, tax_after):
    out = business_income_tax(income)
    assert out["tax_before_reduction"] == tax_before
    assert out["result"] == tax_after


def test_business_income_tax_over_2m_keeps_partial_reduction():
    out = business_income_tax(3000000)
    assert out["tax_before_reduction"] == 984500.0  # 300 万 × 35% − 65500
    assert out["reduction"] == 317250.0  # 不超过 200 万部分税额的 50%
    assert out["result"] == 667250.0  # 984500 − 317250
    note_text = " ".join(out["notes"])
    assert "200 万" in note_text
    assert "暂未覆盖" not in note_text
    assert "暂按" not in note_text


@pytest.mark.parametrize(
    ("income", "expected"),
    [
        (400000, 39750.0),  # 79500 × 50%
        (2000000, 317250.0),  # 634500 减半
        (2400000, 457250.0),  # 774500 − 317250
        (2000001, 317250.35),  # 200 万处没有断崖
        (3000000, 667250.0),  # 984500 − 317250
    ],
)
def test_business_income_tax_partial_reduction_values(income, expected):
    out = business_income_tax(income)
    assert out["result"] == expected
    assert out["tax_before_reduction"] >= out["result"] >= 0
    assert out["reduction"] > 0


def test_business_income_tax_2_4m_steps_show_official_formula():
    out = business_income_tax(2400000)
    step_text = " ".join(out["steps"])
    assert "不超过200万元部分应纳税额" in step_text
    assert "634500" in step_text  # 2000000 × 35% − 65500
    assert "317250" in step_text  # 634500 × 50%
    assert "457250" in step_text  # 774500 − 317250
    assert out["applicable_rate"] == pytest.approx(0.35)
    assert out["quick_deduction"] == 65500.0


# ---------------------------------------------------------------------------
# 小型微利企业所得税
# ---------------------------------------------------------------------------


def test_sme_income_tax_2m_is_100000():
    out = sme_income_tax(2000000)
    assert out["result"] == 100000.0  # 200 万 × 25% × 20%
    assert out["basis"] == "sme-income-tax"
    _assert_shape(out)


@pytest.mark.parametrize(
    ("income", "expected"),
    [
        (0, 0.0),
        (1000000, 50000.0),
        (3000000, 150000.0),  # 300 万仍符合条件：× 25% × 20%
        (3000001, 750000.25),  # 超过 300 万：全部 × 25%
        (4000000, 1000000.0),
    ],
)
def test_sme_income_tax_values(income, expected):
    assert sme_income_tax(income)["result"] == expected


def test_sme_income_tax_over_300m_has_note():
    out = sme_income_tax(3200000)
    note_text = " ".join(out["notes"])
    assert "不再符合" in note_text or "不能享受" in note_text


# ---------------------------------------------------------------------------
# 小规模纳税人增值税及附加税费
# ---------------------------------------------------------------------------


def test_small_vat_350k_quarter():
    out = small_vat(350000, "quarter")
    assert out["result"] == 3500.0  # 任务书：VAT 3500
    assert out["vat"] == 3500.0
    assert out["surcharges"] == 210.0  # 3500 × (7% + 3% + 2%) × 50%
    assert out["total"] == 3710.0
    assert out["basis"] == "vat-small-threshold,vat-small-rate,six-taxes-two-fees"
    _assert_shape(out)


def test_small_vat_below_threshold_is_zero():
    out = small_vat(290000, "quarter")
    assert out["result"] == 0.0
    assert out["vat"] == 0.0
    assert out["surcharges"] == 0.0
    assert out["total"] == 0.0
    _assert_shape(out)


def test_small_vat_tax_included_converts_by_1_01():
    out = small_vat(404000, "quarter", tax_included=True)
    assert out["sales_excluding_tax"] == 400000.0  # 404000 ÷ 1.01
    assert out["vat"] == 4000.0  # 任务书：VAT 4000
    assert out["surcharges"] == 240.0
    assert any("÷ (1 + 1%)" in step for step in out["steps"])


def test_small_vat_exactly_at_quarter_threshold_is_taxed_in_full():
    out = small_vat(300000, "quarter")
    assert out["result"] == 3000.0  # 达到起征点，全额 300000 × 1%
    assert out["vat"] == 3000.0
    assert out["surcharges"] == 180.0  # 3000 × 12% × 50%
    assert out["total"] == 3180.0
    step_text = " ".join(out["steps"])
    note_text = " ".join(out["notes"])
    assert "恰好达到" in step_text
    assert "3000" in step_text
    assert "180" in step_text
    assert "达到起征点" in note_text and "税务机关" in note_text
    assert "口径一" not in step_text and "口径二" not in step_text
    assert "未明确" not in note_text and "本工具先按" not in note_text
    assert sum("恰好等于起征点" in note for note in out["notes"]) == 1


def test_small_vat_just_below_quarter_threshold_is_exempt():
    out = small_vat("299999.99", "quarter")
    assert out["result"] == 0.0
    assert out["surcharges"] == 0.0
    assert out["total"] == 0.0


def test_small_vat_monthly_threshold_exact_case():
    out = small_vat(100000, "month")
    assert out["result"] == 1000.0
    assert out["vat"] == 1000.0
    assert out["surcharges"] == 60.0
    assert out["total"] == 1060.0
    assert "达到起征点" in " ".join(out["notes"])


def test_small_vat_tax_included_exactly_monthly_threshold():
    out = small_vat(101000, "month", tax_included=True)
    assert out["sales_excluding_tax"] == 100000.0
    assert out["result"] == 1000.0
    assert out["surcharges"] == 60.0
    assert out["total"] == 1060.0


@pytest.mark.parametrize(
    ("city_tier", "expected_surcharge"),
    [
        ("urban", 72.0),  # 1200 × 12% × 50%
        ("county", 60.0),  # 1200 × 10% × 50%
        ("other", 36.0),  # 1200 × 6% × 50%
    ],
)
def test_small_vat_city_tiers(city_tier, expected_surcharge):
    out = small_vat(120000, "month", city_tier=city_tier)
    assert out["vat"] == 1200.0
    assert out["surcharges"] == expected_surcharge
    assert out["total"] == pytest.approx(1200.0 + expected_surcharge)


# ---------------------------------------------------------------------------
# 工资薪金个税（累计预扣法）
# ---------------------------------------------------------------------------


def test_wage_iit_month_10k_2000_first_month():
    out = wage_iit_month(10000, 2000, 0, 1)
    assert out["result"] == 90.0  # (10000 − 5000 − 2000) × 3%
    assert out["basis"] == "iit-wage-withholding"
    _assert_shape(out)


def test_wage_iit_month_10k_2000_second_month_still_90():
    out = wage_iit_month(10000, 2000, 0, 2)
    assert out["cumulative_taxable_income"] == 6000.0
    assert out["cumulative_tax"] == 180.0
    assert out["previous_cumulative_tax"] == 90.0
    assert out["result"] == 90.0  # 任务书：month=2 仍为 90


def test_wage_iit_month_crosses_into_10_percent_bracket():
    out = wage_iit_month(30000, 5000, 0, 2)
    assert out["monthly_taxable_income"] == 20000.0
    assert out["cumulative_taxable_income"] == 40000.0
    assert out["cumulative_tax"] == 1480.0  # 40000 × 10% − 2520
    assert out["previous_cumulative_tax"] == 600.0  # 20000 × 3%
    assert out["result"] == 880.0


def test_wage_iit_month_annual_sum_equals_12_month_cumulative():
    total = sum(wage_iit_month(10000, 2000, 0, month)["result"] for month in range(1, 13))
    assert total == 1080.0  # 12 × 3000 = 36000，不超过 36000 元，税率 3%


def test_wage_iit_month_below_deduction_and_with_special_deductions():
    assert wage_iit_month(4000, 0)["result"] == 0.0
    out = wage_iit_month(10000, 2000, 1000, 1)
    assert out["monthly_taxable_income"] == 2000.0
    assert out["result"] == 60.0  # (10000 − 5000 − 2000 − 1000) × 3%


# ---------------------------------------------------------------------------
# 业务招待费扣除限额
# ---------------------------------------------------------------------------


def test_entertainment_deduction_limited_by_revenue():
    out = entertainment_deduction(100000, 10000000)
    assert out["result"] == 50000.0  # 发生额 60% = 6 万；收入 5‰ = 5 万，取小
    assert out["deductible"] == 50000.0
    assert out["adjustment"] == 50000.0
    assert out["basis"] == "eit-expense-deduction"
    _assert_shape(out)


def test_entertainment_deduction_limited_by_expense():
    out = entertainment_deduction(10000, 10000000)
    assert out["limit_by_expense"] == 6000.0
    assert out["limit_by_revenue"] == 50000.0
    assert out["deductible"] == 6000.0
    assert out["adjustment"] == 4000.0


def test_entertainment_deduction_zero_revenue():
    out = entertainment_deduction(1000, 0)
    assert out["deductible"] == 0.0
    assert out["adjustment"] == 1000.0


# ---------------------------------------------------------------------------
# 通用四则运算（ast 解析，禁用 eval）
# ---------------------------------------------------------------------------


def test_calculate_109500_div_2_is_54750():
    out = calculate("109500/2")
    assert out["result"] == 54750.0
    assert out["basis"] == "tax-calc"
    _assert_shape(out)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("350000*1%", 3500.0),
        ("100000*60%", 60000.0),
        ("(10000-5000-2000)*3", 9000.0),
        ("（100000-5000）*3%", 2850.0),  # 全角括号 + 百分号
        ("2+2*3", 8.0),
        ("(2+3)*4", 20.0),
        ("10-2.5", 7.5),
    ],
)
def test_calculate_supported_expressions(expression, expected):
    assert calculate(expression)["result"] == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("0.005", 0.01),  # ROUND_HALF_UP（银行家舍入会得到 0.0）
        ("0.015", 0.02),
        ("2.675", 2.68),
    ],
)
def test_calculate_rounds_half_up_to_2_places(expression, expected):
    assert calculate(expression)["result"] == expected


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os')",
        "eval('1+1')",
        "1/0",
        "10**3",
        "1+abc",
        "()",
        "1+2; 3",
        "",
        "   ",
        "1" * 201,
    ],
)
def test_calculate_rejects_illegal_expressions(expression):
    with pytest.raises((ValueError, TaxCalcError)):
        calculate(expression)


def test_calculate_requires_string():
    with pytest.raises(ValueError):
        calculate(123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Tool calling 对外契约：TAX_CALC_TOOLS / execute_tool
# ---------------------------------------------------------------------------


def test_tax_calc_tools_schema_basics():
    assert isinstance(TAX_CALC_TOOLS, list)
    assert len(TAX_CALC_TOOLS) == 6
    names = {tool["function"]["name"] for tool in TAX_CALC_TOOLS}
    assert names == EXPECTED_TOOL_NAMES
    for tool in TAX_CALC_TOOLS:
        assert tool["type"] == "function"
        function = tool["function"]
        # 极简 schema：不再包含 description（省 token），只保留调用必需的结构字段
        assert "description" not in function
        parameters = function["parameters"]
        assert parameters["type"] == "object"
        properties = parameters["properties"]
        assert isinstance(properties, dict) and properties
        for required in parameters.get("required", []):
            assert required in properties
        for prop_name, prop in properties.items():
            assert "type" in prop, f"{function['name']}.{prop_name} 缺少 type"
            assert "description" not in prop, f"{function['name']}.{prop_name} 不应再带 description"


def test_tax_calc_tools_names_and_parameters_unchanged():
    """压缩 schema 后，6 个工具名与全部参数名（含顺序）必须保持不变。"""
    assert len(TAX_CALC_TOOLS) == 6
    actual = {
        tool["function"]["name"]: list(tool["function"]["parameters"]["properties"])
        for tool in TAX_CALC_TOOLS
    }
    assert actual == EXPECTED_TOOL_PARAMS


def test_tax_calc_tools_json_size_is_minimal():
    """schema 会进入每轮 prompt，必须保持精简，避免拖慢首 token。

    当前只保留调用必需的结构字段（无任何 description），实测下限约 1539 字符；
    这里用 1540 作护栏防止后续误加回描述/冗余字段。
    """
    size = len(json.dumps(TAX_CALC_TOOLS, ensure_ascii=False))
    assert size <= 1540, f"TAX_CALC_TOOLS 过大（{size} 字符），会拖慢首 token"


def _tool_names(tools: list[dict]) -> list[str]:
    return [tool["function"]["name"] for tool in tools]


@pytest.mark.parametrize(("policy_id", "expected"), EXPECTED_POLICY_TOOLS.items())
def test_select_tools_maps_each_calc_policy(policy_id, expected):
    selected = select_tools([policy_id])
    assert _tool_names(selected) == expected
    # 返回的必须是全量 schema 中的同一条目（不复制、不改写）
    full = {tool["function"]["name"]: tool for tool in TAX_CALC_TOOLS}
    for tool in selected:
        assert tool == full[tool["function"]["name"]]


def test_select_tools_dedupes_and_keeps_first_policy_order():
    assert _tool_names(
        select_tools(["vat-small-threshold", "vat-small-rate", "sme-income-tax"])
    ) == ["small_vat", "sme_income_tax", "calculate"]
    assert _tool_names(select_tools(["sme-income-tax", "vat-small-rate"])) == [
        "sme_income_tax",
        "small_vat",
        "calculate",
    ]
    # 同一工具被多个政策命中只出现一次，calculate 也只附带一次
    assert _tool_names(
        select_tools(["vat-small-rate", "vat-small-threshold", "vat-small-rate"])
    ) == ["small_vat", "calculate"]


def test_select_tools_empty_policy_ids_get_no_tools():
    """D6 §0 Step0：general（无命中政策）不下发工具；policy 路径始终有 calculate 兜底。"""
    assert select_tools([]) == []
    assert select_tools(None) == []  # type: ignore[arg-type]
    assert select_tools(()) == []


@pytest.mark.parametrize(
    "policy_id",
    ["digital-invoice", "filing-calendar-2026", "vat-general-rates", "owner-withdrawal-tax", "rd-super-deduction"],
)
def test_select_tools_non_calc_policy_still_gets_calculate(policy_id):
    """没有专用计算器命中的 policy 回答也返回 [calculate]（模型不再心算）。"""
    selected = select_tools([policy_id])
    assert _tool_names(selected) == ["calculate"]
    assert selected[0] == {tool["function"]["name"]: tool for tool in TAX_CALC_TOOLS}["calculate"]


def test_select_tools_keeps_calc_tools_alongside_calculate_fallback():
    assert _tool_names(select_tools(["digital-invoice"])) == ["calculate"]
    # 无计算政策不影响专用计算器的命中与顺序
    assert _tool_names(select_tools(["digital-invoice", "sme-income-tax"])) == [
        "sme_income_tax",
        "calculate",
    ]
    assert select_tools(["digital-invoice", "sme-income-tax"]) == select_tools(["sme-income-tax"])


def test_select_tools_ignores_invalid_entries_but_keeps_calculate():
    assert select_tools([None, 123, "sme-income-tax"]) == select_tools(["sme-income-tax"])  # type: ignore[list-item]
    assert _tool_names(select_tools([None, 123])) == ["calculate"]


def test_select_tools_includes_calculate_once():
    selected = select_tools(
        ["vat-small-rate", "sme-income-tax", "individual-business-iit"]
    )
    assert _tool_names(selected) == [
        "small_vat",
        "sme_income_tax",
        "business_income_tax",
        "calculate",
    ]


def test_select_tools_subsets_are_compact_and_full_schema_unchanged():
    """单政策子集 json.dumps 后 ≤1100 字符；全部工具 schema 仍保留、未被修改。"""
    for policy_id in EXPECTED_POLICY_TOOLS:
        subset = select_tools([policy_id])
        assert subset, f"{policy_id} 未命中工具"
        size = len(json.dumps(subset, ensure_ascii=False))
        assert size <= 1100, f"{policy_id} 子集过大：{size} 字符"
    # 非计算政策只下发 calculate，体积最小
    fallback = select_tools(["vat-general-rates"])
    assert _tool_names(fallback) == ["calculate"]
    assert len(json.dumps(fallback, ensure_ascii=False)) <= 1100
    # select_tools 不修改全量 schema（长度、顺序不变）
    assert _tool_names(TAX_CALC_TOOLS) == [
        "small_vat",
        "sme_income_tax",
        "business_income_tax",
        "wage_iit_month",
        "entertainment_deduction",
        "calculate",
    ]


def test_tax_calc_tools_enums_and_ranges():
    parameters = {tool["function"]["name"]: tool["function"]["parameters"] for tool in TAX_CALC_TOOLS}

    vat_props = parameters["small_vat"]["properties"]
    assert vat_props["period"]["enum"] == ["quarter", "month"]
    assert vat_props["city_tier"]["enum"] == ["urban", "county", "other"]
    assert vat_props["tax_included"]["type"] == "boolean"
    assert vat_props["sales"]["type"] == "number"
    assert vat_props["sales"]["minimum"] == 0
    assert parameters["small_vat"]["required"] == ["sales"]

    for name in ("sme_income_tax", "business_income_tax"):
        prop = parameters[name]["properties"]["taxable_income"]
        assert prop["type"] == "number" and prop["minimum"] == 0
        assert parameters[name]["required"] == ["taxable_income"]

    wage_props = parameters["wage_iit_month"]["properties"]
    assert wage_props["month"]["type"] == "integer"
    assert wage_props["month"]["minimum"] == 1 and wage_props["month"]["maximum"] == 12
    assert parameters["wage_iit_month"]["required"] == ["monthly_salary", "social_insurance"]

    assert parameters["entertainment_deduction"]["required"] == ["expense", "revenue"]
    assert parameters["calculate"]["required"] == ["expression"]
    assert parameters["calculate"]["properties"]["expression"]["type"] == "string"


def test_execute_tool_dispatches_to_every_calculator():
    vat = execute_tool("small_vat", {"sales": 350000, "period": "quarter"})
    assert vat["result"] == 3500.0 and vat["surcharges"] == 210.0

    assert execute_tool("sme_income_tax", {"taxable_income": 2000000})["result"] == 100000.0
    assert execute_tool("business_income_tax", {"taxable_income": 500000})["result"] == 54750.0
    assert (
        execute_tool(
            "wage_iit_month",
            {"monthly_salary": 10000, "social_insurance": 2000, "month": 2},
        )["result"]
        == 90.0
    )
    entertainment = execute_tool(
        "entertainment_deduction", {"expense": 100000, "revenue": 10000000}
    )
    assert entertainment["deductible"] == 50000.0
    assert entertainment["adjustment"] == 50000.0
    assert execute_tool("calculate", {"expression": "109500/2"})["result"] == 54750.0
    _assert_shape(execute_tool("calculate", {"expression": "1+1"}))


def test_execute_tool_applies_optional_defaults():
    vat = execute_tool("small_vat", {"sales": 350000})
    assert vat["period"] == "quarter"
    assert vat["city_tier"] == "urban"
    assert vat["result"] == 3500.0

    wage = execute_tool("wage_iit_month", {"monthly_salary": 10000, "social_insurance": 2000})
    assert wage["month"] == 1
    assert wage["result"] == 90.0


def test_execute_tool_rejects_unknown_tool():
    with pytest.raises(TaxCalcError) as excinfo:
        execute_tool("calc_business_income_tax", {"taxable_income": 500000})
    assert "未知" in str(excinfo.value)
    with pytest.raises(TaxCalcError):
        execute_tool("", {})


def test_execute_tool_rejects_negative_numbers():
    with pytest.raises(TaxCalcError) as excinfo:
        execute_tool("business_income_tax", {"taxable_income": -1})
    assert "负数" in str(excinfo.value)
    with pytest.raises(TaxCalcError):
        execute_tool("small_vat", {"sales": -0.01})
    with pytest.raises(TaxCalcError):
        execute_tool("wage_iit_month", {"monthly_salary": -100, "social_insurance": 0})


def test_execute_tool_rejects_wrong_types():
    for arguments in ({"taxable_income": "500000"}, {"taxable_income": True}):
        with pytest.raises(TaxCalcError):
            execute_tool("business_income_tax", arguments)
    with pytest.raises(TaxCalcError):
        execute_tool("small_vat", {"sales": 350000, "tax_included": "true"})
    with pytest.raises(TaxCalcError):
        execute_tool("wage_iit_month", {"monthly_salary": 10000, "social_insurance": 2000, "month": "2"})
    with pytest.raises(TaxCalcError):
        execute_tool("calculate", {"expression": 109500})


def test_execute_tool_rejects_invalid_enums_and_ranges():
    with pytest.raises(TaxCalcError):
        execute_tool("small_vat", {"sales": 350000, "period": "year"})
    with pytest.raises(TaxCalcError):
        execute_tool("small_vat", {"sales": 350000, "city_tier": "village"})
    with pytest.raises(TaxCalcError):
        execute_tool("wage_iit_month", {"monthly_salary": 10000, "social_insurance": 2000, "month": 13})
    with pytest.raises(TaxCalcError):
        execute_tool("wage_iit_month", {"monthly_salary": 10000, "social_insurance": 2000, "month": 0})
    with pytest.raises(TaxCalcError):
        execute_tool("wage_iit_month", {"monthly_salary": 10000, "social_insurance": 2000, "month": 2.5})


def test_execute_tool_rejects_missing_unknown_and_non_dict_arguments():
    with pytest.raises(TaxCalcError) as excinfo:
        execute_tool("small_vat", {})
    assert "缺少必填参数" in str(excinfo.value)

    with pytest.raises(TaxCalcError) as excinfo:
        execute_tool("small_vat", {"sales": 350000, "foo": 1})
    assert "不支持参数" in str(excinfo.value)

    with pytest.raises(TaxCalcError):
        execute_tool("business_income_tax", None)

    with pytest.raises(TaxCalcError) as excinfo:
        execute_tool("calculate", "109500/2")
    assert "JSON 对象" in str(excinfo.value)


def test_execute_tool_calculate_errors_are_chinese():
    with pytest.raises(TaxCalcError) as excinfo:
        execute_tool("calculate", {"expression": "__import__('os')"})
    assert "表达式" in str(excinfo.value)
