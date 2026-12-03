"""数据库引擎、会话依赖与建表逻辑（SQLite + SQLModel）。"""

import logging
from pathlib import Path
from typing import Generator

from sqlalchemy.engine import Connection, Engine
from sqlmodel import Session, SQLModel, create_engine

from app.config import BACKEND_DIR, settings

logger = logging.getLogger(__name__)

_SQLITE_PREFIX = "sqlite:///"

# 轻量迁移：(表名, 列名, DDL)。SQLite 的 create_all 只创建缺失的表，不会给已存在的表补列，
# 因此旧库需要在这里补新增列；以后新增列按同样格式追加即可。
# 执行前用 PRAGMA table_info 检查列是否已存在，保证幂等。
_MIGRATIONS: list[tuple[str, str, str]] = [
    (
        "message",
        "basis",
        "ALTER TABLE message ADD COLUMN basis VARCHAR(16) NOT NULL DEFAULT 'policy'",
    ),
    (
        "message",
        "data_refs",
        "ALTER TABLE message ADD COLUMN data_refs TEXT NOT NULL DEFAULT '[]'",
    ),
    (
        "company",
        "tax_id",
        "ALTER TABLE company ADD COLUMN tax_id VARCHAR(18)",
    ),
    # D8：体检所需的台账/企业新字段（旧库补列，保持幂等）
    (
        "ledger_entry",
        "needs_review",
        "ALTER TABLE ledger_entry ADD COLUMN needs_review BOOLEAN NOT NULL DEFAULT 0",
    ),
    (
        "ledger_entry",
        "review_notes",
        "ALTER TABLE ledger_entry ADD COLUMN review_notes VARCHAR(2000) NOT NULL DEFAULT ''",
    ),
    (
        "company",
        "entity_type",
        "ALTER TABLE company ADD COLUMN entity_type VARCHAR(32) NOT NULL DEFAULT 'company'",
    ),
    (
        "company",
        "employee_count",
        "ALTER TABLE company ADD COLUMN employee_count INTEGER",
    ),
    (
        "company",
        "total_assets",
        "ALTER TABLE company ADD COLUMN total_assets NUMERIC(14, 2)",
    ),
    # D20：城建税档次（旧库补列；空值由回填迁移按 region 推断）
    (
        "company",
        "city_tier",
        "ALTER TABLE company ADD COLUMN city_tier VARCHAR(16) NOT NULL DEFAULT ''",
    ),
    # D21：增值税申报周期（旧库补列，默认按季，存量企业口径不变）
    (
        "company",
        "vat_filing_period",
        "ALTER TABLE company ADD COLUMN vat_filing_period VARCHAR(16) NOT NULL DEFAULT 'quarter'",
    ),
    # D19：用户协议/隐私政策同意版本与时间（旧用户 NULL）
    (
        "user",
        "agreed_terms_version",
        "ALTER TABLE user ADD COLUMN agreed_terms_version VARCHAR(32)",
    ),
    (
        "user",
        "agreed_at",
        "ALTER TABLE user ADD COLUMN agreed_at DATETIME",
    ),
    # ALGO-4/D27：台账准则科目（旧库补列；值由分类迁移 + 科目回填写入）
    (
        "ledger_entry",
        "subject",
        "ALTER TABLE ledger_entry ADD COLUMN subject VARCHAR(32) NOT NULL DEFAULT ''",
    ),
    # 报销人：支出账目关联员工名单（旧账目 NULL = 未指定）
    (
        "ledger_entry",
        "claimant_id",
        "ALTER TABLE ledger_entry ADD COLUMN claimant_id INTEGER REFERENCES employee(id)",
    ),
    # D31：报销明细与默认费用分组（旧库补列；功能默认关闭）
    (
        "ledger_entry",
        "expense_detail",
        "ALTER TABLE ledger_entry ADD COLUMN expense_detail VARCHAR(48) NOT NULL DEFAULT ''",
    ),
    (
        "company",
        "reimbursement_detail_enabled",
        "ALTER TABLE company ADD COLUMN reimbursement_detail_enabled BOOLEAN NOT NULL DEFAULT 0",
    ),
    (
        "company",
        "default_expense_group",
        "ALTER TABLE company ADD COLUMN default_expense_group VARCHAR(16) NOT NULL DEFAULT '管理费用'",
    ),
    # D32：二维码优先入账的 AI 状态/来源字段（旧行与手工账默认已完成）
    (
        "ledger_entry",
        "ai_status",
        "ALTER TABLE ledger_entry ADD COLUMN ai_status VARCHAR(16) NOT NULL DEFAULT 'done'",
    ),
    (
        "ledger_entry",
        "qr_fields",
        "ALTER TABLE ledger_entry ADD COLUMN qr_fields VARCHAR(64) NOT NULL DEFAULT ''",
    ),
    (
        "ledger_entry",
        "ai_attempts",
        "ALTER TABLE ledger_entry ADD COLUMN ai_attempts INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "ledger_entry",
        "ai_reviewed_at",
        "ALTER TABLE ledger_entry ADD COLUMN ai_reviewed_at DATETIME",
    ),
]


