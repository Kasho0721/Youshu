"""发票识别真实端点评估脚本（手动运行，不属于 pytest；会真实调用 LLM）。

用法：
    cd backend && .venv/bin/python scripts/eval_invoice.py

- 遍历 backend/scripts/samples/ 下的发票文件（jpg/jpeg/png/webp/pdf/ofd/xml），
  逐个走 invoice_recognize.recognize_invoice，打印识别字段与耗时；
- 若 samples/expected.json 存在（gitignore，用户提供），逐字段比较并打印 ✓/✗；
- 样本与 expected.json 绝不提交仓库。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlmodel import Session  # noqa: E402

from app.db import init_db, engine  # noqa: E402
from app.models import Company  # noqa: E402
from app.services import invoice_recognize  # noqa: E402

SAMPLES_DIR = BACKEND_DIR / "scripts" / "samples"
EXPECTED_PATH = SAMPLES_DIR / "expected.json"
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".pdf", ".ofd", ".xml"}

COMPARE_FIELDS = (
    "invoice_number",
    "date",
    "seller_name",
    "seller_tax_id",
    "buyer_name",
    "buyer_tax_id",
    "amount",
    "tax_amount",
    "total",
    "category",
)


def _load_expected() -> dict:
    if not EXPECTED_PATH.exists():
        return {}
    try:
        return json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"! expected.json 读取失败，跳过比较：{exc}")
        return {}


def _expected_for(expected: dict, filename: str) -> dict | None:
    if filename in expected and isinstance(expected[filename], dict):
        return expected[filename]
    if "invoice_number" in expected:  # 单张样本时允许直接写字段
        return expected
    return None


def _format_value(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def _print_fields(fields: dict) -> None:
    print(
        "  fields: "
        f"number={fields.get('invoice_number')} date={fields.get('date')} "
        f"buyer={fields.get('buyer_name')}({fields.get('buyer_tax_id')}) "
        f"seller={fields.get('seller_name')}({fields.get('seller_tax_id')})"
    )
    print(
        f"          amount={_format_value(fields.get('amount'))} "
        f"tax={_format_value(fields.get('tax_amount'))} "
        f"total={_format_value(fields.get('total'))} "
        f"category={fields.get('category')} direction={fields.get('_direction')}"
    )


async def main() -> None:
    if not SAMPLES_DIR.is_dir():
        print(f"样本目录不存在：{SAMPLES_DIR}")
        return
    files = sorted(
        path
        for path in SAMPLES_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
    )
    if not files:
        print(f"样本目录为空：{SAMPLES_DIR}（放入真实发票后再运行）")
        return

    expected = _load_expected()
    if expected:
        print(f"已加载 expected.json，共 {len(expected)} 条")
    else:
        print("未找到 expected.json，仅打印识别结果")
    print("")

    init_db()
    # 方向判断只依赖 company.tax_id；可用环境变量 EVAL_COMPANY_TAX_ID 指定
    company = Company(
        id=0,
        user_id=0,
        name="评估样例企业",
        short_name="样例",
        taxpayer_type="small",
        tax_id=os.environ.get("EVAL_COMPANY_TAX_ID") or None,
    )

    total_correct = 0
    total_checked = 0
    latencies: list[float] = []

    with Session(engine) as session:
        for path in files:
            data = path.read_bytes()
            started = time.perf_counter()
            try:
                parsed, result = await invoice_recognize.recognize_invoice(
                    data, filename=path.name, company=company, session=session
                )
            except Exception as exc:  # noqa: BLE001 - 评估脚本逐文件容错
                print(f"✗ {path.name}: 识别失败：{exc}")
                print("")
                continue
            elapsed = time.perf_counter() - started
            latencies.append(elapsed)
            fields = dict(result.fields)
            fields["_direction"] = result.direction
            print(f"● {path.name}（{parsed.kind}，{parsed.page_count} 页，{elapsed:.2f}s）")
            _print_fields(fields)
            if result.warnings:
                print(f"  warnings: {result.warnings}")
            if result.risk_tips:
                print(f"  risk_tips: {[tip['doc_id'] for tip in result.risk_tips]}")

            expected_fields = _expected_for(expected, path.name)
            if expected_fields is not None:
                for name in COMPARE_FIELDS:
                    if name not in expected_fields:
                        continue
                    total_checked += 1
                    actual = fields.get(name)
                    wanted = expected_fields[name]
                    if isinstance(wanted, (int, float)) and isinstance(actual, (int, float)):
                        ok = abs(float(actual) - float(wanted)) <= 0.01
                    else:
                        ok = str(actual) == str(wanted)
                    total_correct += int(ok)
                    print(
                        f"  {'✓' if ok else '✗'} {name}: {_format_value(actual)}"
                        f"（期望 {_format_value(wanted)}）"
                    )
            print("")

    average = sum(latencies) / len(latencies) if latencies else 0.0
    if total_checked:
        print(f"字段正确 {total_correct}/{total_checked}，平均耗时 {average:.2f}s")
    else:
        print(f"完成 {len(latencies)} 个文件，平均耗时 {average:.2f}s")


if __name__ == "__main__":
    asyncio.run(main())
