"""演示数据种子脚本（D8 体检/报表 demo 用）。

用法：
    cd backend
    DEMO_PASSWORD='你的演示密码' .venv/bin/python scripts/seed_demo.py
    # 指定基准日期（只生成该日期及以前的数据；默认今天）
    DEMO_PASSWORD='...' .venv/bin/python scripts/seed_demo.py --today 2026-10-18
    # 为指定账号（默认 demo；D43 评委账号用 judge）创建/重置演示数据
    DEMO_PASSWORD='...' .venv/bin/python scripts/seed_demo.py --username judge

- 创建/重置指定账号（默认 demo，密码只从环境变量 DEMO_PASSWORD 读取，绝不写进仓库）；
- 杭州、批发零售、小规模纳税人、有限公司，税号/人数/资产齐全；
- 默认按 2026-10-18 基准构造 2026 年 5–10 月共 6 个月台账（体检 81 分 / B）；
- 脚本幂等：重复运行只重置该账号及其数据，不影响其他账号；
- 样本数据全部为合成值，不含任何真实企业信息。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date as DateOnly
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import delete  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app.auth import hash_password  # noqa: E402
from app.db import engine, init_db  # noqa: E402
from app.models import (  # noqa: E402
    Company,
    Conversation,
    Employee,
    HealthReport,
    InvoiceFile,
    LedgerEntry,
    Message,
    User,
    utcnow,
)
from app.services import health_check, legal  # noqa: E402
from app.services.categories import category_subject_name  # noqa: E402

DEFAULT_USERNAME = "demo"
# 兼容可能存在的旧导入；脚本内部一律使用 DEFAULT_USERNAME / 实际传入的用户名。
DEMO_USERNAME = DEFAULT_USERNAME
DEMO_TAX_ID = "91330100MA2DEMO123"
_USERNAME_PATTERN = "^[a-z0-9_]{3,32}$"
_USERNAME_RE = re.compile(_USERNAME_PATTERN)
# 说明文档里的基准日期（默认使用 date.today()，可用 --today 覆盖）
DOC_REFERENCE_DATE = DateOnly(2026, 10, 18)
# D10-fix2 FIX-2：demo 企业入驻日期 = 第一笔台账日期（2026-05-10，本地日期语义）。
# 逾期只从入驻日（含）之后计算，否则 5 月会被误报 Q1 逾期（-15 分）。
# 09:00 UTC 在中美时区都落在 2026-05-10，本地日期语义稳定。
DEMO_CREATED_AT = datetime(2026, 5, 10, 9, 0, tzinfo=timezone.utc)


# 每个虚构对方单位固定一个税号；统计按税号分组，同一单位不能被拆成多行。
_COUNTERPARTY_TAX_IDS = {
    "杭州测试客户有限公司": "91330100MA2CUST001",
    "杭州测试供应商有限公司": "91330100MA2SUPP001",
}


def _counterparty_tax_id(name: str) -> str:
    return _COUNTERPARTY_TAX_IDS.get((name or "").strip(), "")


def _build_ledger_entries(company_id: int) -> list[LedgerEntry]:
    """构造 2026-05 ~ 2026-10 的 6 个月演示台账（金额单位：元）。"""
    now = utcnow()
    invoice_counter = 0

    def invoice_number() -> str:
        nonlocal invoice_counter
        invoice_counter += 1
        return f"1234567890123456{invoice_counter:04d}"

    def make(
        *,
        direction: str,
        day: DateOnly,
        amount: str,
        category: str,
        source: str,
        item_summary: str,
        needs_review: bool = False,
        counterparty: str = "",
    ) -> LedgerEntry:
        return LedgerEntry(
            company_id=company_id,
            direction=direction,
            date=day,
            counterparty_name=counterparty,
            counterparty_tax_id=_counterparty_tax_id(counterparty),
            item_summary=item_summary,
            amount=Decimal(amount),
            tax_rate=Decimal("0.01") if direction == "income" else Decimal("0"),
            tax_amount=Decimal("0.00"),
            total=Decimal(amount),
            category=category,
            subject=category_subject_name(category),
            invoice_number=invoice_number() if source == "invoice" else None,
            file_id=None,
            note="",
            source=source,
            needs_review=needs_review,
            review_notes="购买方名称/税号识别待核对" if needs_review else "",
            created_at=now,
            updated_at=now,
        )

    entries: list[LedgerEntry] = []
    # ---- 收入：5 月 9 万、6 月 9 万、Q3 每月 9 万（季度 27 万，未达起征点）、10 月 28 万 ----
    # demo 企业为「批发零售」，收入分类取该行业列表第一项「商品销售收入」（D27）。
    income_plan = [
        (DateOnly(2026, 5, 12), "50000", "销售商品批次 A"),
        (DateOnly(2026, 5, 26), "40000", "销售商品批次 B"),
        (DateOnly(2026, 6, 15), "90000", "销售商品批次 C"),
        (DateOnly(2026, 7, 15), "90000", "销售商品批次 D"),
        (DateOnly(2026, 8, 17), "90000", "销售商品批次 E"),
        (DateOnly(2026, 9, 15), "90000", "销售商品批次 F"),
        (DateOnly(2026, 10, 15), "200000", "销售商品批次 G"),
        (DateOnly(2026, 10, 17), "80000", "销售商品批次 H"),
    ]
    for day, amount, summary in income_plan:
        entries.append(
            make(
                direction="income",
                day=day,
                amount=amount,
                category="商品销售收入",
                source="invoice",
                item_summary=summary,
                counterparty="杭州测试客户有限公司",
            )
        )

    # ---- 支出：截至 2026-10-18 合计 51 万（无票支出 10 万 = 19.6%；业务招待 2 万超限） ----
    # 季度利润分布刻意让 Q3/Q4 税负率接近（check12 不误触发），10-20 的数据只在 --today>=10-20 时写入
    expense_plan = [
        (DateOnly(2026, 5, 10), "45000", "采购成本", "invoice", "采购货款批次 A"),
        (DateOnly(2026, 5, 20), "15000", "其他", "manual", "零星支出"),
        (DateOnly(2026, 6, 8), "140000", "采购成本", "invoice", "采购货款批次 B"),
        (DateOnly(2026, 6, 18), "10000", "业务招待", "invoice", "客户招待餐叙"),
        (DateOnly(2026, 6, 25), "25000", "房租物业", "invoice", "办公室租金"),
        (DateOnly(2026, 6, 28), "15000", "其他", "manual", "零星支出"),
        (DateOnly(2026, 7, 9), "30000", "采购成本", "invoice", "采购货款批次 C"),
        (DateOnly(2026, 7, 26), "10000", "其他", "manual", "零星支出"),
        (DateOnly(2026, 8, 11), "35000", "采购成本", "invoice", "采购货款批次 D"),
        (DateOnly(2026, 8, 29), "20000", "其他", "manual", "零星支出"),
        (DateOnly(2026, 9, 8), "5000", "采购成本", "invoice", "采购货款批次 E"),
        (DateOnly(2026, 9, 17), "10000", "业务招待", "invoice", "客户招待餐叙"),
        (DateOnly(2026, 9, 27), "40000", "餐饮", "manual", "团队用餐"),
        (
            DateOnly(2026, 10, 10),
            "60000",
            "采购成本",
            "invoice",
            "采购货款批次 F",
            True,
        ),
        (
            DateOnly(2026, 10, 13),
            "30000",
            "房租物业",
            "invoice",
            "办公室租金",
            True,
        ),
        (DateOnly(2026, 10, 16), "10000", "水电", "invoice", "水电费"),
        (DateOnly(2026, 10, 18), "10000", "办公用品", "invoice", "办公用品采购"),
        (DateOnly(2026, 10, 20), "10000", "通讯网络", "invoice", "宽带话费"),
    ]
    for item in expense_plan:
        day, amount, category, source, summary = item[:5]
        needs_review = bool(item[5]) if len(item) > 5 else False
        entries.append(
            make(
                direction="expense",
                day=day,
                amount=amount,
                category=category,
                source=source,
                item_summary=summary,
                needs_review=needs_review,
                counterparty="杭州测试供应商有限公司",
            )
        )
    return entries


def _validate_username(username: str) -> str:
    """校验账号名（小写字母/数字/下划线，3-32 位），返回原值。"""
    name = username or ""
    if not _USERNAME_RE.fullmatch(name):
        raise ValueError(f"账号名必须匹配 {_USERNAME_PATTERN}（收到 {username!r}）")
    return name


def _reset_account(session: Session, user: User) -> None:
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is not None:
        company_id = int(company.id)
        conversation_ids = [
            int(conversation.id)
            for conversation in session.exec(
                select(Conversation).where(Conversation.company_id == company_id)
            ).all()
        ]
        if conversation_ids:
            session.exec(
                delete(Message).where(Message.conversation_id.in_(conversation_ids))
            )
            session.exec(
                delete(Conversation).where(Conversation.id.in_(conversation_ids))
            )
        session.exec(delete(HealthReport).where(HealthReport.company_id == company_id))
        session.exec(delete(LedgerEntry).where(LedgerEntry.company_id == company_id))
        session.exec(delete(Employee).where(Employee.company_id == company_id))
        session.exec(delete(InvoiceFile).where(InvoiceFile.company_id == company_id))
        session.delete(company)
    session.delete(user)
    session.commit()


def seed_demo(
    password: str, *, today: DateOnly | None = None, username: str = DEFAULT_USERNAME
) -> dict:
    """创建/重置指定账号并写入演示台账；返回 {user_id, company_id, entry_count}。

    只会重置 username 对应的账号及其企业数据，其他账号（如 demo / judge）不受影响。
    """
    if not password:
        raise ValueError("演示账号密码不能为空：请通过 DEMO_PASSWORD 环境变量传入")
    account = _validate_username(username)
    reference = today or DateOnly.today()
    init_db()
    now = utcnow()
    with Session(engine) as session:
        existing = session.exec(
            select(User).where(User.username == account)
        ).first()
        if existing is not None:
            _reset_account(session, existing)

        user = User(
            username=account,
            password_hash=hash_password(password),
            # D19：演示/评委账号记录当前协议同意版本，避免演示被同意弹窗阻塞。
            agreed_terms_version=legal.LEGAL_VERSION,
            agreed_at=now,
            created_at=now,
        )
        session.add(user)
        session.commit()
        session.refresh(user)

        company = Company(
            user_id=int(user.id),
            name="杭州小企有数演示有限公司",
            short_name="小企有数演示",
            taxpayer_type="small",
            industry="批发零售",
            region="浙江省杭州市",
            # D20：demo 在杭州市区，城建税 7%
            city_tier="urban",
            # D21：demo 为按季申报的小规模纳税人
            vat_filing_period="quarter",
            tax_id=DEMO_TAX_ID,
            entity_type="company",
            employee_count=12,
            total_assets=Decimal("800000.00"),
            # 入驻日期固定为第一笔台账日期（2026-05-10），保证 demo 在任意 --today 下语义一致
            created_at=DEMO_CREATED_AT,
            updated_at=now,
        )
        session.add(company)
        session.commit()
        session.refresh(company)

        # FIX-3：只生成基准日期（含）以前的数据，避免未来日期台账与报表/体检口径不一致
        entries = [
            entry
            for entry in _build_ledger_entries(int(company.id))
            if entry.date <= reference
        ]
        for entry in entries:
            session.add(entry)
        session.commit()

        result = {
            "user_id": int(user.id),
            "company_id": int(company.id),
            "entry_count": len(entries),
            "reference_date": reference.isoformat(),
        }
    return result


def _print_expected(company_id: int, reference: DateOnly) -> None:
    from datetime import timedelta

    with Session(engine) as session:
        company = session.get(Company, company_id)
        entries = health_check.list_company_entries(session, company_id)
        if company is None:
            return
        for current in (reference, reference + timedelta(days=2)):
            payload = health_check.evaluate_company(company, entries, current)
            finding_text = "、".join(
                f"{finding['id']}({finding['severity']})"
                for finding in payload.get("findings", [])
                if finding["severity"] != "info"
            )
            info_count = sum(
                1 for finding in payload.get("findings", []) if finding["severity"] == "info"
            )
            print(
                f"  {current.isoformat()}：{payload.get('score')} 分 / "
                f"{payload.get('grade')}；风险：{finding_text or '无'}；info {info_count} 条"
            )


def _username_argument(value: str) -> str:
    """argparse 的 --username 校验：非法值以退出码 2 结束。"""
    try:
        return _validate_username(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="写入 D8 演示数据（幂等，仅重置指定账号）")
    parser.add_argument(
        "--username",
        default=DEFAULT_USERNAME,
        type=_username_argument,
        help="要创建/重置的账号名（默认 demo；评委账号用 judge）",
    )
    parser.add_argument(
        "--today",
        default=None,
        help="基准日期 YYYY-MM-DD（默认今天；只会生成该日期及以前的数据）",
    )
    return parser.parse_args(argv)


def _resolve_today(value: str | None) -> DateOnly:
    if not value:
        return DateOnly.today()
    try:
        return DateOnly.fromisoformat(value.strip())
    except ValueError:
        print(f"错误：--today 需要 YYYY-MM-DD 格式（收到 {value!r}）")
        raise SystemExit(2)


def main() -> None:
    args = _parse_args()
    account = _validate_username(args.username)
    reference = _resolve_today(args.today)
    password = os.environ.get("DEMO_PASSWORD", "").strip()
    if not password:
        print("错误：请先设置环境变量 DEMO_PASSWORD，例如：")
        print("  DEMO_PASSWORD='你的演示密码' .venv/bin/python scripts/seed_demo.py")
        raise SystemExit(1)
    result = seed_demo(password, today=reference, username=account)
    print("演示数据已写入（幂等，仅重置指定账号）：")
    print(f"  账号：{account}（密码来自 DEMO_PASSWORD）")
    print("  企业：杭州小企有数演示有限公司（小规模纳税人 / 批发零售 / 杭州）")
    print(
        f"  入驻日期：{DEMO_CREATED_AT.date().isoformat()}（= 首笔台账日期；"
        "逾期只从入驻日之后计算）"
    )
    print(f"  基准日期：{reference.isoformat()}（只生成该日期及以前的数据）")
    print(f"  台账：2026-05 ~ {reference.isoformat()}，共 {result['entry_count']} 笔")
    print("预期体检结果（基准日 / 两日后）：")
    _print_expected(result["company_id"], reference)
    print(
        "注意：10-26 的申报截止进入 7 天内后，check1（medium）会触发，"
        "分数会从 81/B 变为 73/C（用 --today 2026-10-20 可复现），这是预期行为。"
    )


if __name__ == "__main__":
    main()
