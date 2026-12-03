"""当前用户信息（/me）与企业资料（/company）接口。"""

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import get_session
from app.models import Company, User, utcnow
from app.services import legal
from app.services.company_tier import CITY_TIERS
from app.services.vat_period import VAT_FILING_PERIODS

router = APIRouter(tags=["用户与企业"])

_EMPTY_NAME_MESSAGE = "企业名称不能为空"
_SAVE_CONFLICT_MESSAGE = "企业资料保存冲突，请稍后重试"
_TAX_ID_MESSAGE = "统一社会信用代码需为 18 位数字或大写字母"
_CITY_TIER_MESSAGE = "企业所在地类型不正确，请选择市区、县城/镇或其他地区"
_VAT_PERIOD_MESSAGE = "增值税申报周期不正确，请选择按季或按月"
_DEFAULT_EXPENSE_GROUP_MESSAGE = "默认费用分组不正确，请选择管理费用或销售费用"
_COMPANY_NOT_FOUND_MESSAGE = "企业资料不存在"
_TAX_ID_PATTERN = re.compile(r"^[0-9A-Z]{18}$")


class CompanyPayload(BaseModel):
    """PUT /api/company 请求体。"""

    name: str = Field(min_length=1, max_length=100)
    short_name: str = Field(min_length=1, max_length=50)
    taxpayer_type: Literal["small", "general"]
    industry: str = Field(default="", max_length=50)
    region: str = Field(default="", max_length=50)
    # D20：城建税档次；空字符串表示未知（回退按 region 推断）
    city_tier: str = Field(default="", max_length=16)
    # D21：小规模纳税人增值税申报周期（quarter 按季 / month 按月；一般纳税人忽略）
    vat_filing_period: str = Field(default="quarter", max_length=16)
    # 统一社会信用代码：可选，18 位数字/大写字母；空字符串表示未填写（格式在接口层校验）
    tax_id: str | None = Field(default=None, max_length=64)
    # D8 体检字段：主体类型 / 从业人数 / 资产总额（元）
    entity_type: Literal["company", "individual_business"] = "company"
    employee_count: int | None = Field(default=None, ge=0)
    total_assets: float | None = Field(default=None, ge=0)
    # D31：报销明细功能开关与默认费用分组
    reimbursement_detail_enabled: bool = False
    default_expense_group: str = Field(default="管理费用", max_length=16)


class CompanyOut(BaseModel):
    """企业资料响应（绝不含用户密码相关字段）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    name: str
    short_name: str
    taxpayer_type: str
    industry: str
    region: str
    city_tier: str = ""
    vat_filing_period: str = "quarter"
    tax_id: str | None = None
    entity_type: str = "company"
    employee_count: int | None = None
    total_assets: float | None = None
    reimbursement_detail_enabled: bool = False
    default_expense_group: str = "管理费用"
    created_at: datetime
    updated_at: datetime


class ConsentOut(BaseModel):
    """用户协议/隐私政策同意状态（GET /api/me 与 POST /api/me/consent）。"""

    required: bool
    version: str | None
    agreed_at: str | None


class ConsentPayload(BaseModel):
    terms_version: str | None = None


class MeOut(BaseModel):
    """GET /api/me 响应。"""

    id: int
    username: str
    company: CompanyOut | None
    consent: ConsentOut


def _consent_out(user: User) -> ConsentOut:
    return ConsentOut(
        required=legal.consent_required(user.agreed_terms_version),
        version=user.agreed_terms_version,
        agreed_at=user.agreed_at.isoformat() if user.agreed_at is not None else None,
    )


def _get_company(session: Session, user_id: int) -> Company | None:
    return session.exec(select(Company).where(Company.user_id == user_id)).first()


@router.get("/me", response_model=MeOut)
def get_me(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> MeOut:
    """当前用户信息；company 为 null 表示尚未填写企业资料。"""
    company = _get_company(session, current_user.id)
    return MeOut(
        id=current_user.id,
        username=current_user.username,
        company=CompanyOut.model_validate(company) if company is not None else None,
        consent=_consent_out(current_user),
    )


@router.post("/me/consent", response_model=ConsentOut)
def record_consent(
    payload: ConsentPayload,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> ConsentOut:
    """记录用户同意当前版本；版本不匹配 422；重复同意保持幂等。"""
    if (payload.terms_version or "") != legal.LEGAL_VERSION:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=legal.LEGAL_VERSION_STALE_MESSAGE,
        )
    if (
        current_user.agreed_terms_version != legal.LEGAL_VERSION
        or current_user.agreed_at is None
    ):
        current_user.agreed_terms_version = legal.LEGAL_VERSION
        current_user.agreed_at = utcnow()
        session.add(current_user)
        session.commit()
        session.refresh(current_user)
    return _consent_out(current_user)


@router.get("/company", response_model=CompanyOut)
def get_company(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> CompanyOut:
    """当前用户的企业资料（未填写时 404）。"""
    company = _get_company(session, current_user.id)
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_COMPANY_NOT_FOUND_MESSAGE
        )
    return CompanyOut.model_validate(company)


@router.put("/company", response_model=CompanyOut)
def upsert_company(
    payload: CompanyPayload,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> CompanyOut:
    """保存企业资料：没有则创建，已存在则更新（一个用户只有一家企业）。"""
    data = payload.model_dump()
    data["name"] = data["name"].strip()
    data["short_name"] = data["short_name"].strip()
    data["industry"] = data["industry"].strip()
    data["region"] = data["region"].strip()
    data["city_tier"] = (data.get("city_tier") or "").strip()
    if data["city_tier"] and data["city_tier"] not in CITY_TIERS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_CITY_TIER_MESSAGE,
        )
    data["vat_filing_period"] = (data.get("vat_filing_period") or "").strip()
    if data["vat_filing_period"] not in VAT_FILING_PERIODS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_VAT_PERIOD_MESSAGE,
        )
    data["default_expense_group"] = (
        data.get("default_expense_group") or "管理费用"
    ).strip()
    if data["default_expense_group"] not in ("管理费用", "销售费用"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_DEFAULT_EXPENSE_GROUP_MESSAGE,
        )
    tax_id = (data.get("tax_id") or "").strip().upper()
    if tax_id and not _TAX_ID_PATTERN.fullmatch(tax_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_TAX_ID_MESSAGE,
        )
    data["tax_id"] = tax_id or None
    if not data["name"]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_EMPTY_NAME_MESSAGE,
        )
    if not data["short_name"]:
        data["short_name"] = data["name"]
    # 资产总额存 NUMERIC(14, 2)：先转 Decimal 并保留 2 位，避免 float 精度尾巴
    if data.get("total_assets") is not None:
        data["total_assets"] = Decimal(str(data["total_assets"])).quantize(Decimal("0.01"))

    now = datetime.now(timezone.utc)
    company = _get_company(session, current_user.id)
    if company is None:
        company = Company(user_id=current_user.id, created_at=now, updated_at=now, **data)
        session.add(company)
    else:
        for field, value in data.items():
            setattr(company, field, value)
        company.updated_at = now
        session.add(company)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_SAVE_CONFLICT_MESSAGE,
        )
    session.refresh(company)
    return CompanyOut.model_validate(company)
