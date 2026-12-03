"""注册 / 登录接口（JSON 入参，返回 Bearer token）。"""

import hmac

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.auth import create_token, hash_password, verify_password
from app.config import settings
from app.db import get_session
from app.models import User, utcnow
from app.services import legal, rate_limit

router = APIRouter(prefix="/auth", tags=["认证"])

_DUPLICATE_USERNAME_MESSAGE = "用户名已存在，请换一个"
_BAD_CREDENTIALS_MESSAGE = "用户名或密码错误"

# FIX-1：模块导入时预生成一次 dummy hash；登录用户名不存在时也执行一次 bcrypt，
# 避免用响应时间枚举有效用户名。绝不记录/返回该哈希或占位明文。
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(
    b"xiaoqi-dummy-password-do-not-use", bcrypt.gensalt()
).decode("utf-8")

# FIX-3：密码策略（最小长度 10，见 RegisterRequest；下面是常见弱密码 denylist）。
_PASSWORD_MIN_LENGTH = 10
_PASSWORD_DENYLIST = frozenset(
    {
        # 数字 / 顺序键盘 / 常见英文弱密码（小写存储，比较时忽略大小写）
        "123456", "1234567", "12345678", "123456789", "1234567890",
        "123456789a", "123456789b", "123456abc", "a123456789",
        "password", "passw0rd", "password1", "password12", "password1234",
        "password12345", "password123456", "qwerty", "qwerty123", "qwerty1234",
        "qwerty12345", "qwerty123456", "qwertyuiop", "qwertyui", "qwertyuiop1",
        "abc123", "abc123456", "abcd123456", "abc1234567", "abcd1234567",
        "11111111", "111111111", "1111111111", "0000000000", "8888888888",
        "6666666666", "9999999999", "2222222222", "3333333333", "4444444444",
        "5555555555", "7777777777", "123123123", "1122334455", "1212121212",
        "1qaz2wsx", "1qaz2wsx3edc", "1q2w3e4r", "1q2w3e4r5t", "1q2w3e4r5t6y",
        "qazwsx", "qazwsxedc", "zaq12wsx", "qweasdzxc", "qweasdzxc1",
        "qazwsx123", "qazwsx1234", "qwe123456", "qweasd123",
        "admin", "admin123", "admin1234", "admin12345", "administrator",
        "root", "root1234", "toor", "test123", "test1234", "test12345",
        "test123456", "temp1234", "temp123456", "guest123", "guest12345",
        "user123", "user1234", "user123456", "login1234", "login12345",
        "welcome", "welcome1", "welcome12", "welcome123", "welcome1234",
        "letmein", "letmein1", "letmein12", "letmein123", "letmein1234",
        "monkey", "monkey123", "monkey1234", "dragon", "dragon123",
        "dragon1234", "dragon12345", "master", "master123", "master1234",
        "shadow", "shadow123", "shadow1234", "sunshine", "sunshine1",
        "sunshine12", "sunshine123", "princess", "princess1", "princess12",
        "superman", "superman1", "superman12", "football", "football1",
        "football12", "baseball", "baseball1", "baseball12", "basketball1",
        "soccer123", "soccer1234", "hockey123", "hockey1234",
        "michael", "michael1", "michael12", "michael123", "jennifer",
        "jennifer1", "jennifer12", "jessica1", "jessica12", "daniel123",
        "andrew123", "joshua123", "amanda123", "nicole123", "hunter123",
        "hunter1234", "ranger123", "ranger1234", "buster123", "buster1234",
        "killer123", "killer1234", "george123", "computer", "computer1",
        "computer12", "internet1", "internet12", "michelle", "michelle1",
        "pepper123", "pepper1234", "cookie123", "cookie1234", "banana123",
        "banana1234", "orange123", "orange1234", "purple123", "purple1234",
        "silver123", "golden123", "diamond1", "flower123", "flower1234",
        "butterfly", "butterfly1", "sunflower", "sunflower1", "moonlight",
        "moonlight1", "starlight", "starlight1", "rainbow123", "rainbow1234",
        "thunder12", "thunder123", "dolphin12", "dolphin123", "tiger123",
        "tiger12345", "lion123456", "eagle123", "eagle12345", "falcon123",
        "phoenix123", "unicorn123", "warrior123", "wizard123", "knight123",
        "legend123", "gamer123", "gamer1234", "player123", "player1234",
        "winner123", "champion1", "victory1", "victory123", "freedom1",
        "freedom123", "justice1", "honor123", "patriot1", "country1",
        "china123", "china1234", "china12345", "shanghai1", "shanghai12",
        "beijing1", "beijing12", "shenzhen1", "guangzhou", "hangzhou1",
        "woaini1314", "5201314520", "1314520520", "iloveyou", "iloveyou1",
        "iloveyou12", "iloveyou123", "love123456", "lovelove1",
        "changeme", "changeme1", "changeme12", "default1", "default12",
        "secret123", "secret1234", "access123", "access1234", "pass1234",
        "pass12345", "pass123456", "p@ssw0rd", "p@ssword1", "p@ssword123",
        "admin@123", "admin@1234", "welcome@123", "qwerty@123",
    }
)


