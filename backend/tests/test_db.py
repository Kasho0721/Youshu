"""数据库层测试：FIX-5 路径解析 + D4.8 FIX-1 旧库轻量迁移。"""

from datetime import date as DateOnly
from decimal import Decimal
from pathlib import Path

from sqlmodel import Session, SQLModel, select

from app import db
from app.config import BACKEND_DIR
from app.models import Company, LedgerEntry, Message, User

RELATIVE_URL = "sqlite:///./data/app.db"
EXPECTED_PATH = (BACKEND_DIR / "data" / "app.db").resolve()
EXPECTED_URL = f"sqlite:///{EXPECTED_PATH.as_posix()}"


def test_relative_sqlite_path_is_independent_of_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(BACKEND_DIR)
    from_backend = db._sqlite_file_path(RELATIVE_URL)
    monkeypatch.chdir("/tmp")
    from_tmp = db._sqlite_file_path(RELATIVE_URL)
    monkeypatch.chdir(tmp_path)
    from_other = db._sqlite_file_path(RELATIVE_URL)

    assert from_backend == from_tmp == from_other == EXPECTED_PATH


def test_resolved_url_for_engine_is_absolute(monkeypatch):
    # 历史上相对 URL 会被 SQLAlchemy 按进程 cwd 解释，这里固定从 /tmp 启动验证
    monkeypatch.chdir("/tmp")
    resolved = db._database_url(RELATIVE_URL)

    assert resolved == EXPECTED_URL
    # 绝对文件路径必须以四斜杠形式（sqlite:////abs/...）交给 SQLAlchemy
    assert resolved.startswith("sqlite:////")
    assert Path(resolved[len("sqlite:///") :]).is_absolute()


def test_sqlite_absolute_url_is_kept(monkeypatch):
    monkeypatch.chdir("/tmp")
    absolute_url = "sqlite:////tmp/xiaoqi.db"
    assert db._database_url(absolute_url) == absolute_url


def test_memory_and_non_sqlite_urls_are_left_unchanged():
    assert db._database_url("sqlite://") == "sqlite://"
    assert db._database_url("sqlite:///:memory:") == "sqlite:///:memory:"
    assert (
        db._database_url("postgresql://user:pw@localhost/db")
        == "postgresql://user:pw@localhost/db"
    )


def test_engine_gets_absolute_path_from_any_cwd(monkeypatch):
    # 只验证传给 create_engine 的 URL，不实际落盘（避免测试写 backend/data/）
    monkeypatch.setattr(db, "_ensure_sqlite_dir", lambda *args, **kwargs: None)
    monkeypatch.chdir("/tmp")

    engine = db.create_db_engine(RELATIVE_URL)

    assert engine.url.database == EXPECTED_PATH.as_posix()


def test_resolution_honours_explicit_base_dir(tmp_path):
    assert db._sqlite_file_path(RELATIVE_URL, base_dir=tmp_path) == (
        tmp_path / "data" / "app.db"
    ).resolve()


# ---------------------------------------------------------------------------
# D4.8 FIX-1：旧库轻量迁移（Message.basis 列）
# ---------------------------------------------------------------------------

# D4.7 之前的 message 表 schema：没有 basis 列
_OLD_MESSAGE_DDL = """
CREATE TABLE message (
    id INTEGER NOT NULL,
    conversation_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL,
    content TEXT,
    citations TEXT,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(conversation_id) REFERENCES conversation (id)
)
"""


def _table_columns(engine, table: str = "message") -> set[str]:
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
    return {row[1] for row in rows}


def _make_old_database(tmp_path):
    """建一个 D4.7 之前的旧库：message 表无 basis，且已有一行历史数据。"""
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql(_OLD_MESSAGE_DDL)
        connection.exec_driver_sql(
            "INSERT INTO message (id, conversation_id, role, content, citations, created_at) "
            "VALUES (1, 1, 'user', '小规模纳税人税率是多少？', '[]', "
            "'2026-01-01 00:00:00.000000')"
        )
    return engine


def test_init_db_migrates_old_message_table_without_basis(monkeypatch, tmp_path):
    engine = _make_old_database(tmp_path)
    # init_db 使用模块级 engine：测试里指向临时旧库，绝不碰 backend/data/app.db
    monkeypatch.setattr(db, "engine", engine)
    assert "basis" not in _table_columns(engine)

    db.init_db()

    assert "basis" in _table_columns(engine)
    # 旧行必须能按新模型读回，且由 ALTER 的 DEFAULT 补成 policy
    with Session(engine) as session:
        message = session.get(Message, 1)
        assert message is not None
        assert message.content == "小规模纳税人税率是多少？"
        assert message.citations == "[]"
        assert message.basis == "policy"

    # 幂等：重复调用不报错，也不会重复加列
    db.init_db()
    columns = [name for name in _table_columns(engine) if name == "basis"]
    assert columns == ["basis"]


