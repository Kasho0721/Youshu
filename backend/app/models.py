"""SQLModel 数据模型：用户、企业资料、问答会话、消息、发票文件与台账。"""

from datetime import date as DateOnly
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import Column, Numeric, Text, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """统一使用 UTC 时间。"""
    return datetime.now(timezone.utc)


class User(SQLModel, table=True):
    """用户账号。"""

    __tablename__ = "user"

    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True, min_length=3, max_length=32)
    password_hash: str = Field(max_length=255)
    # D19：用户协议/隐私政策同意记录（旧用户为 None，登录后需弹窗确认）
    agreed_terms_version: str | None = Field(default=None, max_length=32)
    agreed_at: datetime | None = Field(default=None)
    created_at: datetime = Field(default_factory=utcnow)


class Company(SQLModel, table=True):
    """企业资料：一个用户最多一家企业（user_id 唯一）。"""

    __tablename__ = "company"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", unique=True, index=True)
    name: str = Field(max_length=100)
    short_name: str = Field(max_length=50)
    # "small" 小规模纳税人 | "general" 一般纳税人（接口层用 Literal 校验）
    taxpayer_type: str = Field(default="small", max_length=16)
    industry: str = Field(default="", max_length=50)
    region: str = Field(default="", max_length=50)
    # D20：城建税档次 urban=市区 / county=县城、镇 / other=其他地区；空值回退按 region 推断
    city_tier: str = Field(default="", max_length=16)
    # D21：小规模纳税人增值税申报周期 quarter=按季 / month=按月（一般纳税人恒为按月）
    vat_filing_period: str = Field(default="quarter", max_length=16)
    # D31：报销明细启用与默认费用分组（管理费用/销售费用；旧企业默认关闭）
    reimbursement_detail_enabled: bool = Field(default=False)
    default_expense_group: str = Field(default="管理费用", max_length=16)
    # 统一社会信用代码（18 位，可空；格式校验在 API 层）
    tax_id: str | None = Field(default=None, max_length=18)
    # D8 体检：company（有限公司）| individual_business（个体工商户）
    entity_type: str = Field(default="company", max_length=32)
    # 从业人数（D8 check 5：小型微利企业需 ≤300 人）
    employee_count: int | None = Field(default=None)
    # 资产总额（元，D8 check 5：小型微利企业需 ≤5000 万元）
    total_assets: Decimal | None = Field(default=None, sa_column=Column(Numeric(14, 2)))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Conversation(SQLModel, table=True):
    """一次财税问答会话；按 company_id 与所属企业隔离。"""

    __tablename__ = "conversation"

    id: int | None = Field(default=None, primary_key=True)
    company_id: int = Field(foreign_key="company.id", index=True)
    # 标题取首个问题的前 30 个字符
    title: str = Field(default="", max_length=100)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Message(SQLModel, table=True):
    """会话中的一条消息（user 提问 / assistant 回答）。"""

    __tablename__ = "message"

    id: int | None = Field(default=None, primary_key=True)
    conversation_id: int = Field(foreign_key="conversation.id", index=True)
    # user | assistant
    role: str = Field(max_length=16)
    content: str = Field(default="", sa_column=Column(Text))
    # JSON 字符串：[{"doc_id", "title", "section", "source"}]
    citations: str = Field(default="[]", sa_column=Column(Text))
    # JSON 字符串：[{"ref", "date", "direction", "counterparty", "summary", "category", "total", "has_attachment"}]
    data_refs: str = Field(default="[]", sa_column=Column(Text))
    # policy（有政策依据）| general（无政策依据的一般性说明）
    basis: str = Field(default="policy", max_length=16)
    created_at: datetime = Field(default_factory=utcnow)


class InvoiceFile(SQLModel, table=True):
    """上传的发票原文件（原始字节 + 预览图；stored_path 绝不返回给前端）。"""

    __tablename__ = "invoice_file"

    id: str = Field(primary_key=True, max_length=36)
    company_id: int = Field(foreign_key="company.id", index=True)
    original_name: str = Field(default="", max_length=255)
    stored_path: str = Field(default="", max_length=500)
    mime: str = Field(default="", max_length=100)
    size: int = Field(default=0)
    created_at: datetime = Field(default_factory=utcnow)