def validate_password_strength(password: str) -> str | None:
    """密码策略校验，供注册接口与运维 CLI 复用；合法返回 None，否则返回中文原因。"""
    if not isinstance(password, str):
        return "密码必须为字符串"
    if len(password) < _PASSWORD_MIN_LENGTH:
        return f"密码长度至少 {_PASSWORD_MIN_LENGTH} 位"
    if password.isdigit():
        return "密码不能为纯数字"
    if len(set(password)) == 1:
        return "密码不能是单一重复字符"
    if password.lower() in _PASSWORD_DENYLIST:
        return "密码过于常见，请换一个"
    return None


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=_PASSWORD_MIN_LENGTH, description="密码至少 10 位")
    # D19：注册必须显式同意当前版本的用户协议/隐私政策；用 None 默认值以便返回业务中文 422。
    agree: bool | None = None
    terms_version: str | None = None

    @field_validator("password")
    @classmethod
    def _validate_password_strength(cls, value: str) -> str:
        """FIX-3：拒绝纯数字、单一重复字符与常见弱密码（规则见公共 helper）。"""
        reason = validate_password_strength(value)
        if reason is not None:
            raise ValueError(reason)
        return value


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


def _find_user(session: Session, username: str) -> User | None:
    return session.exec(select(User).where(User.username == username)).first()


def _client_ip(request: Request) -> str:
    """客户端 IP：优先取 request.client.host（uvicorn 已按 trusted proxy 配置解析）。"""
    client = request.client
    return client.host if client is not None and client.host else "unknown"


@router.post("/register", response_model=TokenResponse)
def register(
    payload: RegisterRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> TokenResponse:
    """注册并直接返回 token；用户名重复返回 409。"""
    # 注册限流先于任何数据库/哈希操作：5 次/IP/小时。
    rate_limit.enforce(
        "register",
        _client_ip(request),
        limit=rate_limit.REGISTER_LIMIT,
        window_seconds=rate_limit.REGISTER_WINDOW_SECONDS,
    )
    if payload.agree is not True:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=legal.LEGAL_AGREEMENT_REQUIRED_MESSAGE,
        )
    if (payload.terms_version or "") != legal.LEGAL_VERSION:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=legal.LEGAL_VERSION_STALE_MESSAGE,
        )
    username = payload.username.strip()
    if not 3 <= len(username) <= 32:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="用户名长度需为 3-32 个字符",
        )
    if _find_user(session, username) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_DUPLICATE_USERNAME_MESSAGE,
        )
    now = utcnow()
    user = User(
        username=username,
        password_hash=hash_password(payload.password),
        agreed_terms_version=legal.LEGAL_VERSION,
        agreed_at=now,
        created_at=now,
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        # 并发注册同名用户时兜底
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_DUPLICATE_USERNAME_MESSAGE,
        )
    session.refresh(user)
    return TokenResponse(access_token=create_token(user.id), token_type="bearer")


@router.post("/login", response_model=TokenResponse)
def login(
    payload: LoginRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> TokenResponse:
    """登录；用户名不存在与密码错误返回完全相同的 401 文案。

    D16：先检查 IP/用户名锁定（429 在 bcrypt 之前，避免锁定期间仍付出哈希成本）；
    未知用户也验证一次 dummy hash，消除时间侧信道。
    """
    username = payload.username.strip()
    client_ip = _client_ip(request)
    retry_after = rate_limit.check_login(client_ip, username)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=rate_limit.LOGIN_RATE_LIMIT_MESSAGE,
            headers={"Retry-After": str(retry_after)},
        )

    user = _find_user(session, username) if username else None
    hash_to_check = (
        user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    )
    valid = verify_password(payload.password, hash_to_check)
    if user is None or not valid:
        rate_limit.record_login_failure(client_ip, username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_BAD_CREDENTIALS_MESSAGE,
        )
    rate_limit.clear_login_failures(username)
    return TokenResponse(access_token=create_token(user.id), token_type="bearer")


class DemoLoginRequest(BaseModel):
    key: str = Field(min_length=1, max_length=256)


_DEMO_KEY_INVALID_MESSAGE = "演示链接无效或已停用"
_DEMO_USER_MISSING_MESSAGE = "演示账号尚未初始化，请先运行 seed_demo.py"
_JUDGE_USER_MISSING_MESSAGE = (
    "评委体验账号尚未初始化，请先运行 seed_demo.py --username judge"
)


@router.post("/demo-login", response_model=TokenResponse)
def demo_login(
    payload: DemoLoginRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> TokenResponse:
    """路演演示 / 评委入口：凭密钥直接拿到对应账号的 token。

    - 两个密钥都未配置时返回 404，和不存在这个接口一样；
    - 限流先于比对：每 IP 60 次 / 10 分钟；
    - 用 hmac.compare_digest 对两个密钥都做常量时间比对（未配置的密钥永不匹配）；
    - DEMO_LOGIN_KEY 只能登录 DEMO_LOGIN_USERNAME（默认 demo），
      JUDGE_LOGIN_KEY 只能登录 JUDGE_LOGIN_USERNAME（默认 judge）。
    """
    demo_key = settings.demo_login_key.strip()
    judge_key = settings.judge_login_key.strip()
    if not demo_key and not judge_key:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    rate_limit.enforce(
        "demo_login",
        _client_ip(request),
        limit=rate_limit.DEMO_LOGIN_LIMIT,
        window_seconds=rate_limit.DEMO_LOGIN_WINDOW_SECONDS,
    )
    submitted = payload.key.encode("utf-8")
    demo_matches = hmac.compare_digest(submitted, demo_key.encode("utf-8"))
    judge_matches = hmac.compare_digest(submitted, judge_key.encode("utf-8"))
    if demo_matches:
        username = settings.demo_login_username
        missing_message = _DEMO_USER_MISSING_MESSAGE
    elif judge_matches:
        username = settings.judge_login_username
        missing_message = _JUDGE_USER_MISSING_MESSAGE
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_DEMO_KEY_INVALID_MESSAGE,
        )
    user = _find_user(session, username)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=missing_message,
        )
    return TokenResponse(access_token=create_token(user.id), token_type="bearer")
