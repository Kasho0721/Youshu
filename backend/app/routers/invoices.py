"""发票识别与预览接口（所有接口需要登录，文件按 company_id 隔离）。"""

from __future__ import annotations

import logging
import re
import time
from datetime import date as DateOnly
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel
from sqlmodel import Session, select

from app.auth import get_current_user
from app.db import get_session
from app.models import Company, InvoiceFile, LedgerEntry, User, utcnow
from app.routers.ledger import (
    LedgerEntryIn,
    LedgerEntryOut,
    _entry_out,
    _validated_values,
)
from app.services import (
    invoice_ai_worker,
    invoice_parse,
    invoice_qr,
    invoice_recognize,
    llm,
    rate_limit,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["发票"])

_COMPANY_REQUIRED_MESSAGE = "请先完善企业资料，再来识别发票"
_FILE_NOT_FOUND_MESSAGE = "发票文件不存在"
_PREVIEW_NOT_FOUND_MESSAGE = "预览图不存在，请重新上传"
_ORIGINAL_NOT_FOUND_MESSAGE = "原件不存在，请重新上传"
_EMPTY_FILE_MESSAGE = "上传文件为空"
_TOO_LARGE_MESSAGE = "文件大小不能超过 10MB"
_UPLOAD_QR_MESSAGE = (
    "已读取发票二维码并入账，AI 正在后台补全其余信息，可以直接上传下一张"
)
_UPLOAD_NO_QR_MESSAGE = (
    "未识别到二维码，已交给 AI 在后台识别，可以直接上传下一张"
)


class RecognizeResponse(BaseModel):
    file_id: str
    preview_url: str
    fields: dict
    field_status: dict
    direction: str | None
    warnings: list[str]
    risk_tips: list[dict]
    duplicate: dict | None


class UploadResponse(BaseModel):
    """二维码优先入账：立即返回台账条目，其余信息由后台 AI 补全。"""

    entry: LedgerEntryOut
    qr_found: bool
    qr_fields: list[str]
    message: str


def _require_company(session: Session, user: User) -> Company:
    company = session.exec(select(Company).where(Company.user_id == user.id)).first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_COMPANY_REQUIRED_MESSAGE,
        )
    return company


async def _read_upload(file: UploadFile, current_user: User) -> bytes:
    """识别/快速入账共用：限速 → 读文件 → 空文件/超限校验。"""
    # FIX-4：按登录用户限速（必须放在读文件/解析/模型调用之前）
    rate_limit.enforce(
        "ai:recognize",
        str(current_user.id),
        limit=rate_limit.RECOGNIZE_LIMIT,
        window_seconds=rate_limit.RECOGNIZE_WINDOW_SECONDS,
    )
    data = await file.read(invoice_recognize.MAX_UPLOAD_BYTES + 1)
    if not data:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_EMPTY_FILE_MESSAGE
        )
    if len(data) > invoice_recognize.MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=_TOO_LARGE_MESSAGE
        )
    return data


def _parse_upload(data: bytes, filename: str) -> invoice_parse.ParsedInvoice:
    """解析上传文件；解析层的中文提示原样转成 400。"""
    try:
        return invoice_parse.parse_invoice_file(data, filename=filename)
    except invoice_parse.InvoiceParseError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc) or "无法识别该文件，请重新上传",
        )


def _already_booked_message(entry: LedgerEntry) -> str:
    """与识别接口的重复提示同款格式（日期 + 价税合计）。"""
    return (
        f"这张发票已入账（{entry.date.isoformat()}，"
        f"{float(entry.total):,.2f} 元）"
    )


@router.post("/invoices/recognize", response_model=RecognizeResponse)
async def recognize_invoice(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> RecognizeResponse:
    """上传发票（JPG/PNG/WEBP/PDF/OFD/XML）-> 识别结果（不写台账）。"""
    company = _require_company(session, current_user)
    data = await _read_upload(file, current_user)

    try:
        parsed, result = await invoice_recognize.recognize_invoice(
            data, filename=file.filename or "", company=company, session=session
        )
    except invoice_parse.InvoiceParseError as exc:
        # 上传安全 / 解析失败：把解析层的中文提示原样返回
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc) or "无法识别该文件，请重新上传",
        )
    except llm.LLMError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=exc.message
        )

    invoice_file = invoice_recognize.save_invoice_file(
        data,
        parsed,
        company_id=int(company.id),
        original_name=file.filename or "",
    )
    session.add(invoice_file)
    session.commit()
    session.refresh(invoice_file)
    logger.info(
        "发票识别完成 company_id=%s file_id=%s direction=%s category=%s",
        company.id,
        invoice_file.id,
        result.direction,
        result.fields.get("category"),
    )
    return RecognizeResponse(
        file_id=invoice_file.id,
        preview_url=f"/api/invoices/{invoice_file.id}/preview",
        fields=result.fields,
        field_status=result.field_status,
        direction=result.direction,
        warnings=result.warnings,
        risk_tips=result.risk_tips,
        duplicate=result.duplicate,
    )


