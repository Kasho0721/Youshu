"""pytest 公共配置：临时 SQLite + TestClient，全程不访问网络。

性能（D10-fix2 should fix）：
- 整个会话只建一次 schema，TestClient 会话级共享（不再每个用例 drop_all/create_all）；
- 每个用例前用 DELETE 快速清空所有表，保持用例间数据隔离；
- 每个用例后 dispose 测试内自建的临时 engine / 关闭 sqlite 连接，
  保证严格告警模式（pytest -W error）下没有 ResourceWarning: unclosed database。
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import warnings
import weakref
from pathlib import Path

# 第三方 jieba 在 Python 3.15 下含无效转义序列，会触发 SyntaxWarning；
# 严格告警模式（-W error）下导入即失败，这里仅屏蔽该第三方语法警告。
warnings.filterwarnings(
    "ignore",
    message=r".*invalid escape sequence.*",
    category=SyntaxWarning,
    module=r"jieba(\..*)?",
)

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# 每次 pytest 会话使用独立的临时数据库，绝不碰 backend/data/app.db
_TMP_DIR = Path(tempfile.mkdtemp(prefix="xiaoqi-d2-tests-"))
os.environ["DB_URL"] = f"sqlite:///{(_TMP_DIR / 'test.db').as_posix()}"
os.environ["JWT_SECRET"] = "pytest-only-secret-do-not-use-in-production"
os.environ["JWT_EXPIRE_HOURS"] = "72"
# LLM 测试全部使用 mock；这里只放占位配置，防止任何意外真实请求（测试中不会调用）
os.environ["QWEN_BASE_URL"] = "http://127.0.0.1:9/v1"
os.environ["QWEN_API_KEY"] = "pytest-placeholder-key"
os.environ["QWEN_MODEL"] = "pytest-placeholder-model"
# D32-2b：测试不启动真实后台 worker；需要时直接 await process_pending_once()
os.environ["AI_WORKER_ENABLED"] = "false"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import SQLModel  # noqa: E402

from app import db, models  # noqa: E402,F401  确保表模型已注册
from app.db import engine  # noqa: E402
from app.main import app  # noqa: E402

# ---------------------------------------------------------------------------
# 连接 / engine 跟踪：严格告警模式下必须没有未关闭的 sqlite 连接
# ---------------------------------------------------------------------------

_tracked_connections: "weakref.WeakSet[sqlite3.Connection]" = weakref.WeakSet()
_original_sqlite_connect = sqlite3.connect


def _tracking_connect(*args, **kwargs):
    connection = _original_sqlite_connect(*args, **kwargs)
    _tracked_connections.add(connection)
    return connection


# SQLAlchemy 的 pysqlite 方言通过 sqlite3 模块属性调用 connect，测试期全部可跟踪
sqlite3.connect = _tracking_connect

_tracked_engines: list = []
_original_create_db_engine = db.create_db_engine


def _tracking_create_db_engine(*args, **kwargs):
    created = _original_create_db_engine(*args, **kwargs)
    _tracked_engines.append(created)
    return created


# 旧库迁移类测试会自建临时 engine，这里跟踪它们并在用例结束后立即释放
db.create_db_engine = _tracking_create_db_engine


def _close_tracked_connections() -> None:
    for connection in list(_tracked_connections):
        try:
            connection.close()
        except Exception:  # noqa: BLE001 - 清理尽力而为，不能影响测试结果
            pass


# ---------------------------------------------------------------------------
# 会话级 schema + 会话级 TestClient
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def _session_schema():
    """整个测试会话只建一次表；会话结束时释放连接池。"""
    SQLModel.metadata.drop_all(engine)
    SQLModel.metadata.create_all(engine)
    yield
    engine.dispose()
    _close_tracked_connections()


@pytest.fixture(scope="session")
def client():
    """会话级 TestClient：lifespan 只触发一次（建表/迁移幂等）。"""
    with TestClient(app) as test_client:
        yield test_client


def _clear_tables() -> None:
    """快速清空所有表（比 drop_all/create_all 便宜得多），保持用例间隔离。"""
    tables = list(reversed(SQLModel.metadata.sorted_tables))
    with engine.begin() as connection:
        for table in tables:
            connection.exec_driver_sql(f"DELETE FROM {table.name}")


@pytest.fixture(autouse=True)
def _isolate_database():
    """每个用例：开始前清空数据；结束后释放测试内自建 engine / 连接。"""
    _clear_tables()
    yield
    for created in _tracked_engines:
        try:
            created.dispose()
        except Exception:  # noqa: BLE001 - 清理尽力而为
            pass
    _tracked_engines.clear()
    # 模块 engine 的连接池也释放：SQLite 文件句柄必须关闭，-W error 下不允许 ResourceWarning
    engine.dispose()
    _close_tracked_connections()


@pytest.fixture(autouse=True)
def _reset_rate_limit_state():
    """D16：限流器是模块级内存状态，每个用例前后清空，避免跨测试串扰。"""
    from app.services import rate_limit

    rate_limit.reset_state()
    yield
    rate_limit.reset_state()


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """会话结束：释放数据库连接并清理临时目录，避免告警/残留。"""
    engine.dispose()
    _close_tracked_connections()
    sqlite3.connect = _original_sqlite_connect
    db.create_db_engine = _original_create_db_engine
    shutil.rmtree(_TMP_DIR, ignore_errors=True)