def test_init_db_does_not_migrate_fresh_database_twice(monkeypatch, tmp_path):
    """新库由 create_all 直接建出带 basis 的表，迁移应跳过；重复 init_db 也安全。"""
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}")
    monkeypatch.setattr(db, "engine", engine)

    db.init_db()
    db.init_db()

    assert "basis" in _table_columns(engine)


# ---------------------------------------------------------------------------
# D18：旧台账分类数据迁移（按收支方向迁移到合法分类）
# ---------------------------------------------------------------------------


def test_init_db_migrates_ledger_categories_idempotently(monkeypatch, tmp_path):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'old-categories.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                LedgerEntry(
                    company_id=1,
                    direction="income",
                    date=DateOnly(2026, 10, 1),
                    amount=Decimal("100.00"),
                    category="采购成本",
                ),
                LedgerEntry(
                    company_id=1,
                    direction="expense",
                    date=DateOnly(2026, 10, 2),
                    amount=Decimal("50.00"),
                    category="主营业务收入",
                ),
                LedgerEntry(
                    company_id=1,
                    direction="expense",
                    date=DateOnly(2026, 10, 3),
                    amount=Decimal("30.00"),
                    category="水电",
                ),
                LedgerEntry(
                    company_id=1,
                    direction="income",
                    date=DateOnly(2026, 10, 4),
                    amount=Decimal("200.00"),
                    category="其他收入",
                ),
            ]
        )
        session.commit()

    monkeypatch.setattr(db, "engine", engine)
    db.init_db()

    def categories() -> dict[str, str]:
        with Session(engine) as session:
            return {
                f"{entry.direction}:{entry.date.isoformat()}": entry.category
                for entry in session.exec(select(LedgerEntry)).all()
            }

    expected = {
        # D27：收入分类在并集内保持；非法收入分类统一归主营业务收入
        "income:2026-10-01": "主营业务收入",
        "expense:2026-10-02": "其他",
        "expense:2026-10-03": "水电",
        "income:2026-10-04": "其他收入",
    }
    assert categories() == expected

    # D27：subject 由分类映射回填（旧行与科目表一致）
    with Session(engine) as session:
        subjects = {
            f"{entry.direction}:{entry.date.isoformat()}": entry.subject
            for entry in session.exec(select(LedgerEntry)).all()
        }
    assert subjects == {
        "income:2026-10-01": "主营业务收入",
        "expense:2026-10-02": "管理费用",
        "expense:2026-10-03": "管理费用",
        "income:2026-10-04": "营业外收入",
    }

    # 幂等：第二次 init 不改变任何行（分类与科目都不变）
    db.init_db()
    assert categories() == expected
    with Session(engine) as session:
        assert {
            f"{entry.direction}:{entry.date.isoformat()}": entry.subject
            for entry in session.exec(select(LedgerEntry)).all()
        } == subjects


# ---------------------------------------------------------------------------
# D27：按行业收入分类迁移 + 准则科目回填
# ---------------------------------------------------------------------------


def _make_ledger_engine(tmp_path, name: str):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / name).as_posix()}")
    SQLModel.metadata.create_all(engine)
    return engine


def _insert_entries(engine, rows: list[dict]) -> None:
    with Session(engine) as session:
        for row in rows:
            session.add(
                LedgerEntry(
                    company_id=1,
                    date=DateOnly(2026, 10, 1),
                    amount=Decimal("100.00"),
                    **row,
                )
            )
        session.commit()


def _category_subject_rows(engine) -> list[tuple[str, str, str]]:
    with Session(engine) as session:
        return [
            (entry.direction, entry.category, entry.subject)
            for entry in session.exec(select(LedgerEntry).order_by(LedgerEntry.id)).all()
        ]


def test_init_db_keeps_legacy_income_categories_and_renames_other_once(monkeypatch, tmp_path):
    """D27：ALGO-4 的旧收入分类都在并集内（保持原值），只有「其它收入」改名一次。"""
    engine = _make_ledger_engine(tmp_path, "legacy-income.db")
    _insert_entries(
        engine,
        [
            {"direction": "income", "category": "产品收入"},
            {"direction": "income", "category": "软件服务"},
            {"direction": "income", "category": "维护收入"},
            {"direction": "income", "category": "租赁收入"},
            {"direction": "income", "category": "主营业务收入"},
            {"direction": "income", "category": "其他业务收入"},
            {"direction": "income", "category": "其它收入"},
        ],
    )
    monkeypatch.setattr(db, "engine", engine)

    db.init_db()

    expected = [
        ("income", "产品收入", "主营业务收入"),
        ("income", "软件服务", "主营业务收入"),
        ("income", "维护收入", "主营业务收入"),
        ("income", "租赁收入", "其他业务收入"),
        ("income", "主营业务收入", "主营业务收入"),
        ("income", "其他业务收入", "其他业务收入"),
        ("income", "其他收入", "营业外收入"),
    ]
    assert _category_subject_rows(engine) == expected

    # 幂等：第二次启动不再改名/回填（「其它收入」只改一次）
    db.init_db()
    assert _category_subject_rows(engine) == expected


