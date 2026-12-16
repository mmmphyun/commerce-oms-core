from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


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
