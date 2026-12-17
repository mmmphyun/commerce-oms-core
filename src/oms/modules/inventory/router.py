from fastapi import APIRouter, Query, status

from oms.core.db import DbSession
from oms.core.tenant import TenantId
from oms.modules.inventory.schemas import (
    AllocateInventoryRequest,
    AllocateInventoryResponse,
    CreateLotRequest,
    LotResponse,
    ReleaseInventoryRequest,
    ReleaseInventoryResponse,
)
from oms.modules.inventory.service import InventoryService

router = APIRouter(prefix="/api/v1/inventory", tags=["inventory"])


@router.post("/lots", response_model=LotResponse, status_code=status.HTTP_201_CREATED)
async def create_lot(
    payload: CreateLotRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> LotResponse:
    """테넌트 소속 SKU의 신규 유통기한 로트를 입고한다."""
    lot = await InventoryService.create_lot(db, tenant_id, payload)
    await db.commit()
    return lot


@router.get("/lots", response_model=list[LotResponse])
async def list_lots(
    tenant_id: TenantId,
    db: DbSession,
    sku: str | None = Query(default=None),
    include_expired: bool = Query(default=False),
    include_empty: bool = Query(default=False),
) -> list[LotResponse]:
    """테넌트 소속 로트를 FEFO 순서(expires_at ASC, id ASC)로 조회한다."""
    return await InventoryService.list_lots(
        db,
        tenant_id,
        sku=sku,
        include_expired=include_expired,
        include_empty=include_empty,
    )


@router.post(
    "/allocations",
    response_model=AllocateInventoryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def allocate_inventory(
    payload: AllocateInventoryRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> AllocateInventoryResponse:
    """주문 품목 목록에 대해 지정된 동시성 전략으로 FEFO 로트 재고를 할당한다."""
    result = await InventoryService.allocate_items(db, tenant_id, payload)
    await db.commit()
    return result


@router.post("/releases", response_model=ReleaseInventoryResponse)
async def release_inventory(
    payload: ReleaseInventoryRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> ReleaseInventoryResponse:
    """부분 취소 수량을 할당된 원로트로 역순(expires_at DESC) 복원한다."""
    result = await InventoryService.release_allocation(db, tenant_id, payload)
    await db.commit()
    return result
