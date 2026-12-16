from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

ChannelType = Literal["COUPANG", "SMARTSTORE", "OWN_MALL"]
SUPPORTED_CHANNELS: tuple[ChannelType, ...] = ("COUPANG", "SMARTSTORE", "OWN_MALL")


class NormalizedOrderItem(BaseModel):
    """어댑터가 변환한 공통 주문 품목 계약."""

    model_config = ConfigDict(frozen=True)

    sku: str = Field(min_length=1, max_length=64)
    product_name: str = Field(min_length=1, max_length=200)
    quantity: int = Field(gt=0)
    unit_price: int = Field(ge=0)


class NormalizedOrder(BaseModel):
    """모든 판매 채널 JSON/웹훅을 단일 구조로 정규화한 공통 주문 계약."""

    model_config = ConfigDict(frozen=True)

    channel: ChannelType
    external_order_id: str = Field(min_length=1, max_length=128)
    ordered_at: datetime
    coupon_code: str | None = Field(default=None, max_length=64)
    coupon_discount_amount: int = Field(default=0, ge=0)
    items: list[NormalizedOrderItem] = Field(min_length=1)

    @field_validator("ordered_at")
    @classmethod
    def ensure_timezone_aware(cls, value: datetime) -> datetime:
        """PostgreSQL TIMESTAMPTZ 일관성을 위해 timezone-naive 입력을 UTC로 정규화한다."""
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


class ChannelOrderAdapter(Protocol):
    """판매 채널별 웹훅 페이로드 파서 인터페이스."""

    channel: ChannelType

    def parse(self, payload: dict[str, Any]) -> NormalizedOrder:
        """채널 원본 JSON 딕셔너리를 공통 NormalizedOrder로 변환한다."""
        ...
