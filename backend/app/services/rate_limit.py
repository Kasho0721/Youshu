"""D16：单 worker 进程内限流器（无需 Redis）。

设计：
- 单 uvicorn worker 场景下用内存字典 + threading.Lock 足够；重启后状态清空（可接受）。
- 通用 enforce(bucket, key, *, limit, window_seconds, now=None) 供 AI/OCR 等端点复用：
  每调用一次计数；超过 limit 抛 429，detail 固定 AI 提示，带 Retry-After。
- 登录额外提供 per-IP + per-username 失败锁定：IP 10 次/5 分钟、用户名 5 次/10 分钟，
  达到后锁定 15 分钟；同一 429 文案，避免泄露账号是否存在。
- 注册 per-IP：5 次/小时。
- 懒清理：每次访问只保留窗口内时间戳；总 key 数超过 10000 时淘汰最旧 key，防随机 key 打爆内存。
"""

from __future__ import annotations

import math
import threading
import time

from fastapi import HTTPException, status

AI_RATE_LIMIT_MESSAGE = "请求过于频繁，请稍后再试"
LOGIN_RATE_LIMIT_MESSAGE = "登录尝试过于频繁，请稍后再试"

MAX_KEYS = 10_000
LOGIN_IP_FAIL_LIMIT = 10
LOGIN_IP_WINDOW_SECONDS = 5 * 60
LOGIN_USER_FAIL_LIMIT = 5
LOGIN_USER_WINDOW_SECONDS = 10 * 60
LOGIN_LOCK_SECONDS = 15 * 60
REGISTER_LIMIT = 5
# 发票识别：多页 PDF 拆页后一批可达上百张，按用户 100 次 / 10 分钟
RECOGNIZE_LIMIT = 100
RECOGNIZE_WINDOW_SECONDS = 10 * 60
REGISTER_WINDOW_SECONDS = 60 * 60
# 路演演示入口：PPT 每次翻到演示页都会重新登录一次，按 IP 60 次 / 10 分钟
DEMO_LOGIN_LIMIT = 60
DEMO_LOGIN_WINDOW_SECONDS = 10 * 60

_IP_FAIL_PREFIX = "login_ip:"
_USER_FAIL_PREFIX = "login_user:"
_IP_LOCK_PREFIX = "lock_ip:"
_USER_LOCK_PREFIX = "lock_user:"

_STATE: dict[str, list[float]] = {}
_LOCKS: dict[str, float] = {}
_LOCK = threading.Lock()


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else float(now)


def _prune(timestamps: list[float], *, now: float, window_seconds: int) -> list[float]:
    cutoff = now - window_seconds
    return [stamp for stamp in timestamps if stamp > cutoff]


def _retry_after_seconds(until: float, now: float) -> int:
    return max(1, math.ceil(until - now))


def _trim_state_locked() -> None:
    while len(_STATE) > MAX_KEYS:
        _STATE.pop(next(iter(_STATE)))
    while len(_LOCKS) > MAX_KEYS:
        _LOCKS.pop(next(iter(_LOCKS)))


def reset_state() -> None:
    """清空全部内存状态（测试隔离用；也可在运维需要时手动重置）。"""
    with _LOCK:
        _STATE.clear()
        _LOCKS.clear()


def enforce(
    bucket: str,
    key: str,
    *,
    limit: int,
    window_seconds: int,
    now: float | None = None,
) -> None:
    """通用限流：本次调用计入 bucket:key；超限抛 429（AI 统一文案 + Retry-After）。

    - limit：窗口内允许的调用次数（第 limit+1 次开始拒绝）；
    - Retry-After：窗口内最早一次调用过期还需的秒数（向上取整，至少 1）。
    """
    if limit < 1:
        raise ValueError("limit 必须 >= 1")
    if window_seconds < 1:
        raise ValueError("window_seconds 必须 >= 1")
    current = _now(now)
    state_key = f"{bucket}:{key}"
    with _LOCK:
        timestamps = _prune(
            _STATE.get(state_key, []), now=current, window_seconds=window_seconds
        )
        if len(timestamps) >= limit:
            retry_after = _retry_after_seconds(
                timestamps[0] + window_seconds, current
            )
            _STATE[state_key] = timestamps
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=AI_RATE_LIMIT_MESSAGE,
                headers={"Retry-After": str(retry_after)},
            )
        timestamps.append(current)
        _STATE[state_key] = timestamps
        _trim_state_locked()


def _locked_until(prefix: str, key: str, *, now: float) -> float | None:
    lock_key = f"{prefix}{key}"
    until = _LOCKS.get(lock_key)
    if until is None:
        return None
    if until > now:
        return until
    _LOCKS.pop(lock_key, None)
    return None


def check_login(
    ip: str, username: str, now: float | None = None
) -> int | None:
    """登录前检查：IP 或用户名被锁定时返回 Retry-After 秒数，否则 None。

    同一函数不区分是哪一种锁定，调用方统一返回同一 429 文案。
    """
    current = _now(now)
    with _LOCK:
        # 惰性清理两处失败窗口，避免长期占用内存
        ip_key = f"{_IP_FAIL_PREFIX}{ip}"
        if ip_key in _STATE:
            _STATE[ip_key] = _prune(
                _STATE[ip_key], now=current, window_seconds=LOGIN_IP_WINDOW_SECONDS
            )
        user_key = f"{_USER_FAIL_PREFIX}{username}"
        if user_key in _STATE:
            _STATE[user_key] = _prune(
                _STATE[user_key], now=current, window_seconds=LOGIN_USER_WINDOW_SECONDS
            )
        retry_after: int | None = None
        for prefix, key in (
            (_IP_LOCK_PREFIX, ip),
            (_USER_LOCK_PREFIX, username),
        ):
            until = _locked_until(prefix, key, now=current)
            if until is not None:
                candidate = _retry_after_seconds(until, current)
                retry_after = (
                    candidate
                    if retry_after is None
                    else max(retry_after, candidate)
                )
        return retry_after


def record_login_failure(
    ip: str, username: str, now: float | None = None
) -> None:
    """记录一次登录失败；达到阈值时给 IP / 用户名加 15 分钟锁。"""
    current = _now(now)
    with _LOCK:
        ip_key = f"{_IP_FAIL_PREFIX}{ip}"
        ip_failures = _prune(
            _STATE.get(ip_key, []),
            now=current,
            window_seconds=LOGIN_IP_WINDOW_SECONDS,
        )
        ip_failures.append(current)
        _STATE[ip_key] = ip_failures
        if len(ip_failures) >= LOGIN_IP_FAIL_LIMIT:
            _LOCKS[f"{_IP_LOCK_PREFIX}{ip}"] = current + LOGIN_LOCK_SECONDS

        user_key = f"{_USER_FAIL_PREFIX}{username}"
        user_failures = _prune(
            _STATE.get(user_key, []),
            now=current,
            window_seconds=LOGIN_USER_WINDOW_SECONDS,
        )
        user_failures.append(current)
        _STATE[user_key] = user_failures
        if len(user_failures) >= LOGIN_USER_FAIL_LIMIT:
            _LOCKS[f"{_USER_LOCK_PREFIX}{username}"] = current + LOGIN_LOCK_SECONDS

        _trim_state_locked()


def clear_login_failures(username: str) -> None:
    """登录成功后清除该用户名的失败计数与用户名锁（IP 计数不因单次成功清空）。"""
    with _LOCK:
        _STATE.pop(f"{_USER_FAIL_PREFIX}{username}", None)
        _LOCKS.pop(f"{_USER_LOCK_PREFIX}{username}", None)
