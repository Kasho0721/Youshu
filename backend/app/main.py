"""FastAPI 应用入口：/api 前缀挂载路由，启动时建表。

约定：所有错误响应统一为 {"detail": "中文提示"}。
"""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.db import init_db
from app.routers import auth as auth_router
from app.routers import chat as chat_router
from app.routers import company as company_router
from app.routers import employees as employees_router
from app.routers import filing as filing_router
from app.routers import health_check as health_check_router
from app.routers import invoices as invoices_router
from app.routers import ledger as ledger_router
from app.routers import report as report_router
from app.services import invoice_ai_worker, retrieval

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s - %(message)s",
)

logger = logging.getLogger(__name__)

# 框架默认英文文案 → 中文文案
_FRAMEWORK_HTTP_MESSAGES = {
    "Not Found": "接口不存在",
    "Method Not Allowed": "请求方法不被允许",
    "Unauthorized": "未登录或登录状态已失效，请重新登录",
    "Forbidden": "没有权限访问该资源",
    "Internal Server Error": "服务器内部错误，请稍后重试",
}


def _validation_detail(exc: RequestValidationError) -> str:
    """把 pydantic 校验错误翻译成用户可读的中文提示。"""
    for error in exc.errors():
        location = [str(part) for part in error.get("loc", ())]
        field = location[-1] if location else ""
        error_type = str(error.get("type", ""))
        if field == "password" and error_type == "string_too_short":
            return "密码长度至少 10 位"
        if field == "password" and error_type == "value_error":
            # 密码策略 validator 抛出的中文原因（如：不能为纯数字/过于常见），
            # 不要被泛化成「请求参数不合法」。这些文案由后端固定生成，不含用户输入。
            ctx_error = error.get("ctx", {}).get("error")
            reason = str(ctx_error) if ctx_error else ""
            if reason.startswith("Value error, "):
                reason = reason[len("Value error, ") :]
            if reason:
                return reason
        if field == "username" and error_type in {"string_too_short", "string_too_long"}:
            return "用户名长度需为 3-32 个字符"
        if field == "taxpayer_type" and error_type == "literal_error":
            return "纳税人类型只支持 small 或 general"
        if field == "name" and error_type == "string_too_short":
            return "企业名称不能为空"
        if field == "message" and error_type in {"string_too_short", "string_too_long"}:
            return "问题长度需为 1-2000 字"
        if error_type == "missing" and field:
            return f"缺少必填参数：{field}"
    return "请求参数不合法，请检查输入"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动：建表（幂等）+ 预热政策知识库索引 + 启动后台 AI worker。

    配置缺失会在导入 app.config 时直接报错退出。AI_WORKER_ENABLED=false 时
    只重置中断状态、不创建后台任务（测试直接调用 process_pending_once）。
    """
    init_db()
    retrieval.warmup()
    worker_task = await invoice_ai_worker.start()
    try:
        yield
    finally:
        if worker_task is not None:
            worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await worker_task
            logger.info("后台 AI worker 已停止")


app = FastAPI(
    title="小企有数 API",
    description="小企有数：小微企业税务助手后端（登录、企业资料、AI 能力）。",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(auth_router.router, prefix="/api")
app.include_router(company_router.router, prefix="/api")
app.include_router(chat_router.router, prefix="/api")
app.include_router(invoices_router.router, prefix="/api")
app.include_router(ledger_router.router, prefix="/api")
app.include_router(employees_router.router, prefix="/api")
app.include_router(health_check_router.router, prefix="/api")
# D10：申报日历（需排在 report 之前，/api/filing/upcoming 由新路由提供）
app.include_router(filing_router.router, prefix="/api")
app.include_router(report_router.router, prefix="/api")


@app.get("/api/health", tags=["健康检查"])
def health() -> dict[str, str]:
    """健康检查，供前端 / 部署探活使用。"""
    return {"status": "ok"}


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """请求参数校验失败：统一 {"detail": "中文提示"}，且不把原始输入写入日志（可能含密码）。"""
    safe_errors = [
        {"loc": list(error.get("loc", ())), "type": error.get("type")} for error in exc.errors()
    ]
    logger.warning("请求参数校验失败 path=%s errors=%s", request.url.path, safe_errors)
    return JSONResponse(status_code=422, content={"detail": _validation_detail(exc)})


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """保留业务侧中文 detail；把框架自带的英文文案翻译成中文。"""
    detail = exc.detail
    if isinstance(detail, str) and detail in _FRAMEWORK_HTTP_MESSAGES:
        detail = _FRAMEWORK_HTTP_MESSAGES[detail]
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底：未捕获异常也返回统一的中文错误结构（日志已由 uvicorn 记录 traceback）。"""
    logger.exception("未处理异常 path=%s error=%s", request.url.path, type(exc).__name__)
    return JSONResponse(status_code=500, content={"detail": "服务器内部错误，请稍后重试"})
