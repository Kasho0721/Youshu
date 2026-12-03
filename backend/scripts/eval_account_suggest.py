"""D27：Qwen 科目建议评测（真实调用 Qwen，手动运行，不属于 pytest）。

用法：
    cd backend
    .venv/bin/python scripts/eval_account_suggest.py                # 批发零售 + 信息技术
    .venv/bin/python scripts/eval_account_suggest.py --industry 批发零售
    .venv/bin/python scripts/eval_account_suggest.py --limit 10 --json --verbose

每个行业跑 60 条虚构用例：收入 25 条按该行业收入列表给出期望（第一项是默认值），
支出 35 条沿用 ALGO-4（覆盖 8 个一级科目）。默认只打印各行业计数与召回率，
--verbose 才逐条打印（样本全部为虚构数据，不含真实公司名/税号/发票号）。

阈值（ALGO-4 任务书 + D27）：
- 分类 top-1 准确率 ≥ 85%
- 收入分类每个 ≥ 80%（按该行业列表）
- 支出 8 个一级科目每个召回率 ≥ 75%
- 重点二级（业务招待/餐饮/采购成本/广告宣传）≥ 80%
- 一级科目 top-1 准确率 ≥ 95%
- 非法/自造输出率 = 0%
- P95 延迟 ≤ 3s；超时率 ≤ 2%
- 理由质量人工 1–5 分平均 ≥ 4.0（--verbose 打印理由样本，需人工打分）

Qwen 凭证不可用时打印 "skipped: <原因>"（缺少 QWEN_BASE_URL / QWEN_API_KEY / QWEN_MODEL）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import settings  # noqa: E402
from app.services.account_suggest import suggest_category_detailed  # noqa: E402
from app.services.categories import category_subject_name  # noqa: E402

# 收入用例：每个行业 25 条（行业收入列表里的每一类都覆盖；第一项是识别默认值）。
INCOME_CASES_BY_INDUSTRY: dict[str, list[tuple[str, str]]] = {
    "批发零售": [
        # 商品销售收入（第一项/默认）
        ("销售商品批次 A", "商品销售收入"),
        ("销售 10 箱饮料给超市", "商品销售收入"),
        ("收到商品货款", "商品销售收入"),
        ("出售库存商品一批", "商品销售收入"),
        ("销售日用百货", "商品销售收入"),
        ("销售家电一批", "商品销售收入"),
        ("零售收银汇总入账", "商品销售收入"),
        ("销售食品礼盒", "商品销售收入"),
        ("批发服装一批", "商品销售收入"),
        ("销售办公耗材给客户", "商品销售收入"),
        ("商品促销活动销售收入", "商品销售收入"),
        ("销售数码产品一批", "商品销售收入"),
        # 租赁收入
        ("出租闲置仓库 3 个月租金", "租赁收入"),
        ("出租办公用房租金", "租赁收入"),
        ("设备租赁费", "租赁收入"),
        ("车辆出租收入", "租赁收入"),
        ("出租货架收入", "租赁收入"),
        ("仓库租金收入", "租赁收入"),
        ("出租冷库收入", "租赁收入"),
        # 其他收入（营业外）
        ("收到政府稳岗补贴", "其他收入"),
        ("收到财政补助", "其他收入"),
        ("固定资产处置收益", "其他收入"),
        ("收到供应商违约赔偿", "其他收入"),
        ("收到捐赠收入", "其他收入"),
        ("收到保险理赔款", "其他收入"),
    ],
    "信息技术": [
        # 软件服务（第一项/默认）
        ("为客户定制开发管理系统一期款", "软件服务"),
        ("SaaS 订阅费", "软件服务"),
        ("软件实施服务费", "软件服务"),
        ("云服务收入", "软件服务"),
        ("平台技术服务费", "软件服务"),
        # 产品收入
        ("销售 10 套软件产品授权", "产品收入"),
        ("销售硬件设备一批", "产品收入"),
        ("出售自产软件产品", "产品收入"),
        ("收到产品货款", "产品收入"),
        ("销售服务器整机给客户", "产品收入"),
        # 维护收入
        ("年度软件维保服务费", "维护收入"),
        ("设备保修期外维修费", "维护收入"),
        ("技术支持服务费", "维护收入"),
        ("系统巡检服务费", "维护收入"),
        ("按次维修收入", "维护收入"),
        # 租赁收入
        ("出租闲置服务器 3 个月租金", "租赁收入"),
        ("出租办公用房租金", "租赁收入"),
        ("设备租赁费", "租赁收入"),
        ("车辆出租收入", "租赁收入"),
        ("仓库出租收入", "租赁收入"),
        # 其他收入（营业外）
        ("收到政府稳岗补贴", "其他收入"),
        ("收到财政补助", "其他收入"),
        ("固定资产处置收益", "其他收入"),
        ("收到供应商违约赔偿", "其他收入"),
        ("收到捐赠收入", "其他收入"),
    ],
}

# 支出用例 35 条：与 ALGO-4 一致，覆盖 8 个一级科目。
EXPENSE_CASES: list[tuple[str, str]] = [
    ("采购服务器及配件一批", "采购成本"),
    ("车间生产工人工资", "生产人工"),
    ("外包开发项目款", "外包成本"),
    ("原材料入库运输费", "直接运输/仓储"),
    ("采购原材料货款", "采购成本"),
    ("出租服务器折旧", "出租资产折旧"),
    ("出租房屋维修费", "出租资产维护"),
    ("出租业务耗用材料", "其他业务材料"),
    ("城建税及教育费附加", "城建税及附加"),
    ("合同印花税", "印花税"),
    ("办公用房房产税", "房产税"),
    ("投放朋友圈广告", "广告宣传"),
    ("宴请客户餐费", "业务招待"),
    ("客户日常用餐费", "餐饮"),
    ("销售人员工资", "销售人员薪酬"),
    ("销售商品运费", "运输费"),
    ("支付销售佣金", "销售佣金"),
    ("行政人员工资", "人工薪酬"),
    ("办公室季度租金及物业费", "房租物业"),
    ("办公室水电费", "水电"),
    ("采购办公用品", "办公用品"),
    ("宽带话费", "通讯网络"),
    ("支付管理咨询费", "咨询服务"),
    ("采购财务软件服务", "软件/信息服务采购"),
    ("办公设备折旧", "折旧摊销"),
    ("员工出差机票住宿", "差旅交通"),
    ("员工团建聚餐", "职工福利费"),
    ("银行转账手续费", "银行手续费"),
    ("银行贷款利息", "利息支出"),
    ("美元结汇汇兑损失", "汇兑损益"),
    ("税务滞纳金", "罚款滞纳金"),
    ("公益捐赠支出", "捐赠支出"),
    ("固定资产报废损失", "资产报废/盘亏"),
    ("季度企业所得税预缴", "企业所得税"),
    ("年度企业所得税汇算清缴", "企业所得税"),
]

KEY_CATEGORIES = {"业务招待", "餐饮", "采购成本", "广告宣传"}
THRESHOLDS = {
    "category_accuracy": 0.85,
    "income_recall": 0.80,
    "expense_subject_recall": 0.75,
    "key_category_recall": 0.80,
    "subject_accuracy": 0.95,
    "invalid_rate_max": 0.0,
    "p95_latency_ms": 3000,
    "timeout_rate_max": 0.02,
}


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * 0.95) - 1)
    return ordered[index]


def _expected_subject(category: str) -> str:
    return category_subject_name(category)


def build_cases(industry: str) -> list[tuple[str, str, str]]:
    """某行业的 60 条用例：收入 25 条按行业列表 + 支出 35 条（与 ALGO-4 相同）。"""
    income_cases = INCOME_CASES_BY_INDUSTRY[industry]
    return [
        *[("income", summary, expected) for summary, expected in income_cases],
        *[("expense", summary, expected) for summary, expected in EXPENSE_CASES],
    ]


def _credentials_missing_reason() -> str | None:
    """返回缺少的 Qwen 配置项名称；齐全时返回 None（绝不打印配置值）。"""
    missing = [
        name
        for name, value in (
            ("QWEN_BASE_URL", settings.qwen_base_url),
            ("QWEN_API_KEY", settings.qwen_api_key),
            ("QWEN_MODEL", settings.qwen_model),
        )
        if not (value or "").strip()
    ]
    return "、".join(missing) if missing else None


async def run(industry: str, limit: int | None = None, *, verbose: bool = False) -> dict[str, Any]:
    company = SimpleNamespace(industry=industry)
    cases = build_cases(industry)
    if limit:
        cases = cases[:limit]
    results: list[dict[str, Any]] = []
    for index, (direction, summary, expected) in enumerate(cases, start=1):
        started = time.perf_counter()
        outcome = await suggest_category_detailed(
            direction=direction,
            company=company,
            item_summary=summary,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        suggestion = outcome.suggestion
        actual = suggestion["category"] if suggestion else None
        expected_subject = _expected_subject(expected)
        actual_subject = suggestion["subject"] if suggestion else None
        ok = actual == expected
        results.append(
            {
                "index": index,
                "industry": industry,
                "direction": direction,
                "summary": summary,
                "expected": expected,
                "expected_subject": expected_subject,
                "actual": actual,
                "actual_subject": actual_subject,
                "reason": suggestion["reason"] if suggestion else "",
                "status": outcome.status,
                "latency_ms": outcome.latency_ms or elapsed_ms,
                "ok": ok,
                "ok_subject": actual_subject == expected_subject,
            }
        )
        if verbose:
            mark = "✓" if ok else "✗"
            print(
                f"{mark} {index:02d} [{industry}/{direction}] {summary} -> "
                f"{actual or '（无建议）'} expected={expected} "
                f"subject={actual_subject or '-'} status={outcome.status} "
                f"{outcome.latency_ms}ms"
            )
    return _summary(industry, results)


def _summary(industry: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(results) or 1
    category_correct = sum(1 for item in results if item["ok"])
    subject_correct = sum(1 for item in results if item["ok_subject"])
    invalid = sum(1 for item in results if item["status"] in {"invalid", "declined"})
    timeouts = sum(1 for item in results if item["status"] == "timeout")
    latencies = [float(item["latency_ms"]) for item in results]

    def recall(predicate) -> float:
        subset = [item for item in results if predicate(item)]
        if not subset:
            return 1.0
        return sum(1 for item in subset if item["ok"]) / len(subset)

    income_categories = sorted(
        {item["expected"] for item in results if item["direction"] == "income"}
    )
    expense_subjects = sorted(
        {item["expected_subject"] for item in results if item["direction"] == "expense"}
    )
    income_recall = {
        category: recall(lambda item, c=category: item["expected"] == c)
        for category in income_categories
    }
    expense_recall = {
        subject: recall(lambda item, s=subject: item["expected_subject"] == s)
        for subject in expense_subjects
    }
    key_recall = {
        category: recall(lambda item, c=category: item["expected"] == c)
        for category in sorted(KEY_CATEGORIES)
    }

    summary = {
        "industry": industry,
        "total": len(results),
        "category_accuracy": category_correct / total,
        "subject_accuracy": subject_correct / total,
        "invalid_count": invalid,
        "invalid_rate": invalid / total,
        "timeout_count": timeouts,
        "timeout_rate": timeouts / total,
        "average_latency_ms": sum(latencies) / total,
        "p95_latency_ms": _p95(latencies),
        "income_recall": income_recall,
        "expense_subject_recall": expense_recall,
        "key_category_recall": key_recall,
        "thresholds": THRESHOLDS,
    }
    passed = (
        summary["category_accuracy"] >= THRESHOLDS["category_accuracy"]
        and summary["subject_accuracy"] >= THRESHOLDS["subject_accuracy"]
        and all(value >= THRESHOLDS["income_recall"] for value in income_recall.values())
        and all(
            value >= THRESHOLDS["expense_subject_recall"]
            for value in expense_recall.values()
        )
        and all(value >= THRESHOLDS["key_category_recall"] for value in key_recall.values())
        and summary["invalid_rate"] <= THRESHOLDS["invalid_rate_max"]
        and summary["p95_latency_ms"] <= THRESHOLDS["p95_latency_ms"]
        and summary["timeout_rate"] <= THRESHOLDS["timeout_rate_max"]
    )
    summary["passed"] = passed
    return {"summary": summary, "results": results}


def _print_summary(summary: dict[str, Any]) -> None:
    print(f"\n== {summary['industry']} ==")
    print(
        f"分类 top-1：{summary['category_accuracy']:.1%}；"
        f"一级科目 top-1：{summary['subject_accuracy']:.1%}；"
        f"非法/拒答：{summary['invalid_count']}；超时：{summary['timeout_count']}；"
        f"用例：{summary['total']}"
    )
    print(
        f"平均延迟 {summary['average_latency_ms']:.0f}ms，P95 {summary['p95_latency_ms']:.0f}ms"
    )
    print(f"收入各类召回：{summary['income_recall']}")
    print(f"支出各科目召回：{summary['expense_subject_recall']}")
    print(f"重点二级召回：{summary['key_category_recall']}")
    print(f"阈值：{'通过' if summary['passed'] else '未通过'}")
    print("提示：--verbose 可查看逐条用例与理由样本（虚构数据，供人工 1–5 分评分）")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Qwen 科目建议评测（真实调用）")
    parser.add_argument(
        "--industry",
        action="append",
        choices=list(INCOME_CASES_BY_INDUSTRY),
        help="只评估指定行业（可重复；默认批发零售 + 信息技术）",
    )
    parser.add_argument("--limit", type=int, default=None, help="每个行业只跑前 N 条（冒烟用）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    parser.add_argument("--verbose", action="store_true", help="逐条打印用例（虚构数据）")
    args = parser.parse_args(argv)

    missing = _credentials_missing_reason()
    if missing is not None:
        print(f"skipped: 缺少 Qwen 配置（{missing}），未调用真实模型")
        return

    industries = args.industry or list(INCOME_CASES_BY_INDUSTRY)
    reports = []
    for industry in industries:
        report = asyncio.run(run(industry, args.limit, verbose=args.verbose))
        reports.append(report)
        _print_summary(report["summary"])

    if any(not report["summary"]["passed"] for report in reports):
        raise SystemExit(1)
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
