from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from oms.core.exceptions import UnprocessableError
from oms.modules.orders.adapters.base import (
    ChannelType,
    NormalizedOrder,
    NormalizedOrderItem,
)


class _CoupangDiscount(BaseModel):
    couponCode: str | None = None
    couponAmount: int = Field(default=0, ge=0)


class _CoupangItem(BaseModel):
    vendorItemId: str = Field(min_length=1, max_length=64)
    vendorItemName: str = Field(min_length=1, max_length=200)
    shippingCount: int = Field(gt=0)
    salesPrice: int = Field(ge=0)


class _CoupangPayload(BaseModel):
    orderId: str = Field(min_length=1, max_length=128)
    orderedAt: datetime
    discount: _CoupangDiscount = Field(default_factory=_CoupangDiscount)
    orderItems: list[_CoupangItem] = Field(min_length=1)


class CoupangOrderAdapter:
    """쿠팡 주문 웹훅 JSON을 공통 주문 스키마로 변환하는 어댑터."""

    channel: ChannelType = "COUPANG"

    def parse(self, payload: dict[str, Any]) -> NormalizedOrder:
        try:
            parsed = _CoupangPayload.model_validate(payload)
            return NormalizedOrder(
                channel=self.channel,
                external_order_id=parsed.orderId,
                ordered_at=parsed.orderedAt,
                coupon_code=parsed.discount.couponCode,
                coupon_discount_amount=parsed.discount.couponAmount,
                items=[
                    NormalizedOrderItem(
                        sku=item.vendorItemId,
                        product_name=item.vendorItemName,
                        quantity=item.shippingCount,
                        unit_price=item.salesPrice,
                    )
                    for item in parsed.orderItems
                ],
            )
        except ValidationError as exc:
            raise UnprocessableError(f"Invalid COUPANG payload: {exc.errors()[0]['msg']}") from exc
