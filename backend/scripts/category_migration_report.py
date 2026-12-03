"""ALGO-4/D27：旧台账分类 → 按行业收入分类/成本费用科目的迁移报告（只读，不改库）。

用法：
    cd backend
    .venv/bin/python scripts/category_migration_report.py --db data/legacy.db
    .venv/bin/python scripts/category_migration_report.py --db data/legacy.db --json

报告内容：
- 旧分类 → 新分类的条数统计（按收入和支出分开；收入只保留并集内分类、
  旧「其它收入」改名「其他收入」、其他统一归主营业务收入，不再按关键词改判）；
- 新准则科目的条数分布；
- 低把握项清单（entry id、旧/新分类、原因、截断摘要），供人工抽检。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.categories import plan_entry_migration  # noqa: E402

_LOW_CONFIDENCE_PREVIEW = 30


def _resolve_db_path(value: str) -> Path:
    if value.startswith("sqlite:///"):
        value = value[len("sqlite:///") :]
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (BACKEND_DIR / path).resolve()
    return path


def build_report(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        raise FileNotFoundError(f"数据库不存在：{db_path}")
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(ledger_entry)").fetchall()
        }
        if not columns:
            raise RuntimeError("数据库里没有 ledger_entry 表")
        subject_expr = "subject" if "subject" in columns else "''"
        rows = connection.execute(
            "SELECT id, direction, category, item_summary, note, "
            f"{subject_expr} FROM ledger_entry ORDER BY id"
        ).fetchall()
    finally:
        connection.close()

    transitions: Counter[str] = Counter()
    subjects: Counter[str] = Counter()
    low_confidence: list[dict[str, Any]] = []
    changed = 0
    total = 0
    for entry_id, direction, category, item_summary, note, current_subject in rows:
        total += 1
        decision = plan_entry_migration(
            direction or "", category or "", item_summary or "", note or ""
        )
        old_category = (category or "").strip() or "(空)"
        transitions[f"{direction}: {old_category} → {decision.category}"] += 1
        subjects[f"{direction}: {decision.subject}"] += 1
        if old_category != decision.category or (current_subject or "") != decision.subject:
            changed += 1
        if decision.confidence == "low":
            preview = " ".join((item_summary or note or "").split())
            if len(preview) > _LOW_CONFIDENCE_PREVIEW:
                preview = preview[:_LOW_CONFIDENCE_PREVIEW] + "…"
            low_confidence.append(
                {
                    "id": int(entry_id),
                    "direction": direction,
                    "from": old_category,
                    "to": decision.category,
                    "subject": decision.subject,
                    "reason": decision.reason,
                    "summary": preview,
                }
            )

    return {
        "database": str(db_path),
        "total_entries": total,
        "changed_entries": changed,
        "transitions": dict(sorted(transitions.items())),
        "subjects": dict(sorted(subjects.items())),
        "low_confidence": low_confidence,
        "low_confidence_count": len(low_confidence),
    }


def _print_human(report: dict[str, Any]) -> None:
    print(f"数据库：{report['database']}")
    print(
        f"台账共 {report['total_entries']} 条；本次迁移会改变 "
        f"{report['changed_entries']} 条；低把握 {report['low_confidence_count']} 条"
    )
    print("\n旧分类 → 新分类：")
    for key, count in report["transitions"].items():
        print(f"  {key}：{count}")
    print("\n新准则科目分布：")
    for key, count in report["subjects"].items():
        print(f"  {key}：{count}")
    if report["low_confidence"]:
        print("\n低把握项（需人工抽检）：")
        for item in report["low_confidence"]:
            print(
                f"  #{item['id']} {item['direction']} {item['from']} → "
                f"{item['to']}（{item['reason']}）摘要：{item['summary'] or '（空）'}"
            )
    else:
        print("\n低把握项：无")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="ALGO-4 台账分类迁移报告（只读）")
    parser.add_argument(
        "--db",
        default=str(BACKEND_DIR / "data" / "app.db"),
        help="SQLite 文件路径或 sqlite:/// URL（默认 backend/data/app.db）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    report = build_report(_resolve_db_path(args.db))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)


if __name__ == "__main__":
    main()
