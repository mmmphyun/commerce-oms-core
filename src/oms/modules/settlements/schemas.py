from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

LedgerEventType = Literal["PAYMENT_CAPTURED", "PARTIAL_CANCEL", "FULL_CANCEL"]
AccountCodeType = Literal[
    "PG_RECEIVABLE",
    "SALES_REVENUE",
    "COUPON_EXPENSE",
    "REFUND_PAYABLE",
]
EntrySideType = Literal["DEBIT", "CREDIT"]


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
