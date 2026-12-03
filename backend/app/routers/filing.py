"""申报日历接口：按月事项、近期提醒、标记已申报、.ics 导出（全部鉴权 + 公司隔离）。"""

from __future__ import annotations

from datetime import date as DateOnly

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import get_session
from app.models import Company, User
from app.services import filing

router = APIRouter(tags=["申报日历"])

_COMPANY_REQUIRED_MESSAGE = "请先完善企业资料，再来查看申报日历"
_KEY_NOT_FOUND_MESSAGE = "申报事项不存在"
_NOT_FILED_MESSAGE = "该申报事项尚未标记为已申报"


def _require_company(session: Session, user: User) -> Company:
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_COMPANY_REQUIRED_MESSAGE,
        )
    return company


def _today() -> DateOnly:
    return DateOnly.today()


class FilingNoteIn(BaseModel):
    note: str = Field(default="", max_length=200)


@router.get("/filing/calendar")
def get_calendar(
    year: int | None = Query(default=None, ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """某月的全部申报事项（默认当前月），含估算与已申报状态。"""
    company = _require_company(session, current_user)
    today = _today()
    target_year = year if year is not None else today.year
    target_month = month if month is not None else today.month
    items = filing.calendar_items(company, target_year, target_month, today=today)
    return {
        "year": target_year,
        "month": target_month,
        "items": items,
        "month_note": filing.calendar_month_note(target_year),
    }


@router.get("/filing/upcoming")
def get_upcoming(
    days: int = Query(default=30, ge=1, le=365),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """未来 N 天内到期且未申报的税种（按截止日升序，兼容首页提醒）。"""
    company = _require_company(session, current_user)
    return {"items": filing.upcoming_items(company, _today(), days)}


@router.get("/filing/ics")
def download_ics(
    months: int = Query(default=3, ge=1, le=12),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> Response:
    """下载未来 N 个月未申报事项的 iCalendar（全天事件 + 提前 3 天提醒）。"""
    company = _require_company(session, current_user)
    content = filing.build_ics(company, _today(), months)
    return Response(
        content=content,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="xiaoqiyoushu-filing.ics"'
        },
    )


@router.post("/filing/{key}/filed")
def mark_filing_filed(
    key: str,
    payload: FilingNoteIn | None = None,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """标记某申报事项为已申报（幂等）。"""
    company = _require_company(session, current_user)
    if not filing.key_applies(company, key, _today()):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_KEY_NOT_FOUND_MESSAGE
        )
    return filing.mark_filed(company, key, payload.note if payload else "")


@router.delete("/filing/{key}/filed")
def unmark_filing_filed(
    key: str,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """撤销已申报标记。"""
    company = _require_company(session, current_user)
    if not filing.unmark_filed(company, key):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FILED_MESSAGE
        )
    return {"key": key, "filed": False}