def test_init_db_maps_invalid_income_category_to_main_business(monkeypatch, tmp_path):
    """D27：不在收入并集内的旧分类统一归主营业务收入（不再按关键词改判）。"""
    engine = _make_ledger_engine(tmp_path, "invalid-income.db")
    _insert_entries(
        engine,
        [
            {"direction": "income", "category": "采购成本"},
            {"direction": "income", "category": "办公用品"},
            {"direction": "income", "category": ""},
        ],
    )
    monkeypatch.setattr(db, "engine", engine)

    db.init_db()

    expected = [
        ("income", "主营业务收入", "主营业务收入"),
        ("income", "主营业务收入", "主营业务收入"),
        ("income", "主营业务收入", "主营业务收入"),
    ]
    assert _category_subject_rows(engine) == expected
    db.init_db()
    assert _category_subject_rows(engine) == expected


def test_init_db_backfills_only_empty_or_invalid_subject(monkeypatch, tmp_path):
    """D27：空/不合法 subject 按分类映射回填；已有且正确的科目一律不动。"""
    engine = _make_ledger_engine(tmp_path, "subject-backfill.db")
    _insert_entries(
        engine,
        [
            {"direction": "expense", "category": "办公用品", "subject": ""},
            {"direction": "income", "category": "商品销售收入", "subject": ""},
            {"direction": "expense", "category": "业务招待", "subject": "管理费用"},
            {"direction": "income", "category": "租赁收入", "subject": "其他业务收入"},
            {"direction": "expense", "category": "水电", "subject": "管理费用"},
        ],
    )
    monkeypatch.setattr(db, "engine", engine)

    db.init_db()

    expected = [
        ("expense", "办公用品", "管理费用"),
        ("income", "商品销售收入", "主营业务收入"),
        ("expense", "业务招待", "销售费用"),
        ("income", "租赁收入", "其他业务收入"),
        ("expense", "水电", "管理费用"),
    ]
    assert _category_subject_rows(engine) == expected

    # 幂等：第二次启动不改任何行
    db.init_db()
    assert _category_subject_rows(engine) == expected


# ---------------------------------------------------------------------------
# D19：旧 user 表补 agreed_terms_version / agreed_at（idempotent）
# ---------------------------------------------------------------------------

_OLD_USER_DDL = """
CREATE TABLE user (
    id INTEGER NOT NULL,
    username VARCHAR(32) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
)
"""


def test_init_db_adds_user_consent_columns_idempotently(monkeypatch, tmp_path):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'old-user.db').as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql(_OLD_USER_DDL)
        connection.exec_driver_sql(
            "INSERT INTO user (id, username, password_hash, created_at) "
            "VALUES (1, 'legacy_owner', 'not-a-real-hash', '2026-01-01 00:00:00.000000')"
        )
    monkeypatch.setattr(db, "engine", engine)

    columns_before = _table_columns(engine, "user")
    assert "agreed_terms_version" not in columns_before
    assert "agreed_at" not in columns_before

    db.init_db()

    columns_after = _table_columns(engine, "user")
    assert {"agreed_terms_version", "agreed_at"} <= columns_after
    with Session(engine) as session:
        legacy = session.get(User, 1)
        assert legacy is not None
        assert legacy.username == "legacy_owner"
        assert legacy.agreed_terms_version is None
        assert legacy.agreed_at is None

    # 幂等：重复 init 不会重复加列/改数据
    db.init_db()
    assert _table_columns(engine, "user") == columns_after
    with Session(engine) as session:
        legacy = session.get(User, 1)
        assert legacy is not None
        assert legacy.agreed_terms_version is None
        assert legacy.agreed_at is None


# ---------------------------------------------------------------------------
# D20：企业所在地类型（城建税档次）回填迁移
# ---------------------------------------------------------------------------


