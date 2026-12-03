"""报销人名单：按企业维护「姓名 + 工号」，台账支出可关联报销人。"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import get_session
from app.models import Company, Employee, User

router = APIRouter(tags=["报销人"])

_COMPANY_REQUIRED_MESSAGE = "请先完善企业资料，再来添加报销人"
_NAME_MESSAGE = "请填写报销人姓名"
_DUPLICATE_MESSAGE = "名单里已有同名同工号的报销人"
_MAX_EMPLOYEES = 500


class EmployeeIn(BaseModel):
    name: str = Field(default="", max_length=32)
    employee_no: str = Field(default="", max_length=32)


class EmployeeOut(BaseModel):
    id: int
    name: str
    employee_no: str
    created_at: datetime


def _require_company(session: Session, user: User) -> Company:
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=_COMPANY_REQUIRED_MESSAGE
        )
    return company


def _out(employee: Employee) -> EmployeeOut:
    return EmployeeOut(
        id=int(employee.id),
        name=employee.name,
        employee_no=employee.employee_no,
        created_at=employee.created_at,
    )


@router.get("/employees", response_model=list[EmployeeOut])
def list_employees(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[EmployeeOut]:
    """本企业的报销人名单，按姓名、工号排序。"""
    company = _require_company(session, current_user)
    employees = session.exec(
        select(Employee)
        .where(Employee.company_id == company.id)
        .order_by(Employee.name, Employee.employee_no, Employee.id)
    ).all()
    return [_out(employee) for employee in employees]


@router.post("/employees", response_model=EmployeeOut)
def create_employee(
    payload: EmployeeIn,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> EmployeeOut:
    """新增报销人；同企业内姓名 + 工号不能重复（工号可空）。"""
    company = _require_company(session, current_user)
    name = " ".join((payload.name or "").split())
    employee_no = "".join((payload.employee_no or "").split())
    if not name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_NAME_MESSAGE
        )
    existing = session.exec(
        select(Employee).where(
            Employee.company_id == company.id,
            Employee.name == name,
            Employee.employee_no == employee_no,
        )
    ).first()
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_DUPLICATE_MESSAGE)
    count = len(
        session.exec(select(Employee.id).where(Employee.company_id == company.id)).all()
    )
    if count >= _MAX_EMPLOYEES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"报销人最多 {_MAX_EMPLOYEES} 位",
        )
    employee = Employee(company_id=int(company.id), name=name, employee_no=employee_no)
    session.add(employee)
    session.commit()
    session.refresh(employee)
    return _out(employee)
