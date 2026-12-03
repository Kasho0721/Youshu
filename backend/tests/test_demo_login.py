"""路演演示入口 /api/auth/demo-login 测试（临时 SQLite，不访问网络）。"""

import importlib.util
from datetime import date as DateOnly
from pathlib import Path

import pytest
from sqlmodel import Session, select

from app.config import Settings, settings
from app.db import engine
from app.models import Company, LedgerEntry, User
from app.services import rate_limit
from app.services.legal import LEGAL_VERSION

DEMO_KEY = "k" * 20 + "-pytest-demo-key-0123456789"
JUDGE_KEY = "j" * 20 + "-pytest-judge-key-0123456789"
DEMO_PASSWORD = "demo-pass-for-tests-9x"


def _create_user(client, username: str) -> None:
    resp = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "password": DEMO_PASSWORD,
            "agree": True,
            "terms_version": LEGAL_VERSION,
        },
    )
    assert resp.status_code == 200, resp.text


def _demo_login(client, key: str):
    return client.post("/api/auth/demo-login", json={"key": key})


@pytest.fixture
def demo_key_enabled(monkeypatch):
    monkeypatch.setattr(settings, "demo_login_key", DEMO_KEY)
    monkeypatch.setattr(settings, "demo_login_username", "demo")
    monkeypatch.setattr(settings, "judge_login_key", "")


@pytest.fixture
def judge_key_enabled(monkeypatch):
    monkeypatch.setattr(settings, "judge_login_key", JUDGE_KEY)
    monkeypatch.setattr(settings, "judge_login_username", "judge")
    monkeypatch.setattr(settings, "demo_login_key", "")


@pytest.fixture
def both_keys_enabled(monkeypatch):
    monkeypatch.setattr(settings, "demo_login_key", DEMO_KEY)
    monkeypatch.setattr(settings, "demo_login_username", "demo")
    monkeypatch.setattr(settings, "judge_login_key", JUDGE_KEY)
    monkeypatch.setattr(settings, "judge_login_username", "judge")


def test_disabled_by_default_returns_404(client, monkeypatch):
    monkeypatch.setattr(settings, "demo_login_key", "")
    monkeypatch.setattr(settings, "judge_login_key", "")
    resp = _demo_login(client, DEMO_KEY)
    assert resp.status_code == 404


def test_wrong_key_rejected(client, demo_key_enabled):
    _create_user(client, "demo")
    resp = _demo_login(client, DEMO_KEY + "x")
    assert resp.status_code == 401
    assert "演示链接" in resp.json()["detail"]
    assert "access_token" not in resp.json()


def test_correct_key_logs_in_demo_user_only(client, demo_key_enabled):
    _create_user(client, "someone_else")
    _create_user(client, "demo")
    resp = _demo_login(client, DEMO_KEY)
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    me = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["username"] == "demo"


def test_judge_key_logs_in_judge_user_only(client, both_keys_enabled):
    _create_user(client, "demo")
    _create_user(client, "judge")
    resp = _demo_login(client, JUDGE_KEY)
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    me = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["username"] == "judge"


def test_demo_key_still_logs_in_demo_when_both_keys_configured(client, both_keys_enabled):
    _create_user(client, "judge")
    _create_user(client, "demo")
    resp = _demo_login(client, DEMO_KEY)
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    me = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["username"] == "demo"


def test_only_judge_key_configured_rejects_demo_key(client, judge_key_enabled):
    _create_user(client, "demo")
    _create_user(client, "judge")
    resp = _demo_login(client, DEMO_KEY)
    assert resp.status_code == 401


def test_only_demo_key_configured_rejects_judge_key(client, demo_key_enabled):
    _create_user(client, "demo")
    _create_user(client, "judge")
    resp = _demo_login(client, JUDGE_KEY)
    assert resp.status_code == 401


def test_missing_demo_user_returns_503(client, demo_key_enabled):
    resp = _demo_login(client, DEMO_KEY)
    assert resp.status_code == 503


def test_missing_judge_user_returns_503(client, judge_key_enabled):
    _create_user(client, "demo")
    resp = _demo_login(client, JUDGE_KEY)
    assert resp.status_code == 503
    assert "seed_demo.py --username judge" in resp.json()["detail"]


def test_empty_key_is_validation_error(client, demo_key_enabled):
    resp = _demo_login(client, "")
    assert resp.status_code == 422


def test_rate_limited_before_key_check(client, demo_key_enabled):
    _create_user(client, "demo")
    for _ in range(rate_limit.DEMO_LOGIN_LIMIT):
        assert _demo_login(client, "wrong-key").status_code == 401
    # 超限后即使密钥正确也先返回 429
    blocked = _demo_login(client, DEMO_KEY)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_short_key_refused_at_startup():
    with pytest.raises(RuntimeError, match="DEMO_LOGIN_KEY"):
        Settings(jwt_secret="x", demo_login_key="too-short")


def test_short_judge_key_refused_at_startup():
    with pytest.raises(RuntimeError, match="JUDGE_LOGIN_KEY"):
        Settings(jwt_secret="x", judge_login_key="too-short")


def test_equal_login_keys_refused_at_startup():
    with pytest.raises(RuntimeError, match="不能相同"):
        Settings(jwt_secret="x", demo_login_key=DEMO_KEY, judge_login_key=DEMO_KEY)


def test_long_key_accepted_at_startup():
    configured = Settings(jwt_secret="x", demo_login_key=DEMO_KEY)
    assert configured.demo_login_key == DEMO_KEY


# ---------------------------------------------------------------------------
# seed_demo.py --username：只重置指定账号
# ---------------------------------------------------------------------------


def _load_seed_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_d43_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _account_snapshot(username: str) -> tuple[int, int, list[tuple]]:
    """读取账号及其企业的台账快照（只复制标量，关闭 session 后仍可比较）。"""
    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == username)).one()
        company = session.exec(select(Company).where(Company.user_id == user.id)).one()
        entries = session.exec(
            select(LedgerEntry)
            .where(LedgerEntry.company_id == company.id)
            .order_by(LedgerEntry.id)
        ).all()
        return (
            int(user.id),
            int(company.id),
            [
                (int(entry.id), entry.invoice_number, str(entry.amount), entry.date)
                for entry in entries
            ],
        )


def test_seed_judge_leaves_demo_ledger_untouched(client):
    seed = _load_seed_module()
    demo_result = seed.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))
    demo_before = _account_snapshot("demo")
    assert len(demo_before[2]) == demo_result["entry_count"]

    judge_result = seed.seed_demo(
        "judge-pass-123", today=DateOnly(2026, 10, 18), username="judge"
    )

    assert _account_snapshot("demo") == demo_before
    judge_snapshot = _account_snapshot("judge")
    assert judge_snapshot[1] != demo_before[1]
    assert len(judge_snapshot[2]) == judge_result["entry_count"]
    assert judge_result["entry_count"] == demo_result["entry_count"]
    with Session(engine) as session:
        assert len(session.exec(select(User)).all()) == 2


def test_seed_username_validated():
    seed = _load_seed_module()
    assert seed._parse_args([]).username == "demo"
    assert seed._parse_args(["--username", "judge"]).username == "judge"
    with pytest.raises(SystemExit):
        seed._parse_args(["--username", "Bad-Name"])
    with pytest.raises(ValueError):
        seed.seed_demo("demo-pass-123", username="ab")
