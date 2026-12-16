from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from oms.core.exceptions import UnprocessableError
from oms.modules.orders.adapters.base import (
    ChannelType,
    NormalizedOrder,
    NormalizedOrderItem,
)


class _OwnMallItem(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    qty: int = Field(gt=0)
    price: int = Field(ge=0)


class _OwnMallPayload(BaseModel):
    external_order_id: str = Field(min_length=1, max_length=128)
    ordered_at: datetime
    coupon_code: str | None = None
    coupon_discount_amount: int = Field(default=0, ge=0)
    items: list[_OwnMallItem] = Field(min_length=1)


class OwnMallOrderAdapter:
    """자사몰 주문 웹훅 JSON을 공통 주문 스키마로 변환하는 어댑터."""

    channel: ChannelType = "OWN_MALL"

    def parse(self, payload: dict[str, Any]) -> NormalizedOrder:
        try:
            parsed = _OwnMallPayload.model_validate(payload)
            return NormalizedOrder(
                channel=self.channel,
                external_order_id=parsed.external_order_id,
                ordered_at=parsed.ordered_at,
                coupon_code=parsed.coupon_code,
                coupon_discount_amount=parsed.coupon_discount_amount,
                items=[
                    NormalizedOrderItem(
                        sku=item.sku,
                        product_name=item.name,
                        quantity=item.qty,
                        unit_price=item.price,
                    )
                    for item in parsed.items
                ],
            )
        except ValidationError as exc:
            raise UnprocessableError(f"Invalid OWN_MALL payload: {exc.errors()[0]['msg']}") from exc
