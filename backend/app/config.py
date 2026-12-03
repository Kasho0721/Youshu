"""应用配置：pydantic-settings 从 backend/.env 读取环境变量。

安全约定：
- JWT_SECRET 没有默认值；缺失时直接拒绝启动（绝不用默认密钥兜底）。
- 配置对象只在导入时创建一次，任何入口（uvicorn / pytest）都会先经过这里的校验。
"""

from pathlib import Path

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BACKEND_DIR / ".env"

_JWT_SECRET_HELP = (
    "缺少 JWT_SECRET：后端拒绝启动。请在 backend/.env 中补充 JWT_SECRET（不允许使用默认值），"
    '可用命令生成：python -c "import secrets;print(secrets.token_hex(32))"'
)

DEMO_LOGIN_KEY_MIN_LENGTH = 32
_DEMO_LOGIN_KEY_HELP = (
    f"DEMO_LOGIN_KEY 太短：至少 {DEMO_LOGIN_KEY_MIN_LENGTH} 个字符，或留空关闭演示入口。"
    '可用命令生成：python -c "import secrets;print(secrets.token_urlsafe(32))"'
)
_JUDGE_LOGIN_KEY_HELP = (
    f"JUDGE_LOGIN_KEY 太短：至少 {DEMO_LOGIN_KEY_MIN_LENGTH} 个字符，或留空关闭评委入口。"
    '可用命令生成：python -c "import secrets;print(secrets.token_urlsafe(32))"'
)
_SAME_LOGIN_KEY_HELP = (
    "DEMO_LOGIN_KEY 与 JUDGE_LOGIN_KEY 不能相同：请为评委入口单独生成密钥。"
)


class Settings(BaseSettings):
    """全局配置（环境变量 / backend/.env）。"""

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Qwen（OpenAI 兼容接口）
    qwen_base_url: str = ""
    qwen_api_key: str = ""
    qwen_model: str = ""

    # D32-4：夜间复核用的 DeepSeek 模型名（与 QWEN_BASE_URL / QWEN_API_KEY 同一服务）
    # 留空则不启用夜间复核
    review_model: str = ""

    # 认证
    jwt_secret: str = ""
    jwt_expire_hours: int = 72

    # 数据库
    db_url: str = "sqlite:///./data/app.db"

    # 上传文件目录（env UPLOADS_DIR；相对路径基于 backend/ 解析）
    # 未配置时默认 backend/data/uploads；生产建议 /srv/xiaoqi/data/uploads
    uploads_dir: Path = BACKEND_DIR / "data" / "uploads"

    # D32-2b：后台 AI 补全 worker（env AI_WORKER_ENABLED；测试关闭后直接调 process_pending_once）
    ai_worker_enabled: bool = True

    # 路演演示入口：凭密钥直接登录演示账号（env DEMO_LOGIN_KEY）。
    # 留空 = 关闭（接口返回 404）；设置时至少 32 个字符，比赛结束后清空并重启即作废。
    demo_login_key: str = ""
    demo_login_username: str = "demo"

    # D43：评委入口，扫码后登录 judge 账号（env JUDGE_LOGIN_KEY）。
    # 留空 = 关闭；设置时至少 32 个字符且不能与 DEMO_LOGIN_KEY 相同。
    judge_login_key: str = ""
    judge_login_username: str = "judge"

    @field_validator("uploads_dir", mode="before")
    @classmethod
    def _normalise_uploads_dir(cls, value: object) -> Path:
        """空值回退默认目录；相对路径按 backend/ 解析，绝对路径原样使用。"""
        if value is None or (isinstance(value, str) and not value.strip()):
            return BACKEND_DIR / "data" / "uploads"
        path = Path(str(value)).expanduser()
        if not path.is_absolute():
            path = (BACKEND_DIR / path).resolve()
        return path

    @model_validator(mode="after")
    def _validate_security_settings(self) -> "Settings":
        if not self.jwt_secret.strip():
            # 使用非 ValueError 异常，保证提示信息原样向上抛出（不被 pydantic 包装）
            raise RuntimeError(_JWT_SECRET_HELP)
        demo_key = self.demo_login_key.strip()
        judge_key = self.judge_login_key.strip()
        if demo_key and len(demo_key) < DEMO_LOGIN_KEY_MIN_LENGTH:
            raise RuntimeError(_DEMO_LOGIN_KEY_HELP)
        if judge_key and len(judge_key) < DEMO_LOGIN_KEY_MIN_LENGTH:
            raise RuntimeError(_JUDGE_LOGIN_KEY_HELP)
        if demo_key and judge_key and demo_key == judge_key:
            raise RuntimeError(_SAME_LOGIN_KEY_HELP)
        return self


settings = Settings()