def test_init_db_backfills_company_city_tier_idempotently(monkeypatch, tmp_path):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'city-tier.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Company(user_id=1, name="A", short_name="A", region="浙江省杭州市"),
                Company(user_id=2, name="B", short_name="B", region="某某县"),
                Company(user_id=3, name="C", short_name="C", region="某地"),
            ]
        )
        session.commit()

    monkeypatch.setattr(db, "engine", engine)
    db.init_db()

    def tiers() -> dict[str, str]:
        with Session(engine) as session:
            return {
                company.name: company.city_tier
                for company in session.exec(select(Company)).all()
            }

    assert tiers() == {"A": "urban", "B": "county", "C": "other"}

    # 用户改过的档次不会被下一次启动覆盖
    with Session(engine) as session:
        company = session.exec(select(Company).where(Company.name == "A")).first()
        assert company is not None
        company.city_tier = "other"
        session.add(company)
        session.commit()

    db.init_db()
    assert tiers() == {"A": "other", "B": "county", "C": "other"}


# ---------------------------------------------------------------------------
# D21：增值税申报周期迁移（与 city_tier 迁移独立、均幂等）
# ---------------------------------------------------------------------------


def test_init_db_adds_vat_filing_period_without_touching_city_tier(monkeypatch, tmp_path):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'vat-period.db').as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE company ("
            "id INTEGER NOT NULL PRIMARY KEY, user_id INTEGER NOT NULL, "
            "name VARCHAR(100) NOT NULL, short_name VARCHAR(50) NOT NULL, "
            "taxpayer_type VARCHAR(16) NOT NULL DEFAULT 'small', "
            "industry VARCHAR(50) NOT NULL DEFAULT '', "
            "region VARCHAR(50) NOT NULL DEFAULT '', "
            "city_tier VARCHAR(16) NOT NULL DEFAULT ''"
            ")"
        )
        connection.exec_driver_sql(
            "INSERT INTO company (id, user_id, name, short_name, city_tier) "
            "VALUES (1, 1, 'A', 'A', 'county')"
        )
        connection.exec_driver_sql(
            "INSERT INTO company (id, user_id, name, short_name, city_tier) "
            "VALUES (2, 2, 'B', 'B', '')"
        )

    monkeypatch.setattr(db, "engine", engine)
    db.init_db()

    def rows() -> list[tuple]:
        with engine.connect() as connection:
            return connection.exec_driver_sql(
                "SELECT id, city_tier, vat_filing_period FROM company ORDER BY id"
            ).all()

    # 旧行获得默认按季；city_tier 迁移独立回填空值、保留已存值
    assert rows() == [(1, "county", "quarter"), (2, "urban", "quarter")]
    db.init_db()
    assert rows() == [(1, "county", "quarter"), (2, "urban", "quarter")]

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE company SET vat_filing_period = 'month' WHERE id = 1"
        )
        connection.exec_driver_sql(
            "UPDATE company SET vat_filing_period = 'monthly' WHERE id = 2"
        )

    db.init_db()
    # month 保留；非法值归一为 quarter；两行 city_tier 均未被改动
    assert rows() == [(1, "county", "month"), (2, "urban", "quarter")]


# ---------------------------------------------------------------------------
# D31：报销明细/默认费用分组列迁移
# ---------------------------------------------------------------------------


def test_init_db_adds_d31_columns_idempotently(monkeypatch, tmp_path):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'old-d31.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE ledger_entry DROP COLUMN expense_detail")
        connection.exec_driver_sql(
            "ALTER TABLE company DROP COLUMN reimbursement_detail_enabled"
        )
        connection.exec_driver_sql(
            "ALTER TABLE company DROP COLUMN default_expense_group"
        )
    assert "expense_detail" not in _table_columns(engine, "ledger_entry")
    assert "reimbursement_detail_enabled" not in _table_columns(engine, "company")
    assert "default_expense_group" not in _table_columns(engine, "company")

    monkeypatch.setattr(db, "engine", engine)
    db.init_db()

    assert "expense_detail" in _table_columns(engine, "ledger_entry")
    assert "reimbursement_detail_enabled" in _table_columns(engine, "company")
    assert "default_expense_group" in _table_columns(engine, "company")

    with Session(engine) as session:
        company = Company(user_id=1, name="测试企业", short_name="测试")
        session.add(company)
        session.commit()
        session.refresh(company)
        assert company.reimbursement_detail_enabled is False
        assert company.default_expense_group == "管理费用"
        entry = LedgerEntry(
            company_id=int(company.id),
            direction="expense",
            date=DateOnly(2026, 10, 1),
            amount=Decimal("100.00"),
            total=Decimal("100.00"),
            category="办公用品",
        )
        session.add(entry)
        session.commit()
        session.refresh(entry)
        assert entry.expense_detail == ""

    # 幂等：重复 init 不重复加列，也不改动数据
    db.init_db()
    assert "expense_detail" in _table_columns(engine, "ledger_entry")
    with Session(engine) as session:
        assert session.get(LedgerEntry, entry.id).expense_detail == ""