@router.post("/invoices/upload", response_model=UploadResponse)
async def upload_invoice(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> UploadResponse:
    """二维码优先入账：立即写台账并返回，AI 由后台 worker 补全（D32）。"""
    company = _require_company(session, current_user)
    data = await _read_upload(file, current_user)
    filename = file.filename or ""

    # 先做上传安全/格式解析（与识别接口同一套 400 文案），再做二维码解码。
    parsed = _parse_upload(data, filename)
    decode_started = time.monotonic()
    qr = await run_in_threadpool(
        invoice_qr.decode_invoice_qr_from_file, data, filename
    )
    decode_ms = int(round((time.monotonic() - decode_started) * 1000))

    invoice_file = invoice_recognize.save_invoice_file(
        data,
        parsed,
        company_id=int(company.id),
        original_name=filename,
    )
    session.add(invoice_file)
    session.commit()
    session.refresh(invoice_file)

    qr_number = (qr.invoice_number if qr is not None else "") or ""
    if qr_number:
        duplicate = invoice_recognize.find_duplicate_invoice(
            session, int(company.id), qr_number
        )
        if duplicate is not None:
            # 文件行保留；超过保留期后由 cleanup_uploads 脚本按未引用文件清理。
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=_already_booked_message(duplicate),
            )

    qr_field_names: list[str] = []
    if qr is not None:
        qr_field_names = ["invoice_number", "date"]
        if qr.amount is not None:
            qr_field_names.append("total" if qr.amount_is_total else "amount")

    entry_date = qr.date if qr is not None and qr.date is not None else DateOnly.today()
    qr_amount = qr.amount if qr is not None and qr.amount is not None else Decimal("0")

    # 复用台账创建路径的校验/科目派生（分类「其他」+ 支出），保证 subject 口径一致。
    payload = LedgerEntryIn(
        direction="expense",
        date=entry_date.isoformat(),
        amount=float(qr_amount),
        tax_rate=0,
        tax_amount=0,
        total=float(qr_amount),
        category="其他",
        invoice_number=qr_number or None,
        file_id=invoice_file.id,
        source="invoice",
        needs_review=True,
        review_notes="AI 分析中",
    )
    values = _validated_values(payload, session, company)

    now = utcnow()
    entry = LedgerEntry(
        company_id=int(company.id),
        created_at=now,
        updated_at=now,
        ai_status="pending",
        ai_attempts=0,
        qr_fields=",".join(qr_field_names),
        **values,
    )
    session.add(entry)
    session.commit()
    session.refresh(entry)

    invoice_ai_worker.notify()
    # 只记录是否命中二维码与耗时，绝不记录二维码文本/号码/金额。
    logger.info(
        "发票快速入账 company_id=%s entry_id=%s qr=%s decode_ms=%s",
        company.id,
        entry.id,
        "found" if qr is not None else "none",
        decode_ms,
    )
    return UploadResponse(
        entry=_entry_out(entry, invoice_file),
        qr_found=qr is not None,
        qr_fields=qr_field_names,
        message=_UPLOAD_QR_MESSAGE if qr is not None else _UPLOAD_NO_QR_MESSAGE,
    )


@router.get("/invoices/{file_id}/preview")
def get_invoice_preview(
    file_id: str,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> Response:
    """返回发票预览图（JPEG）：PDF/OFD 也已渲染成图片。"""
    company = _require_company(session, current_user)
    invoice_file = session.get(InvoiceFile, file_id)
    if invoice_file is None or invoice_file.company_id != company.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND_MESSAGE
        )
    preview_path = invoice_recognize.preview_path_for(invoice_file)
    if preview_path is None or not preview_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_PREVIEW_NOT_FOUND_MESSAGE
        )
    try:
        content = preview_path.read_bytes()
    except OSError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_PREVIEW_NOT_FOUND_MESSAGE
        )
    # D14：预览图包含名称/税号等敏感信息，禁止缓存
    return Response(
        content=content,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-store"},
    )


def _ascii_filename_fallback(filename: str, extension: str) -> str:
    """Content-Disposition 的 ASCII-safe filename= 兜底。"""
    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    if not re.search(r"[A-Za-z0-9]", fallback):
        fallback = f"invoice.{extension}" if extension else "invoice"
    return fallback


@router.get("/invoices/{file_id}/original")
def get_invoice_original(
    file_id: str,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> Response:
    """下载发票原件：同一公司可见；附件下载，禁止在应用源内联渲染。"""
    company = _require_company(session, current_user)
    invoice_file = session.get(InvoiceFile, file_id)
    if invoice_file is None or invoice_file.company_id != company.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND_MESSAGE
        )
    stored_path = Path(invoice_file.stored_path) if invoice_file.stored_path else None
    if stored_path is None or not stored_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_ORIGINAL_NOT_FOUND_MESSAGE
        )
    try:
        content = stored_path.read_bytes()
    except OSError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_ORIGINAL_NOT_FOUND_MESSAGE
        )

    extension = (
        Path(invoice_file.original_name or "").suffix.lower().lstrip(".")
        or stored_path.suffix.lower().lstrip(".")
    )
    filename = invoice_recognize.sanitize_original_filename(
        invoice_file.original_name or "", extension=extension
    )
    ascii_name = _ascii_filename_fallback(filename, extension)
    disposition = (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": disposition,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