def _sqlite_file_path(db_url: str, *, base_dir: Path = BACKEND_DIR) -> Path | None:
    """从 sqlite:/// 形式的 URL 中取出文件路径（内存库返回 None）。

    FIX-5：相对路径一律基于 backend/（base_dir）解析，绝不使用 Path.cwd()。
    这样从仓库根或 backend/ 启动 uvicorn 会落在同一个数据库文件上。
    """
    if not db_url.startswith(_SQLITE_PREFIX):
        return None
    raw = db_url[len(_SQLITE_PREFIX) :]
    if not raw or raw.startswith(":memory:"):
        return None
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (base_dir / path).resolve()


def _database_url(db_url: str, *, base_dir: Path = BACKEND_DIR) -> str:
    """把 SQLite 相对路径规范成绝对路径 URL（sqlite:////abs/...）再交给 create_engine。

    create_engine 会按 Python 进程的 cwd 解释相对路径，因此必须在传入前解析。
    内存库与非 SQLite URL 原样返回。
    """
    path = _sqlite_file_path(db_url, base_dir=base_dir)
    if path is None:
        return db_url
    return f"{_SQLITE_PREFIX}{path.as_posix()}"


def _ensure_sqlite_dir(db_url: str, *, base_dir: Path = BACKEND_DIR) -> None:
    """确保 SQLite 文件所在目录存在（默认 backend/data/）。"""
    path = _sqlite_file_path(db_url, base_dir=base_dir)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)


def create_db_engine(db_url: str, *, base_dir: Path = BACKEND_DIR) -> Engine:
    """创建数据库引擎：SQLite 相对路径先解析为绝对路径（不随启动 cwd 变化）。"""
    _ensure_sqlite_dir(db_url, base_dir=base_dir)
    # check_same_thread=False：FastAPI 在线程池中执行同步依赖，需要允许跨线程复用连接
    connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}
    return create_engine(
        _database_url(db_url, base_dir=base_dir), echo=False, connect_args=connect_args
    )


engine = create_db_engine(settings.db_url)


def _table_columns(connection: Connection, table: str) -> set[str]:
    """返回指定表现有列名（表不存在时为空集合）。"""
    rows = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
    return {row[1] for row in rows}


def _run_sqlite_migrations(target_engine: Engine) -> None:
    """轻量迁移：按 (表名, 列名, DDL) 列表补齐旧库缺失的列，可重复执行。"""
    if target_engine.dialect.name != "sqlite":
        return
    with target_engine.begin() as connection:
        columns_by_table: dict[str, set[str]] = {}
        for table, column, ddl in _MIGRATIONS:
            columns = columns_by_table.get(table)
            if columns is None:
                columns = _table_columns(connection, table)
                columns_by_table[table] = columns
            if not columns:
                continue  # 表不存在：create_all 已按最新 schema 建好，无需迁移
            if column in columns:
                continue
            connection.exec_driver_sql(ddl)
            columns.add(column)