class HealthReport(SQLModel, table=True):
    """一次财税体检报告（D8-B 生成；JSON 字段以 TEXT 存字符串）。"""

    __tablename__ = "health_report"

    id: int | None = Field(default=None, primary_key=True)
    company_id: int = Field(foreign_key="company.id", index=True)
    created_at: datetime = Field(default_factory=utcnow)
    # ok | insufficient_data（数据不足不出分）
    status: str = Field(default="ok", max_length=32)
    score: int | None = Field(default=None)
    grade: str | None = Field(default=None, max_length=8)
    findings: str = Field(default="[]", sa_column=Column(Text))  # JSON 数组
    tax_estimate: str = Field(default="{}", sa_column=Column(Text))  # JSON 对象
    summary: str = Field(default="", sa_column=Column(Text))  # AI 解读（可空字符串）
    data_completeness: str = Field(default="{}", sa_column=Column(Text))  # JSON 对象


class Employee(SQLModel, table=True):
    """报销人名单：同一企业内按「姓名 + 工号」区分（工号可空）。"""

    __tablename__ = "employee"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "name", "employee_no", name="uq_employee_company_name_no"
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    company_id: int = Field(foreign_key="company.id", index=True)
    name: str = Field(max_length=32)
    employee_no: str = Field(default="", max_length=32)
    created_at: datetime = Field(default_factory=utcnow)


class LedgerEntry(SQLModel, table=True):
    """收支台账：一条收入或支出一笔；可关联识别过的发票文件。"""

    __tablename__ = "ledger_entry"
    # 同公司内发票号唯一（invoice_number 为 NULL 的手工账不受影响，SQLite 允许多个 NULL）
    __table_args__ = (
        UniqueConstraint(
            "company_id", "invoice_number", name="uq_ledger_entry_company_invoice"
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    company_id: int = Field(foreign_key="company.id", index=True)
    # income（销项/收入）| expense（进项/支出）
    direction: str = Field(max_length=8)
    date: DateOnly = Field(index=True)
    counterparty_name: str = Field(default="", max_length=200)
    counterparty_tax_id: str = Field(default="", max_length=18)
    item_summary: str = Field(default="", max_length=500)
    amount: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(14, 2)))
    tax_rate: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(8, 4)))
    tax_amount: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(14, 2)))
    total: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(14, 2)))
    # ALGO-4：准则科目（由 category 派生，服务端校验，不信任客户端）
    subject: str = Field(default="", max_length=32)
    category: str = Field(default="其他", max_length=32)
    # D31：报销明细末级完整路径（如 管理费用/差旅费/住宿费）；收入恒为空
    expense_detail: str = Field(default="", max_length=48)
    invoice_number: str | None = Field(default=None, max_length=32)
    file_id: str | None = Field(default=None, foreign_key="invoice_file.id", max_length=36)
    note: str = Field(default="", sa_column=Column(Text))
    # invoice（由发票识别确认）| manual（手动记账）
    source: str = Field(default="manual", max_length=16)
    # D8 check 9：识别结果仍有「请核对」字段时置 True；用户核对后可清除
    needs_review: bool = Field(default=False)
    # 待核对字段与原因（JSON 字符串或可读文本，最多 2000 字）
    review_notes: str = Field(default="", max_length=2000)
    # D32：AI 分析状态 pending | running | done | failed（旧行与手工账默认 done）
    ai_status: str = Field(default="done", max_length=16)
    # D32：来自发票二维码的字段名（逗号分隔）：invoice_number,date,total,amount
    qr_fields: str = Field(default="", max_length=64)
    # D32：后台 AI 尝试次数（失败达到上限后不再重试）
    ai_attempts: int = Field(default=0)
    # D32：最近一次夜间复核时间（D32-4 使用，先补列）
    ai_reviewed_at: datetime | None = Field(default=None)
    # 报销人（employee.id）；收入或未指定为 None
    claimant_id: int | None = Field(default=None, foreign_key="employee.id")
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class FilingRecord(SQLModel, table=True):
    """D10 申报日历：一条「已申报」记录（company_id + key 唯一）。

    key 例如 vat:2026Q3 / eit_prepay:2026Q3 / iit_withhold:2026-09 / eit_annual:2025。
    """

    __tablename__ = "filing_record"
    __table_args__ = (
        UniqueConstraint("company_id", "key", name="uq_filing_record_company_key"),
    )

    id: int | None = Field(default=None, primary_key=True)
    company_id: int = Field(foreign_key="company.id", index=True)
    key: str = Field(max_length=64, index=True)
    filed_at: datetime = Field(default_factory=utcnow)
    note: str = Field(default="", max_length=500)
