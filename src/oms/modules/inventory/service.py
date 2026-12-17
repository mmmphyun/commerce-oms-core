from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from oms.core.models import Tenant
from oms.modules.inventory.lock_strategies import (
    InventoryLockStrategy,
    PreparedAllocationItem,
    get_lock_strategy,
)
from oms.modules.inventory.models import InventoryAllocationHeader, InventoryLot
from oms.modules.inventory.schemas import (
    AllocateInventoryRequest,
    AllocateInventoryResponse,
    CreateLotRequest,
    LotResponse,
    ReleaseInventoryRequest,
    ReleaseInventoryResponse,
)


def _resolve_as_of_date(as_of_date: date | None) -> date:
    """UTC 기준 오늘 날짜를 반환하되, 결정론적 테스트를 위한 날짜 주입을 허용한다."""
    return as_of_date if as_of_date is not None else datetime.now(UTC).date()


def _extract_pg_sqlstate(exc: IntegrityError) -> str | None:
    """SQLAlchemy IntegrityError에서 PostgreSQL/asyncpg SQLSTATE 코드를 추출한다."""
    orig = exc.orig
    if orig is None:
        return None
    sqlstate = getattr(orig, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate
    cause = getattr(orig, "__cause__", None)
    cause_state = getattr(cause, "sqlstate", None)
    return cause_state if isinstance(cause_state, str) else None


class InventoryService:
    """FEFO 로트 재고 입고, 분할 차감 및 부분 취소 원로트 복원 서비스.

    Constraints:
    - 오케스트레이터 단일 트랜잭션(Unit of Work) 보존을 위해 쓰기 메서드는 flush()까지만 수행한다.
    """

    @staticmethod
    async def create_lot(
        session: AsyncSession,
        tenant_id: UUID,
        req: CreateLotRequest,
        *,
        as_of_date: date | None = None,
    ) -> LotResponse:
        """유통기한 로트를 입고한다. 만료일 경과 시 422, 중복 로트 번호 시 409를 반환한다."""
        tenant_exists = await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
        if tenant_exists is None:
            raise NotFoundError("Tenant not found")

        today = _resolve_as_of_date(as_of_date)
        if req.expires_at <= today:
            raise UnprocessableError("Lot expiration date must be after current UTC date")

        new_lot_id = uuid4()
        insert_stmt = (
            pg_insert(InventoryLot)
            .values(
                id=new_lot_id,
                tenant_id=tenant_id,
                sku=req.sku,
                lot_number=req.lot_number,
                expires_at=req.expires_at,
                initial_qty=req.initial_qty,
                available_qty=req.initial_qty,
                version=1,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "sku", "lot_number"])
            .returning(InventoryLot.id)
        )
        inserted_id = await session.scalar(insert_stmt)
        if inserted_id is None:
            raise ConflictError("Inventory lot already exists for this SKU")

        await session.flush()
        lot = await session.scalar(select(InventoryLot).where(InventoryLot.id == inserted_id))
        if lot is None:
            raise NotFoundError("Created inventory lot not found")
        return LotResponse.model_validate(lot)

    @staticmethod
    async def list_lots(
        session: AsyncSession,
        tenant_id: UUID,
        *,
        sku: str | None = None,
        include_expired: bool = False,
        include_empty: bool = False,
        as_of_date: date | None = None,
    ) -> list[LotResponse]:
        """테넌트 소속 로트를 FEFO 순서(expires_at ASC, id ASC)로 조회한다."""
        today = _resolve_as_of_date(as_of_date)
        stmt = select(InventoryLot).where(InventoryLot.tenant_id == tenant_id)
        if sku is not None:
            stmt = stmt.where(InventoryLot.sku == sku)
        if not include_expired:
            stmt = stmt.where(InventoryLot.expires_at > today)
        if not include_empty:
            stmt = stmt.where(InventoryLot.available_qty > 0)

        stmt = stmt.order_by(InventoryLot.expires_at.asc(), InventoryLot.id.asc())
        lots = list(await session.scalars(stmt))
        return [LotResponse.model_validate(lot) for lot in lots]

    @staticmethod
    async def allocate_items(
        session: AsyncSession,
        tenant_id: UUID,
        req: AllocateInventoryRequest,
        *,
        as_of_date: date | None = None,
        strategy: InventoryLockStrategy | None = None,
    ) -> AllocateInventoryResponse:
        """주문 품목별 할당 헤더를 예약한 뒤 FEFO 전략으로 로트 재고를 분할 차감한다."""
        order_item_ids = [item.order_item_id for item in req.items]
        if len(set(order_item_ids)) != len(order_item_ids):
            raise UnprocessableError("Duplicate order_item_id in allocation request")

        resolved_strategy = strategy or get_lock_strategy(req.lock_strategy)
        today = _resolve_as_of_date(as_of_date)

        # Level 1 락: order_item_id ASC 순서로 헤더를 예약해 순환 대기를 차단한다.
        prepared_items: list[PreparedAllocationItem] = []
        for item in sorted(req.items, key=lambda entry: entry.order_item_id):
            new_header_id = uuid4()
            header_stmt = (
                pg_insert(InventoryAllocationHeader)
                .values(
                    id=new_header_id,
                    tenant_id=tenant_id,
                    order_item_id=item.order_item_id,
                    sku=item.sku,
                    requested_qty=item.quantity,
                    lock_strategy=resolved_strategy.strategy_name,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "order_item_id"])
                .returning(InventoryAllocationHeader.id)
            )
            try:
                header_id = await session.scalar(header_stmt)
            except IntegrityError as exc:
                if _extract_pg_sqlstate(exc) == "23503":
                    raise NotFoundError("Order item not found for tenant") from exc
                raise

            if header_id is None:
                raise ConflictError("Order item is already allocated")

            prepared_items.append(
                PreparedAllocationItem(
                    header_id=header_id,
                    order_item_id=item.order_item_id,
                    sku=item.sku,
                    quantity=item.quantity,
                )
            )

        # Level 2 락: 선택된 전략이 (sku ASC -> expires_at ASC, id ASC) 순으로 로트 수량을 차감한다.
        details, retry_count = await resolved_strategy.allocate(
            session,
            tenant_id,
            prepared_items,
            today,
        )
        return AllocateInventoryResponse(
            lock_strategy=resolved_strategy.strategy_name,
            retry_count=retry_count,
            allocations=details,
        )

    @staticmethod
    async def release_allocation(
        session: AsyncSession,
        tenant_id: UUID,
        req: ReleaseInventoryRequest,
        *,
        strategy: InventoryLockStrategy | None = None,
    ) -> ReleaseInventoryResponse:
        """부분 취소 수량을 할당 헤더 락 직렬화 후 역순 원로트(expires_at DESC)로 복원한다."""
        resolved_strategy = strategy or get_lock_strategy(req.lock_strategy)

        # Level 1 락: 동일 품목의 동시 부분 취소 요청을 할당 헤더 1행 FOR UPDATE로 직렬화한다.
        header_stmt = (
            select(InventoryAllocationHeader)
            .where(
                InventoryAllocationHeader.tenant_id == tenant_id,
                InventoryAllocationHeader.order_item_id == req.order_item_id,
            )
            .with_for_update()
        )
        header = await session.scalar(header_stmt)
        if header is None:
            raise NotFoundError("Inventory allocation not found for order item")

        details, retry_count = await resolved_strategy.release(
            session,
            tenant_id,
            header,
            req.release_qty,
        )
        return ReleaseInventoryResponse(
            order_item_id=req.order_item_id,
            lock_strategy=resolved_strategy.strategy_name,
            retry_count=retry_count,
            released_qty=sum(detail.restored_qty for detail in details),
            releases=details,
        )
