"""D16 FIX-2：进程内限流器单元测试（不经过 HTTP）。"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.services import rate_limit


def _assert_429(exc_info, *, expected_detail: str) -> int:
    exc = exc_info.value
    assert exc.status_code == 429
    assert exc.detail == expected_detail
    retry_after = exc.headers.get("Retry-After")
    assert retry_after is not None
    seconds = int(retry_after)
    assert seconds >= 1
    return seconds


def test_enforce_allows_limit_then_rejects_with_retry_after():
    rate_limit.reset_state()
    for index in range(20):
        rate_limit.enforce(
            "ai", "user-1", limit=20, window_seconds=600, now=1000 + index
        )
    with pytest.raises(HTTPException) as exc_info:
        rate_limit.enforce("ai", "user-1", limit=20, window_seconds=600, now=1020)
    retry = _assert_429(exc_info, expected_detail=rate_limit.AI_RATE_LIMIT_MESSAGE)
    assert 1 <= retry <= 600


def test_enforce_window_slides_and_resets():
    rate_limit.reset_state()
    rate_limit.enforce("chat", "u", limit=2, window_seconds=60, now=1000)
    rate_limit.enforce("chat", "u", limit=2, window_seconds=60, now=1010)
    with pytest.raises(HTTPException):
        rate_limit.enforce("chat", "u", limit=2, window_seconds=60, now=1020)
    # 第一次调用 (1000) 在 1061 时已过期，窗口内只剩 1010 的调用
    rate_limit.enforce("chat", "u", limit=2, window_seconds=60, now=1061)


def test_enforce_keys_and_buckets_are_isolated():
    rate_limit.reset_state()
    rate_limit.enforce("bucket-a", "k1", limit=1, window_seconds=60, now=1000)
    rate_limit.enforce("bucket-a", "k2", limit=1, window_seconds=60, now=1000)
    rate_limit.enforce("bucket-b", "k1", limit=1, window_seconds=60, now=1000)
    with pytest.raises(HTTPException):
        rate_limit.enforce("bucket-a", "k1", limit=1, window_seconds=60, now=1001)


def test_key_cap_evicts_oldest(monkeypatch):
    rate_limit.reset_state()
    monkeypatch.setattr(rate_limit, "MAX_KEYS", 5)
    for index in range(10):
        rate_limit.enforce(
            "cap", f"k{index}", limit=10, window_seconds=600, now=1000 + index
        )
    assert len(rate_limit._STATE) <= 5


def test_per_ip_lock_after_ten_failures():
    rate_limit.reset_state()
    base = 1000.0
    for index in range(10):
        rate_limit.record_login_failure("client-a", f"user{index}", now=base + index)
    retry = rate_limit.check_login("client-a", "fresh-user", now=base + 10)
    assert retry is not None
    assert 1 <= retry <= rate_limit.LOGIN_LOCK_SECONDS
    # 另一 IP 不受影响
    assert rate_limit.check_login("client-b", "fresh-user", now=base + 10) is None


def test_per_username_lock_after_five_failures_across_ips():
    rate_limit.reset_state()
    base = 2000.0
    for index in range(5):
        rate_limit.record_login_failure(
            f"client-c{index}", "victim", now=base + index
        )
    # 换 IP 仍然按用户名锁定
    retry = rate_limit.check_login("client-c-other", "victim", now=base + 5)
    assert retry is not None
    assert 1 <= retry <= rate_limit.LOGIN_LOCK_SECONDS
    assert rate_limit.check_login("client-c-other", "other-user", now=base + 5) is None


def test_clear_login_failures_resets_username_lock():
    rate_limit.reset_state()
    base = 3000.0
    for index in range(5):
        rate_limit.record_login_failure(f"client-d{index}", "victim", now=base + index)
    assert rate_limit.check_login("client-d-other", "victim", now=base + 5) is not None
    rate_limit.clear_login_failures("victim")
    assert rate_limit.check_login("client-d-other", "victim", now=base + 6) is None


def test_lock_expires_after_fifteen_minutes():
    rate_limit.reset_state()
    base = 4000.0
    for index in range(5):
        rate_limit.record_login_failure(f"client-e{index}", "victim", now=base + index)
    assert rate_limit.check_login("client-e-other", "victim", now=base + 5) is not None
    expired = base + 5 + rate_limit.LOGIN_LOCK_SECONDS + 1
    assert rate_limit.check_login("client-e-other", "victim", now=expired) is None


def test_reset_state_clears_everything():
    rate_limit.reset_state()
    rate_limit.enforce("ai", "u", limit=1, window_seconds=60, now=1000)
    for index in range(5):
        rate_limit.record_login_failure("client-f", "victim", now=2000 + index)
    rate_limit.reset_state()
    rate_limit.enforce("ai", "u", limit=1, window_seconds=60, now=1001)
    assert rate_limit.check_login("client-f", "victim", now=2001) is None
