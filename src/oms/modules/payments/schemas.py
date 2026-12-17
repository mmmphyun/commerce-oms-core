from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from oms.modules.inventory.schemas import LockStrategyType

PaymentTxType = Literal["CHARGE", "PARTIAL_REFUND", "FULL_REFUND"]
PaymentTxStatus = Literal["PENDING", "SUCCEEDED", "FAILED"]


class ChargeOrderRequest(BaseModel):
    """주문 결제(및 CREATED 상태 시 FEFO 재고 선할당) 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    lock_strategy: LockStrategyType = "PESSIMISTIC"


class ChargeOrderResponse(BaseModel):
    """결제 확정 응답 스키마."""

    model_config = ConfigDict(frozen=True)

    order_id: UUID
    order_status: str
    payment_tx_id: UUID
    pg_transaction_id: str | None
    charged_amount: int
    journal_id: UUID
    settlement_month: str


class CancelItemRequest(BaseModel):
    """부분 취소 대상 품목·수량 항목."""

    model_config = ConfigDict(frozen=True)

    order_item_id: UUID
    cancel_qty: int = Field(gt=0)


class CancelOrderRequest(BaseModel):
    """다중 품목 부분·전액 취소 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    lock_strategy: LockStrategyType = "PESSIMISTIC"
    items: list[CancelItemRequest] = Field(min_length=1)


class CancelledItemDetail(BaseModel):
    """취소된 개별 품목 정산·복원 결과."""

    model_config = ConfigDict(frozen=True)

    order_item_id: UUID
    sku: str
    cancelled_qty: int
    refunded_gross_amount: int
    refunded_coupon_amount: int
    refunded_cash_amount: int


class CancelOrderResponse(BaseModel):
    """부분·전액 취소 확정 응답 스키마."""

    model_config = ConfigDict(frozen=True)

    order_id: UUID
    order_status: str
    payment_tx_id: UUID
    tx_type: PaymentTxType
    pg_transaction_id: str | None
    refunded_gross_amount: int
    refunded_coupon_amount: int
    refunded_cash_amount: int
    journal_id: UUID
    settlement_month: str
    items: list[CancelledItemDetail]


class PaymentTransactionResponse(BaseModel):
    """결제·환불 트랜잭션 이력 조회 응답 스키마."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    order_id: UUID
    idempotency_key: str
    tx_type: PaymentTxType
    status: PaymentTxStatus
    amount: int
    pg_transaction_id: str | None
    failure_code: str | None
    created_at: datetime