def _run_ledger_category_migrations(target_engine: Engine) -> None:
    """D27：把旧台账分类迁到当前合法分类（收入按行业并集，支出沿用 ALGO-4）。

    - 收入：分类在 ALL_INCOME_CATEGORIES 内保持不变；旧「其它收入」改名「其他收入」；
      其他旧分类统一归「主营业务收入」（不再按摘要关键词改判，见 categories.py）；
    - 支出：ALGO-4 的迁移逻辑原样保留；
    - 幂等：分类已合法时不会改写；第二次运行无更新。
    只改分类，准则科目由 _run_ledger_subject_backfill 在之后回填；
    金额、税额、日期、发票号、对方单位一律不动。
    """
    if target_engine.dialect.name != "sqlite":
        return
    from app.services.categories import plan_entry_migration

    with target_engine.begin() as connection:
        columns = _table_columns(connection, "ledger_entry")
        if not columns or "direction" not in columns or "category" not in columns:
            return

        rows = connection.exec_driver_sql(
            "SELECT id, direction, category, item_summary, note FROM ledger_entry"
        ).all()
        updates: list[tuple[str, int]] = []
        counts: dict[str, int] = {}
        low_confidence = 0
        for entry_id, direction, category, item_summary, note in rows:
            decision = plan_entry_migration(
                direction or "", category or "", item_summary or "", note or ""
            )
            if decision.category == (category or ""):
                continue
            updates.append((decision.category, int(entry_id)))
            key = f"{direction}:{category or '(空)'}→{decision.category}"
            counts[key] = counts.get(key, 0) + 1
            if decision.confidence == "low":
                low_confidence += 1
        if updates:
            connection.exec_driver_sql(
                "UPDATE ledger_entry SET category = ? WHERE id = ?",
                updates,
            )
            logger.info(
                "D27 台账分类迁移完成 entries=%s low_confidence=%s mappings=%s",
                len(updates),
                low_confidence,
                counts,
            )


def _run_ledger_subject_backfill(target_engine: Engine) -> None:
    """D27：为准则科目为空或与分类映射不一致的台账回填 subject（两个方向）。

    - 在分类迁移之后运行，保证分类已合法；
    - 只填空值/纠正不一致的科目，已有且正确的 subject 一律不动（绝不清空有效科目）；
    - 幂等：第二次运行无更新。
    """
    if target_engine.dialect.name != "sqlite":
        return
    from app.services.categories import category_subject_name

    with target_engine.begin() as connection:
        columns = _table_columns(connection, "ledger_entry")
        if not columns or "category" not in columns or "subject" not in columns:
            return
        rows = connection.exec_driver_sql(
            "SELECT id, category, subject FROM ledger_entry"
        ).all()
        updates: list[tuple[str, int]] = []
        for entry_id, category, subject in rows:
            expected = category_subject_name(category or "")
            if not expected or expected == (subject or "").strip():
                continue
            updates.append((expected, int(entry_id)))
        if updates:
            connection.exec_driver_sql(
                "UPDATE ledger_entry SET subject = ? WHERE id = ?", updates
            )
            logger.info("D27 台账准则科目回填完成 entries=%s", len(updates))


def _run_company_city_tier_migration(target_engine: Engine) -> None:
    """D20：旧企业按 region 文本一次性回填 city_tier（幂等，仅 SQLite）。

    只填空值：第一次运行后所有行都有值，再次启动不会改动；
    存库值优先，用户之后在设置里改过的档次不会被覆盖。
    """
    if target_engine.dialect.name != "sqlite":
        return
    from app.services.company_tier import infer_city_tier

    with target_engine.begin() as connection:
        columns = _table_columns(connection, "company")
        if not columns or "city_tier" not in columns:
            return
        rows = connection.exec_driver_sql(
            "SELECT id, region, city_tier FROM company"
        ).all()
        updates = [
            (infer_city_tier(region), company_id)
            for company_id, region, tier in rows
            if not (tier or "").strip()
        ]
        if updates:
            connection.exec_driver_sql(
                "UPDATE company SET city_tier = ? WHERE id = ?", updates
            )


def _run_company_vat_period_migration(target_engine: Engine) -> None:
    """D21：增值税申报周期只允许 quarter/month；空值/非法值归一为 quarter（幂等）。

    与 city_tier 回填互相独立，只改本列，不触碰已存的城建税档次。
    """
    if target_engine.dialect.name != "sqlite":
        return

    with target_engine.begin() as connection:
        columns = _table_columns(connection, "company")
        if not columns or "vat_filing_period" not in columns:
            return
        connection.exec_driver_sql(
            "UPDATE company SET vat_filing_period = 'quarter' "
            "WHERE vat_filing_period IS NULL "
            "OR TRIM(vat_filing_period) NOT IN ('quarter', 'month')"
        )


def init_db() -> None:
    """建表（幂等）：导入模型以注册 metadata，create_all 后补齐旧库缺失的列与分类数据。"""
    from app import models  # noqa: F401  # 确保所有表已注册

    SQLModel.metadata.create_all(engine)
    _run_sqlite_migrations(engine)
    _run_ledger_category_migrations(engine)
    _run_ledger_subject_backfill(engine)
    _run_company_city_tier_migration(engine)
    _run_company_vat_period_migration(engine)


def get_session() -> Generator[Session, None, None]:
    """FastAPI 依赖：每个请求一个 Session。"""
    with Session(engine) as session:
        yield session
