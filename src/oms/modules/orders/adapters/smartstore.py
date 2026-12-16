from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from oms.core.exceptions import UnprocessableError
from oms.modules.orders.adapters.base import (
    ChannelType,
    NormalizedOrder,
    NormalizedOrderItem,
)


class _SmartStoreOrderHeader(BaseModel):
    orderId: str = Field(min_length=1, max_length=128)
    paymentDate: datetime


class _SmartStoreCoupon(BaseModel):
    code: str | None = None
    discountPrice: int = Field(default=0, ge=0)


class _SmartStoreProductOrder(BaseModel):
    sellerProductCode: str = Field(min_length=1, max_length=64)
    productName: str = Field(min_length=1, max_length=200)
    quantity: int = Field(gt=0)
    unitPrice: int = Field(ge=0)


class _SmartStorePayload(BaseModel):
    order: _SmartStoreOrderHeader
    coupon: _SmartStoreCoupon = Field(default_factory=_SmartStoreCoupon)
    productOrders: list[_SmartStoreProductOrder] = Field(min_length=1)


class SmartStoreOrderAdapter:
    """스마트스토어 주문 웹훅 JSON을 공통 주문 스키마로 변환하는 어댑터."""

    channel: ChannelType = "SMARTSTORE"

    def parse(self, payload: dict[str, Any]) -> NormalizedOrder:
        try:
            parsed = _SmartStorePayload.model_validate(payload)
            return NormalizedOrder(
                channel=self.channel,
                external_order_id=parsed.order.orderId,
                ordered_at=parsed.order.paymentDate,
                coupon_code=parsed.coupon.code,
                coupon_discount_amount=parsed.coupon.discountPrice,
                items=[
                    NormalizedOrderItem(
                        sku=item.sellerProductCode,
                        product_name=item.productName,
                        quantity=item.quantity,
                        unit_price=item.unitPrice,
                    )
                    for item in parsed.productOrders
                ],
            )
        except ValidationError as exc:
            raise UnprocessableError(
                f"Invalid SMARTSTORE payload: {exc.errors()[0]['msg']}"
            ) from exc
