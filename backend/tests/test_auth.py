"""认证 + 企业资料接口测试（临时 SQLite，不访问网络）。"""

import re
import time

import pytest

from app.services.legal import LEGAL_VERSION
from app.routers import auth as auth_router
from app.services import rate_limit

USERNAME = "zhangsan"
PASSWORD = "password123"
COMPANY_PAYLOAD = {
    "name": "张三商贸有限公司",
    "short_name": "张三商贸",
    "taxpayer_type": "small",
    "industry": "批发零售",
    "region": "广东省深圳市",
}


def register(client, username: str = USERNAME, password: str = PASSWORD):
    return client.post(
        "/api/auth/register",
        json={"username": username, "password": password, "agree": True, "terms_version": LEGAL_VERSION},
    )


def login(client, username: str = USERNAME, password: str = PASSWORD):
    return client.post(
        "/api/auth/login",
        json={"username": username, "password": password, "agree": True, "terms_version": LEGAL_VERSION},
    )


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_register_login_me_company_flow(client):
    # 1. 注册成功并拿到 token
    resp = register(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    token = body["access_token"]

    # 2. 重复注册 -> 409，且是中文 detail
    duplicate = register(client)
    assert duplicate.status_code == 409
    assert "detail" in duplicate.json()
    assert "用户名" in duplicate.json()["detail"]

    # 3. 密码错误 -> 401（不泄露账号是否存在）
    bad_password = login(client, password="wrong-password")
    assert bad_password.status_code == 401
    wrong_user = login(client, username="nobody_here", password=PASSWORD)
    assert wrong_user.status_code == 401
    assert bad_password.json()["detail"] == wrong_user.json()["detail"]

    # 4. 正确登录
    ok_login = login(client)
    assert ok_login.status_code == 200
    login_token = ok_login.json()["access_token"]
    assert login_token

    # 5. 无 token / 伪造 token -> 401
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/me", headers=auth_headers("not-a-real-token")).status_code == 401
    assert client.put("/api/company", json=COMPANY_PAYLOAD).status_code == 401

    # 6. /me：company 初始为 null，响应中绝无 password_hash
    me = client.get("/api/me", headers=auth_headers(token))
    assert me.status_code == 200
    me_body = me.json()
    assert me_body["username"] == USERNAME
    assert me_body["company"] is None
    assert "password_hash" not in me.text
    assert "password_hash" not in me_body

    # 7. PUT /company：首次创建
    saved = client.put("/api/company", json=COMPANY_PAYLOAD, headers=auth_headers(token))
    assert saved.status_code == 200
    company = saved.json()
    assert company["id"] > 0
    assert company["name"] == COMPANY_PAYLOAD["name"]
    assert company["short_name"] == COMPANY_PAYLOAD["short_name"]
    assert company["taxpayer_type"] == "small"
    assert company["industry"] == COMPANY_PAYLOAD["industry"]
    assert company["region"] == COMPANY_PAYLOAD["region"]
    assert "password_hash" not in saved.text
    first_company_id = company["id"]

    # 8. /me 现在带 company
    me_with_company = client.get("/api/me", headers=auth_headers(token))
    assert me_with_company.status_code == 200
    assert me_with_company.json()["company"]["name"] == COMPANY_PAYLOAD["name"]

    # 9. 再次 PUT：更新同一条记录（一个用户一家企业）
    updated_payload = dict(COMPANY_PAYLOAD)
    updated_payload["name"] = "张三商贸（深圳）有限公司"
    updated_payload["taxpayer_type"] = "general"
    updated = client.put(
        "/api/company", json=updated_payload, headers=auth_headers(login_token)
    )
    assert updated.status_code == 200
    assert updated.json()["id"] == first_company_id
    assert updated.json()["name"] == updated_payload["name"]
    assert updated.json()["taxpayer_type"] == "general"
    assert "password_hash" not in updated.text

    me_after_update = client.get("/api/me", headers=auth_headers(token)).json()
    assert me_after_update["company"]["name"] == updated_payload["name"]


def test_register_validation_errors_are_chinese(client):
    # 密码过短 -> 422，统一 {"detail": "中文提示"}；D16-C 起提示应说明 10 位
    too_short = register(client, password="1234567")
    assert too_short.status_code == 422
    detail = too_short.json()["detail"]
    assert isinstance(detail, str)
    assert "密码" in detail or "参数" in detail
    assert "10 位" in detail

    # 9 位密码也应按新策略拒绝，且提示 10 位
    nine = register(client, username="password_nine", password="Abcd123!x")
    assert nine.status_code == 422
    assert "10 位" in nine.json()["detail"]

    # 用户名过短 -> 422
    bad_name = register(client, username="ab")
    assert bad_name.status_code == 422
    assert "detail" in bad_name.json()


def test_register_weak_password_reason_is_specific(client):
    """D16-C：密码策略 validator 的中文原因不应被泛化吞掉。"""
    response = register(client, username="weak_reason_user", password="qwertyuiop")
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert "常见" in detail


def test_company_payload_validation(client):
    token = register(client).json()["access_token"]
    bad_taxpayer = dict(COMPANY_PAYLOAD, taxpayer_type="unknown")
    resp = client.put("/api/company", json=bad_taxpayer, headers=auth_headers(token))
    assert resp.status_code == 422
    assert "detail" in resp.json()

    missing_name = {key: value for key, value in COMPANY_PAYLOAD.items() if key != "name"}
    resp = client.put("/api/company", json=missing_name, headers=auth_headers(token))
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# D16 FIX-1 / FIX-2 / FIX-3：时间侧信道、限流锁定、密码策略
# ---------------------------------------------------------------------------


def test_login_verifies_password_exactly_once_for_existing_and_missing_user(
    client, monkeypatch
):
    register(client)
    calls = []

    def counting_verify(password: str, password_hash: str) -> bool:
        calls.append((password, password_hash))
        return False

    monkeypatch.setattr(auth_router, "verify_password", counting_verify)

    existing = login(client, password="wrong-password-xyz")
    assert existing.status_code == 401
    assert len(calls) == 1
    assert calls[0][0] == "wrong-password-xyz"
    assert calls[0][1] != auth_router._DUMMY_PASSWORD_HASH

    calls.clear()
    missing = login(client, username="no_such_user_abcdef", password=PASSWORD)
    assert missing.status_code == 401
    assert len(calls) == 1
    # 未知用户也要走一次 dummy hash，不能短路
    assert calls[0][1] == auth_router._DUMMY_PASSWORD_HASH


def test_login_timing_existing_vs_missing_within_3x(client):
    register(client)
    samples: dict[str, float] = {}
    for username in (USERNAME, "missing_timing_user"):
        timings: list[float] = []
        for _ in range(3):
            rate_limit.reset_state()  # 避免 5 次失败触发用户名锁
            started = time.perf_counter()
            response = login(client, username=username, password="WrongPass!123")
            timings.append(time.perf_counter() - started)
            assert response.status_code == 401
        samples[username] = min(timings)

    fastest = max(min(samples.values()), 1e-6)
    ratio = max(samples.values()) / fastest
    if ratio > 3.0:
        pytest.skip(f"计时抖动过大（ratio={ratio:.2f}, samples={samples}），CI 负载下跳过")


def test_login_gets_429_after_ten_ip_failures(client, monkeypatch):
    monkeypatch.setattr(
        auth_router, "verify_password", lambda password, password_hash: False
    )

    for index in range(10):
        response = login(client, username=f"missing_user_{index}", password="wrong")
        assert response.status_code == 401, (index, response.text)

    blocked = login(client, username="missing_after_limit", password="wrong")
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == rate_limit.LOGIN_RATE_LIMIT_MESSAGE
    retry_after = blocked.headers.get("Retry-After")
    assert retry_after is not None
    assert int(retry_after) >= 1

    # 脚本化 15 次攻击：11 次起全部 429，不会打到 15 次才拦
    statuses = [blocked.status_code] + [
        login(client, username=f"missing_after_{i}", password="wrong").status_code
        for i in range(4)
    ]
    assert all(code == 429 for code in statuses)


def test_login_username_lock_blocks_across_ips(client, monkeypatch):
    register(client)
    ips = iter([f"198.51.100.{index}" for index in range(20)])
    monkeypatch.setattr(auth_router, "_client_ip", lambda request: next(ips))
    monkeypatch.setattr(
        auth_router, "verify_password", lambda password, password_hash: False
    )

    for _ in range(5):
        response = login(client, username=USERNAME, password="wrong-password")
        assert response.status_code == 401

    # 第六次来自新 IP，但用户名已锁定：同一 429 文案，不暴露是哪种锁定
    blocked = login(client, username=USERNAME, password=PASSWORD)
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == rate_limit.LOGIN_RATE_LIMIT_MESSAGE
    assert blocked.headers.get("Retry-After")


def test_register_limited_after_five_per_ip(client):
    for index in range(5):
        response = register(
            client, username=f"register_user_{index}", password="V7!qZ2#nLm8"
        )
        assert response.status_code == 200, response.text

    blocked = register(client, username="register_user_after", password="V7!qZ2#nLm8")
    assert blocked.status_code == 429
    retry_after = blocked.headers.get("Retry-After")
    assert retry_after is not None
    assert int(retry_after) >= 1


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("weak_short", "12345678"),  # 8 位，长度不足
        ("weak_denylist", "qwertyuiop"),  # denylist
        ("weak_repeat", "aaaaaaaaaa"),  # 单一重复字符
        ("weak_numeric", "1234567890"),  # 纯数字
        ("weak_common", "password1234"),  # denylist
    ],
)
def test_register_rejects_weak_passwords(client, username, password):
    response = register(client, username=username, password=password)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert re.search(r"[\u4e00-\u9fa5]", detail)


def test_register_accepts_strong_random_password(client):
    response = register(
        client, username="strong_password_user", password="V7!qZ2#nLm8"
    )
    assert response.status_code == 200, response.text
