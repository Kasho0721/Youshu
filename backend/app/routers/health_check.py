"""财税体检接口：一键体检 / 最近报告 / 历史趋势（全部按 company 隔离）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import get_session
from app.models import Company, User
from app.services import health_check, rate_limit

router = APIRouter(tags=["财税提醒"])

_COMPANY_REQUIRED_MESSAGE = "请先完善企业资料"
_NO_REPORT_MESSAGE = "还没有提醒，请先生成一次"


def _require_company(session: Session, user: User) -> Company:
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_COMPANY_REQUIRED_MESSAGE,
        )
    return company


@router.post("/health-check/run")
async def run_health_check(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """一键体检：确定性检查 + 税额估算 + AI 解读，落库后返回报告。"""
    company = _require_company(session, current_user)
    # FIX-4：按登录用户限速（在 AI 解读/体检计算之前）
    rate_limit.enforce("ai:health", str(current_user.id), limit=10, window_seconds=600)
    return await health_check.run_health_check(company, session)


@router.get("/health-check/latest")
def get_latest_report(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """最近一次体检报告（没有时 404，前端据此显示空状态）。"""
    company = _require_company(session, current_user)
    report = health_check.latest_report(session, int(company.id))
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_NO_REPORT_MESSAGE
        )
    return report


@router.get("/health-check/history")
def get_report_history(
    limit: int = Query(default=12, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """历史体检（评分趋势）：新到旧，最多 limit 条。"""
    company = _require_company(session, current_user)
    reports = health_check.history_reports(session, int(company.id), limit=limit)
    items = [
        {
            "id": report.get("id"),
            "created_at": report.get("created_at"),
            "status": report.get("status"),
            "score": report.get("score"),
            "grade": report.get("grade"),
        }
        for report in reports
    ]
    return {"items": items}
