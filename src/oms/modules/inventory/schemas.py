from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

LockStrategyType = Literal["PESSIMISTIC", "OPTIMISTIC"]


class CreateLotRequest(BaseModel):
    """유통기한 로트 입고 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    sku: str = Field(min_length=1, max_length=64)
    lot_number: str = Field(min_length=1, max_length=64)
    expires_at: date
    initial_qty: int = Field(gt=0)


class LotResponse(BaseModel):
    """로트 재고 조회·생성 응답 스키마."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    sku: str
    lot_number: str
    expires_at: date
    initial_qty: int
    available_qty: int
    version: int


class AllocationItemRequest(BaseModel):
    """주문 품목 단위 FEFO 재고 할당 요청 항목."""

    model_config = ConfigDict(frozen=True)

    order_item_id: UUID
    sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(gt=0)


class AllocateInventoryRequest(BaseModel):
    """다중 주문 품목 FEFO 재고 차감 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    lock_strategy: LockStrategyType = "PESSIMISTIC"
    items: list[AllocationItemRequest] = Field(min_length=1)


class LotAllocationDetail(BaseModel):
    """로트별 차감 내역 응답 항목."""

    model_config = ConfigDict(frozen=True)

    allocation_id: UUID
    order_item_id: UUID
    lot_id: UUID
    lot_number: str
    expires_at: date
    allocated_qty: int
    released_qty: int


class AllocateInventoryResponse(BaseModel):
    """FEFO 재고 차감 결과 및 락 경합 관측 스키마."""

    model_config = ConfigDict(frozen=True)

    lock_strategy: LockStrategyType
    retry_count: int
    allocations: list[LotAllocationDetail]


class ReleaseInventoryRequest(BaseModel):
    """부분 취소 시 원로트 재고 복원 요청 스키마."""

    model_config = ConfigDict(frozen=True)

    order_item_id: UUID
    release_qty: int = Field(gt=0)
    lock_strategy: LockStrategyType = "PESSIMISTIC"


class LotReleaseDetail(BaseModel):
    """원로트 복원 상세 내역 응답 항목."""

    model_config = ConfigDict(frozen=True)

    allocation_id: UUID
    lot_id: UUID
    lot_number: str
    expires_at: date
    restored_qty: int
    total_released_qty: int


class ReleaseInventoryResponse(BaseModel):
    """원로트 재고 복원 결과 및 락 경합 관측 스키마."""

    model_config = ConfigDict(frozen=True)

    order_item_id: UUID
    lock_strategy: LockStrategyType
    retry_count: int
    released_qty: int
    releases: list[LotReleaseDetail]
