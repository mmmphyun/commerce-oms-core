from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

LedgerEventType = Literal["PAYMENT_CAPTURED", "PARTIAL_CANCEL", "FULL_CANCEL"]
AccountCodeType = Literal[
    "PG_RECEIVABLE",
    "SALES_REVENUE",
    "COUPON_EXPENSE",
    "REFUND_PAYABLE",
]
EntrySideType = Literal["DEBIT", "CREDIT"]

FileDirectionType = Literal["UPLOAD_EXTERNAL", "EXPORT_MONTHLY"]
FileStatusType = Literal["PENDING", "READY", "FAILED"]
AllowedUploadContentType = Literal["text/csv"]
SETTLEMENT_MONTH_PATTERN = r"^[0-9]{4}-(0[1-9]|1[0-2])$"


class JournalLineSpec(BaseModel):
    """복식 부기 분개 1행 명세."""

    model_config = ConfigDict(frozen=True)

    account_code: AccountCodeType
    entry_side: EntrySideType
    amount: int


class LedgerEntryResponse(BaseModel):
    """정산 원장 분개 행 조회 스키마."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: UUID
    journal_id: UUID
    order_id: UUID
    payment_tx_id: UUID
    event_type: LedgerEventType
    account_code: AccountCodeType
    entry_side: EntrySideType
    amount: int
    settlement_month: str
    recorded_at: datetime


class CreateUploadUrlRequest(BaseModel):
    """외부 정산 CSV Presigned PUT 발급 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    settlement_month: str = Field(pattern=SETTLEMENT_MONTH_PATTERN)
    content_length: int = Field(ge=1)
    content_type: AllowedUploadContentType = "text/csv"


class CompleteUploadRequest(BaseModel):
    """Presigned PUT 완료 확정 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    expected_etag: str | None = Field(default=None, min_length=1, max_length=128)


class SettlementFileResponse(BaseModel):
    """정산 업로드·익스포트 파일 메타데이터 응답 스키마."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    direction: FileDirectionType
    settlement_month: str
    object_key: str
    status: FileStatusType
    content_type: str
    size_bytes: int | None
    etag: str | None
    row_count: int | None
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None


class UploadUrlResponse(BaseModel):
    """Presigned PUT 업로드 URL 발급 응답 스키마."""

    model_config = ConfigDict(frozen=True)

    file: SettlementFileResponse
    upload_url: str
    method: Literal["PUT"] = "PUT"
    required_headers: dict[str, str]
    expires_in_seconds: int
    expires_at: datetime


class DownloadUrlResponse(BaseModel):
    """Presigned GET 다운로드 URL 발급 응답 스키마."""

    model_config = ConfigDict(frozen=True)

    file: SettlementFileResponse
    download_url: str
    method: Literal["GET"] = "GET"
    expires_in_seconds: int
    expires_at: datetime


ExportUploadMode = Literal["SINGLE_PUT", "MULTIPART"]


class ExportMonthlyRequest(BaseModel):
    """월별 정산 원장 CSV 스트리밍 익스포트 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    settlement_month: str = Field(pattern=SETTLEMENT_MONTH_PATTERN)


class ExportMonthlyResponse(BaseModel):
    """월별 정산 원장 CSV 스트리밍 익스포트 완료 응답 스키마."""

    model_config = ConfigDict(frozen=True)

    file: SettlementFileResponse
    upload_mode: ExportUploadMode
    part_count: int
    debit_total: int
    credit_total: int
