from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class OrderItemResponse(BaseModel):
    """주문 품목 응답 스키마."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    sku: str
    product_name: str
    quantity: int
    cancelled_quantity: int
    unit_price: int
    gross_amount: int
    allocated_coupon_amount: int
    net_amount: int
    refunded_amount: int
    refunded_coupon_amount: int


class OrderResponse(BaseModel):
    """공통 정규화 주문 응답 스키마 (내부 raw_payload 미노출)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    channel: str
    external_order_id: str
    status: str
    gross_amount: int
    coupon_discount_amount: int
    net_amount: int
    refunded_amount: int
    coupon_code: str | None
    ordered_at: datetime
    created_at: datetime
    items: list[OrderItemResponse]


class OrderIngestResponse(BaseModel):
    """웹훅 주문 수집 응답 스키마."""

    model_config = ConfigDict(from_attributes=True)

    is_duplicate: bool
    order: OrderResponse


class OrderItemCancelInput(BaseModel):
    """오케스트레이터가 전달하는 주문 품목 부분 취소 입력."""

    model_config = ConfigDict(frozen=True)

    order_item_id: UUID
    cancel_qty: int = Field(gt=0)


class OrderItemCancelApplied(BaseModel):
    """품목별 부분 취소 금액 및 갱신 누적치 계약."""

    model_config = ConfigDict(frozen=True)

    order_item_id: UUID
    sku: str
    cancel_qty: int
    cancel_gross_amount: int
    cancel_coupon_amount: int
    cancel_cash_amount: int
    new_cancelled_quantity: int
    new_refunded_amount: int
    new_refunded_coupon_amount: int


class OrderCancelSummary(BaseModel):
    """주문 단위 부분·전액 취소 계산 및 전이 결과."""

    model_config = ConfigDict(frozen=True)

    order_id: UUID
    new_status: str
    is_full_cancel: bool
    total_cancel_gross: int
    total_cancel_coupon: int
    total_cancel_cash: int
    items: list[OrderItemCancelApplied]
