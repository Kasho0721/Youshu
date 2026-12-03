"""D19：用户协议/隐私政策版本、注册同意、/me consent、demo seed 一致性测试。

前端 content/legal 文件由并行前端 agent 落盘；版本/内容一致性测试最多轮询 10 分钟等待。
"""

from __future__ import annotations

import importlib.util
import re
import time
from datetime import date as DateOnly
from pathlib import Path

import pytest
from sqlmodel import Session, select

from app.auth import hash_password
from app.db import engine
from app.models import User
from app.services import legal

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_LEGAL = REPO_ROOT / "frontend" / "src" / "content" / "legal"
DOCS_LEGAL = REPO_ROOT / "docs" / "legal"

PASSWORD = "password123"


def _wait_for_files(paths: list[Path], *, timeout_seconds: float = 600.0) -> None:
    """等待并行前端 agent 写入 content/legal；超时给出明确失败信息。"""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        missing = [path for path in paths if not path.is_file()]
        if not missing:
            return
        time.sleep(2)
    missing_text = "、".join(str(path) for path in missing)
    pytest.fail(
        f"等待 {timeout_seconds:.0f} 秒后前端法律文件仍未就绪：{missing_text}"
    )


def test_frontend_legal_version_equals_backend():
    config = FRONTEND_LEGAL / "config.ts"
    _wait_for_files([config])
    text = config.read_text(encoding="utf-8")
    match = re.search(
        r"export\s+const\s+LEGAL_VERSION\s*=\s*['\"]([^'\"]+)['\"]", text
    )
    assert match is not None, "frontend/src/content/legal/config.ts 缺少 LEGAL_VERSION 导出"
    frontend_version = match.group(1)
    assert frontend_version == legal.LEGAL_VERSION, (
        "后端/前端 LEGAL_VERSION 不一致："
        f"backend={legal.LEGAL_VERSION!r}, frontend={frontend_version!r}"
    )


def test_frontend_legal_content_equals_docs():
    term_frontend = FRONTEND_LEGAL / "terms.md"
    privacy_frontend = FRONTEND_LEGAL / "privacy.md"
    term_docs = DOCS_LEGAL / "terms-of-service.zh.md"
    privacy_docs = DOCS_LEGAL / "privacy-policy.zh.md"
    _wait_for_files([term_frontend, privacy_frontend, term_docs, privacy_docs])

    assert term_frontend.read_bytes() == term_docs.read_bytes(), (
        "frontend/src/content/legal/terms.md 与 docs/legal/terms-of-service.zh.md 不一致"
    )
    assert privacy_frontend.read_bytes() == privacy_docs.read_bytes(), (
        "frontend/src/content/legal/privacy.md 与 docs/legal/privacy-policy.zh.md 不一致"
    )


def _register(client, username: str, **overrides):
    payload = {
        "username": username,
        "password": PASSWORD,
        "agree": True,
        "terms_version": legal.LEGAL_VERSION,
    }
    payload.update(overrides)
    return client.post("/api/auth/register", json=payload)


def test_register_requires_agreement_and_current_version(client):
    missing_agree = client.post(
        "/api/auth/register",
        json={"username": "legal_no_agree", "password": PASSWORD},
    )
    assert missing_agree.status_code == 422
    assert missing_agree.json()["detail"] == legal.LEGAL_AGREEMENT_REQUIRED_MESSAGE

    false_agree = _register(client, "legal_false_agree", agree=False)
    assert false_agree.status_code == 422
    assert false_agree.json()["detail"] == legal.LEGAL_AGREEMENT_REQUIRED_MESSAGE

    wrong_version = _register(
        client, "legal_wrong_version", terms_version="2020-01-01"
    )
    assert wrong_version.status_code == 422
    assert wrong_version.json()["detail"] == legal.LEGAL_VERSION_STALE_MESSAGE

    missing_version = _register(client, "legal_missing_version", terms_version=None)
    assert missing_version.status_code == 422
    assert missing_version.json()["detail"] == legal.LEGAL_VERSION_STALE_MESSAGE


def test_register_consent_failures_still_count_against_rate_limit(client):
    # D16 限流保持不变：同意校验失败也占用注册次数（5 次/IP/小时）
    for index in range(5):
        response = _register(client, f"legal_rate_{index}", agree=False)
        assert response.status_code == 422
    limited = _register(client, "legal_rate_after")
    assert limited.status_code == 429
    assert limited.headers.get("Retry-After")


def test_register_with_consent_stores_version_and_timestamp_and_me_reports_ok(client):
    response = _register(client, "legal_ok_user")
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}

    with Session(engine) as session:
        user = session.exec(
            select(User).where(User.username == "legal_ok_user")
        ).first()
        assert user is not None
        assert user.agreed_terms_version == legal.LEGAL_VERSION
        assert user.agreed_at is not None

    me = client.get("/api/me", headers=headers)
    assert me.status_code == 200
    consent = me.json()["consent"]
    assert consent["required"] is False
    assert consent["version"] == legal.LEGAL_VERSION
    assert isinstance(consent["agreed_at"], str)


def test_me_consent_for_legacy_user_and_post_consent(client):
    with Session(engine) as session:
        legacy = User(
            username="legal_legacy_user",
            password_hash=hash_password(PASSWORD),
        )
        session.add(legacy)
        session.commit()

    login = client.post(
        "/api/auth/login",
        json={"username": "legal_legacy_user", "password": PASSWORD},
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    me = client.get("/api/me", headers=headers).json()
    assert me["consent"] == {"required": True, "version": None, "agreed_at": None}

    wrong = client.post(
        "/api/me/consent", json={"terms_version": "2020-01-01"}, headers=headers
    )
    assert wrong.status_code == 422
    assert wrong.json()["detail"] == legal.LEGAL_VERSION_STALE_MESSAGE

    agreed = client.post(
        "/api/me/consent",
        json={"terms_version": legal.LEGAL_VERSION},
        headers=headers,
    )
    assert agreed.status_code == 200, agreed.text
    body = agreed.json()
    assert body["required"] is False
    assert body["version"] == legal.LEGAL_VERSION
    assert isinstance(body["agreed_at"], str)

    # 幂等：再次同意仍为 false，时间戳不会被重置
    agreed_again = client.post(
        "/api/me/consent",
        json={"terms_version": legal.LEGAL_VERSION},
        headers=headers,
    )
    assert agreed_again.status_code == 200
    assert agreed_again.json() == body

    me_after = client.get("/api/me", headers=headers).json()
    assert me_after["consent"] == body


def test_seed_demo_records_current_consent(client):
    path = REPO_ROOT / "backend" / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_legal_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    module.seed_demo("demo-pass-123", today=DateOnly(2026, 10, 18))

    with Session(engine) as session:
        demo = session.exec(select(User).where(User.username == "demo")).first()
        assert demo is not None
        assert demo.agreed_terms_version == legal.LEGAL_VERSION
        assert demo.agreed_at is not None

    login = client.post(
        "/api/auth/login", json={"username": "demo", "password": "demo-pass-123"}
    )
    assert login.status_code == 200, login.text
    me = client.get(
        "/api/me",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    ).json()
    assert me["consent"]["required"] is False
    assert me["consent"]["version"] == legal.LEGAL_VERSION
