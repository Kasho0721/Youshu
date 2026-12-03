"""D4.7 / D40-4 路由回归评估脚本（真实 LLM 端点，手动运行，不属于 pytest）。

用法：
    cd backend && .venv/bin/python scripts/eval_routing.py

会真实调用 Qwen 路由，打印每条 ✓/✗、ids、data、latency，最后给出
「N/24 正确，平均 Xs」。不要在 CI / pytest 里运行。

D40-4：
- 每条用例增加期望的 data 标记（是否为本企业自己的数据问题）；
- 原有的 17 条主用例 + 1 条追问全部保留，除「这个月几号前要报税」按月申报
  属于本企业申报情形外，其余期望 data=false；
- 新增 6 条本企业数据问题：这些问题允许路由返回任意政策 id（expected_ids=None
  表示不校验 ids），只校验 data=true。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.router import route  # noqa: E402

# 主用例：(问题, 可接受的政策 id 集合或 None=不校验, 期望 data)；
# 空集合表示应返回空 id。
CASES: list[tuple[str, set[str] | None, bool]] = [
    ("公司一年利润100万交多少所得税", {"sme-income-tax"}, False),
    ("这个月几号前要报税", {"filing-calendar-2026"}, True),
    ("个体户一年赚50万交多少税", {"individual-business-iit"}, False),
    ("员工工资要代扣个税吗？", {"iit-wage-withholding"}, False),
    ("公司必须给员工交社保吗？", {"social-insurance"}, False),
    ("员工说不要社保行不行", {"social-insurance"}, False),
    ("发票开错了怎么红冲？", {"invoice-red-letter"}, False),
    ("老板从公司拿钱要交什么税？", {"owner-withdrawal-tax"}, False),
    ("研发费用加计扣除比例是多少？", {"rd-super-deduction"}, False),
    ("一般纳税人增值税税率是多少？", {"vat-general-rates"}, False),
    ("年销售额超过多少要转一般纳税人", {"vat-general-rates", "vat-small-rate"}, False),
    ("能开专票吗", {"vat-small-threshold", "vat-small-rate"}, False),
    ("请客户吃饭的发票能抵扣吗", {"vat-input-nondeductible", "eit-expense-deduction"}, False),
    ("小规模纳税人季度销售额多少以内免增值税？", {"vat-small-threshold"}, False),
    ("怎么申请美国绿卡", set(), False),
    ("出口退税怎么办理？", set(), False),
    ("今天天气怎么样", set(), False),
    # D40-4：6 条本企业数据问题（ids 可能因措辞不同而不同，只校验 data=true）
    ("我这季度要交多少增值税", None, True),
    ("上个月招待费花了多少", None, True),
    ("今年收入多少", None, True),
    ("还有哪些没申报", None, True),
    ("张三那张餐饮发票多少钱", None, True),
    ("我们公司利润多少", None, True),
]

# 第 18 条：追问（带上一问）
FOLLOW_UP_PREVIOUS = "小规模纳税人季度销售额多少以内免增值税？"
FOLLOW_UP_CURRENT = "那开专票呢？"
FOLLOW_UP_EXPECTED = {"vat-small-threshold", "vat-small-rate"}
FOLLOW_UP_EXPECTED_DATA = False


def is_correct(
    expected_ids: set[str] | None,
    doc_ids: list[str],
    expected_data: bool,
    needs_data: bool,
) -> bool:
    """政策 ids 与 data 标记都符合预期才算正确。

    expected_ids=None 表示不校验 ids（本企业数据问题的政策命中允许波动）。
    """
    if needs_data is not expected_data:
        return False
    if expected_ids is None:
        return True
    if not expected_ids:
        return doc_ids == []
    return bool(set(doc_ids) & expected_ids)


def _format_expected(expected: set[str] | None) -> str:
    if expected is None:
        return "（不校验）"
    return "/".join(sorted(expected)) if expected else "（空）"


async def main() -> None:
    total = len(CASES) + 1
    correct = 0
    latencies: list[float] = []

    for question, expected_ids, expected_data in CASES:
        started = time.perf_counter()
        result = await route(question)
        elapsed = time.perf_counter() - started
        latencies.append(elapsed)
        ok = is_correct(expected_ids, result.doc_ids, expected_data, result.needs_data)
        correct += int(ok)
        print(
            f"{'✓' if ok else '✗'} {question} -> ids={result.doc_ids} "
            f"expected={_format_expected(expected_ids)} data={result.needs_data} "
            f"expected_data={expected_data} method={result.method} {elapsed:.2f}s"
        )

    started = time.perf_counter()
    result = await route(FOLLOW_UP_CURRENT, previous_question=FOLLOW_UP_PREVIOUS)
    elapsed = time.perf_counter() - started
    latencies.append(elapsed)
    ok = is_correct(
        FOLLOW_UP_EXPECTED,
        result.doc_ids,
        FOLLOW_UP_EXPECTED_DATA,
        result.needs_data,
    )
    correct += int(ok)
    print(
        f"{'✓' if ok else '✗'} [追问] {FOLLOW_UP_PREVIOUS} → {FOLLOW_UP_CURRENT} "
        f"-> ids={result.doc_ids} expected={_format_expected(FOLLOW_UP_EXPECTED)} "
        f"data={result.needs_data} expected_data={FOLLOW_UP_EXPECTED_DATA} "
        f"method={result.method} {elapsed:.2f}s"
    )

    average = sum(latencies) / len(latencies) if latencies else 0.0
    print(f"\n{correct}/{total} 正确，平均 {average:.2f}s")


if __name__ == "__main__":
    asyncio.run(main())
