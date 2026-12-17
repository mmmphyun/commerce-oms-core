import asyncio
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.exceptions import (
    InsufficientStockError,
    OptimisticLockConflictError,
    UnprocessableError,
)
from oms.modules.inventory.models import (
    InventoryAllocation,
    InventoryAllocationHeader,
    InventoryLot,
)
from oms.modules.inventory.schemas import (
    LockStrategyType,
    LotAllocationDetail,
    LotReleaseDetail,
)


@dataclass(frozen=True, slots=True)
class PreparedAllocationItem:
    """할당 헤더 예약 완료 후 락 전략에 전달되는 품목 단위 입력."""

    header_id: UUID
    order_item_id: UUID
    sku: str
    quantity: int


@dataclass(frozen=True, slots=True)
class LotSnapshot:
    """FEFO 차감 계획 산출용 불변 로트 스냅샷."""

    lot_id: UUID
    lot_number: str
    expires_at: date
    available_qty: int
    version: int


@dataclass(frozen=True, slots=True)
class AllocationSnapshot:
    """원로트 역순 복원 계획 산출용 불변 할당 스냅샷."""

    allocation_id: UUID
    lot_id: UUID
    lot_number: str
    expires_at: date
    allocated_qty: int
    released_qty: int
    lot_version: int

    @property
    def remaining_qty(self) -> int:
        return self.allocated_qty - self.released_qty


class _CasRetrySignal(Exception):
    """낙관적 락 CAS 갱신 충돌 시 SAVEPOINT 롤백 및 재시도를 트리거하는 내부 신호."""


def plan_fefo_deductions(
    lots: Sequence[LotSnapshot],
    requested_qty: int,
) -> list[tuple[LotSnapshot, int]]:
    """(expires_at ASC, id ASC) 정렬 로트 목록에서 FEFO 분할 차감 수량을 산출한다.

    Constraints:
    - 입력 lots는 이미 (expires_at ASC, lot_id ASC) 순서로 정렬되어 있어야 한다.
    - 가용 총량이 requested_qty 미만이면 부분 차감 없이 InsufficientStockError(422)를 발생시킨다.
    """
    if requested_qty <= 0:
        raise UnprocessableError("Allocation quantity must be positive")

    remaining = requested_qty
    plan: list[tuple[LotSnapshot, int]] = []
    for lot in lots:
        if remaining == 0:
            break
        if lot.available_qty <= 0:
            continue
        deduct = min(lot.available_qty, remaining)
        plan.append((lot, deduct))
        remaining -= deduct

    if remaining > 0:
        raise InsufficientStockError("Insufficient available stock for FEFO allocation")

    return plan


def plan_reverse_fefo_releases(
    allocations: Sequence[AllocationSnapshot],
    release_qty: int,
) -> list[tuple[AllocationSnapshot, int]]:
    """부분 취소 수량을 유통기한이 긴 원로트(expires_at DESC, lot_id DESC) 순으로 배분한다.

    Why:
    - 임박 로트를 먼저 소진하고 기한이 넉넉한 로트를 재판매 가능 상태로 우선 복원한다.
    """
    if release_qty <= 0:
        raise UnprocessableError("Release quantity must be positive")

    total_remaining = sum(alloc.remaining_qty for alloc in allocations)
    if release_qty > total_remaining:
        raise UnprocessableError("Release quantity exceeds remaining allocated quantity")

    ordered = sorted(
        allocations,
        key=lambda alloc: (alloc.expires_at, alloc.lot_id),
        reverse=True,
    )
    remaining = release_qty
    plan: list[tuple[AllocationSnapshot, int]] = []
    for alloc in ordered:
        if remaining == 0:
            break
        if alloc.remaining_qty <= 0:
            continue
        restore = min(alloc.remaining_qty, remaining)
        plan.append((alloc, restore))
        remaining -= restore

    return plan


def compute_full_jitter_delay(
    attempt: int,
    *,
    base_delay: float = 0.01,
    max_delay: float = 0.2,
    rng: Callable[[float, float], float] = random.uniform,
) -> float:
    """Thundering Herd 완화를 위해 Full Jitter 지수 백오프 대기 시간(초)을 계산한다."""
    if attempt < 0:
        raise ValueError("attempt must be non-negative")
    upper = min(max_delay, base_delay * (2**attempt))
    if upper <= 0:
        return 0.0
    return rng(0.0, upper)


class InventoryLockStrategy(Protocol):
    """FEFO 재고 차감·원로트 복원 동시성 전략 인터페이스."""

    strategy_name: LockStrategyType

    async def allocate(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        items: Sequence[PreparedAllocationItem],
        as_of_date: date,
    ) -> tuple[list[LotAllocationDetail], int]:
        """품목 목록에 대해 FEFO 차감을 수행하고 (할당 상세, 재시도 횟수)를 반환한다."""
        ...

    async def release(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        header: InventoryAllocationHeader,
        release_qty: int,
    ) -> tuple[list[LotReleaseDetail], int]:
        """부분 취소 수량을 원로트에 복원하고 (복원 상세, 재시도 횟수)를 반환한다."""
        ...


class PessimisticStrategy:
    """PostgreSQL SELECT ... FOR UPDATE 기반 비관적 락 전략."""

    strategy_name: LockStrategyType = "PESSIMISTIC"

    async def allocate(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        items: Sequence[PreparedAllocationItem],
        as_of_date: date,
    ) -> tuple[list[LotAllocationDetail], int]:
        # 교차 SKU 주문 간 순환 대기를 막기 위해 품목과 로트 락 순서를 전역 고정한다.
        sorted_items = sorted(items, key=lambda item: (item.sku, item.order_item_id))
        details: list[LotAllocationDetail] = []

        for item in sorted_items:
            stmt = (
                select(InventoryLot)
                .where(
                    InventoryLot.tenant_id == tenant_id,
                    InventoryLot.sku == item.sku,
                    InventoryLot.expires_at > as_of_date,
                    InventoryLot.available_qty > 0,
                )
                .order_by(InventoryLot.expires_at.asc(), InventoryLot.id.asc())
                .with_for_update()
            )
            lots = list(await session.scalars(stmt))
            lot_by_id = {lot.id: lot for lot in lots}
            snapshots = [
                LotSnapshot(
                    lot_id=lot.id,
                    lot_number=lot.lot_number,
                    expires_at=lot.expires_at,
                    available_qty=lot.available_qty,
                    version=lot.version,
                )
                for lot in lots
            ]
            deductions = plan_fefo_deductions(snapshots, item.quantity)

            for lot_snap, deduct_qty in deductions:
                lot = lot_by_id[lot_snap.lot_id]
                lot.available_qty -= deduct_qty
                lot.version += 1

                allocation_id = uuid4()
                session.add(
                    InventoryAllocation(
                        id=allocation_id,
                        tenant_id=tenant_id,
                        header_id=item.header_id,
                        order_item_id=item.order_item_id,
                        lot_id=lot.id,
                        allocated_qty=deduct_qty,
                        released_qty=0,
                        lock_strategy=self.strategy_name,
                    )
                )
                details.append(
                    LotAllocationDetail(
                        allocation_id=allocation_id,
                        order_item_id=item.order_item_id,
                        lot_id=lot.id,
                        lot_number=lot.lot_number,
                        expires_at=lot.expires_at,
                        allocated_qty=deduct_qty,
                        released_qty=0,
                    )
                )

            # 동일 요청 내 동일 SKU 후속 품목이 갱신된 잔량을 읽도록 트랜잭션 버퍼에 즉시 반영한다.
            await session.flush()

        return details, 0

    async def release(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        header: InventoryAllocationHeader,
        release_qty: int,
    ) -> tuple[list[LotReleaseDetail], int]:
        alloc_stmt = (
            select(InventoryAllocation)
            .where(
                InventoryAllocation.tenant_id == tenant_id,
                InventoryAllocation.header_id == header.id,
            )
            .order_by(InventoryAllocation.id.asc())
            .with_for_update()
        )
        allocations = list(await session.scalars(alloc_stmt))
        if not allocations:
            raise UnprocessableError("No allocations found for order item")

        lot_ids = [alloc.lot_id for alloc in allocations]
        # 차감 경로와 동일한 (expires_at ASC, id ASC) 순서로 로트 행 락을 획득해 데드락을 방지한다.
        lot_stmt = (
            select(InventoryLot)
            .where(
                InventoryLot.tenant_id == tenant_id,
                InventoryLot.id.in_(lot_ids),
            )
            .order_by(InventoryLot.expires_at.asc(), InventoryLot.id.asc())
            .with_for_update()
        )
        lots = list(await session.scalars(lot_stmt))
        lot_by_id = {lot.id: lot for lot in lots}
        alloc_by_id = {alloc.id: alloc for alloc in allocations}

        snapshots = [
            AllocationSnapshot(
                allocation_id=alloc.id,
                lot_id=alloc.lot_id,
                lot_number=lot_by_id[alloc.lot_id].lot_number,
                expires_at=lot_by_id[alloc.lot_id].expires_at,
                allocated_qty=alloc.allocated_qty,
                released_qty=alloc.released_qty,
                lot_version=lot_by_id[alloc.lot_id].version,
            )
            for alloc in allocations
        ]
        release_plan = plan_reverse_fefo_releases(snapshots, release_qty)

        details: list[LotReleaseDetail] = []
        for snap, restore_qty in release_plan:
            alloc = alloc_by_id[snap.allocation_id]
            lot = lot_by_id[snap.lot_id]
            alloc.released_qty += restore_qty
            # 만료 로트도 재고 보존 등식 유지를 위해 가용 수량을 복원한다.
            lot.available_qty += restore_qty
            lot.version += 1
            details.append(
                LotReleaseDetail(
                    allocation_id=alloc.id,
                    lot_id=lot.id,
                    lot_number=lot.lot_number,
                    expires_at=lot.expires_at,
                    restored_qty=restore_qty,
                    total_released_qty=alloc.released_qty,
                )
            )

        await session.flush()
        return details, 0


class OptimisticStrategy:
    """version CAS + SAVEPOINT 격리 + Full Jitter 재시도 기반 낙관적 락 전략."""

    strategy_name: LockStrategyType = "OPTIMISTIC"

    def __init__(
        self,
        *,
        max_retries: int = 8,
        base_delay: float = 0.01,
        max_delay: float = 0.2,
    ) -> None:
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay

    async def allocate(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        items: Sequence[PreparedAllocationItem],
        as_of_date: date,
    ) -> tuple[list[LotAllocationDetail], int]:
        sorted_items = sorted(items, key=lambda item: (item.sku, item.order_item_id))

        for attempt in range(self.max_retries + 1):
            try:
                async with session.begin_nested():
                    details: list[LotAllocationDetail] = []
                    for item in sorted_items:
                        stmt = (
                            select(InventoryLot)
                            .where(
                                InventoryLot.tenant_id == tenant_id,
                                InventoryLot.sku == item.sku,
                                InventoryLot.expires_at > as_of_date,
                                InventoryLot.available_qty > 0,
                            )
                            .order_by(InventoryLot.expires_at.asc(), InventoryLot.id.asc())
                            .execution_options(populate_existing=True)
                        )
                        lots = list(await session.scalars(stmt))
                        snapshots = [
                            LotSnapshot(
                                lot_id=lot.id,
                                lot_number=lot.lot_number,
                                expires_at=lot.expires_at,
                                available_qty=lot.available_qty,
                                version=lot.version,
                            )
                            for lot in lots
                        ]
                        deductions = plan_fefo_deductions(snapshots, item.quantity)

                        for lot_snap, deduct_qty in deductions:
                            cas_stmt = (
                                update(InventoryLot)
                                .where(
                                    InventoryLot.tenant_id == tenant_id,
                                    InventoryLot.id == lot_snap.lot_id,
                                    InventoryLot.version == lot_snap.version,
                                    InventoryLot.available_qty >= deduct_qty,
                                    InventoryLot.expires_at > as_of_date,
                                )
                                .values(
                                    available_qty=InventoryLot.available_qty - deduct_qty,
                                    version=InventoryLot.version + 1,
                                )
                                .execution_options(synchronize_session=False)
                            )
                            cas_result = await session.execute(cas_stmt)
                            if cas_result.rowcount != 1:
                                raise _CasRetrySignal()

                            allocation_id = uuid4()
                            session.add(
                                InventoryAllocation(
                                    id=allocation_id,
                                    tenant_id=tenant_id,
                                    header_id=item.header_id,
                                    order_item_id=item.order_item_id,
                                    lot_id=lot_snap.lot_id,
                                    allocated_qty=deduct_qty,
                                    released_qty=0,
                                    lock_strategy=self.strategy_name,
                                )
                            )
                            details.append(
                                LotAllocationDetail(
                                    allocation_id=allocation_id,
                                    order_item_id=item.order_item_id,
                                    lot_id=lot_snap.lot_id,
                                    lot_number=lot_snap.lot_number,
                                    expires_at=lot_snap.expires_at,
                                    allocated_qty=deduct_qty,
                                    released_qty=0,
                                )
                            )

                    await session.flush()
                    return details, attempt
            except _CasRetrySignal:
                if attempt == self.max_retries:
                    raise OptimisticLockConflictError() from None
                delay = compute_full_jitter_delay(
                    attempt,
                    base_delay=self.base_delay,
                    max_delay=self.max_delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)

        raise OptimisticLockConflictError()

    async def release(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        header: InventoryAllocationHeader,
        release_qty: int,
    ) -> tuple[list[LotReleaseDetail], int]:
        for attempt in range(self.max_retries + 1):
            try:
                async with session.begin_nested():
                    alloc_stmt = (
                        select(InventoryAllocation)
                        .where(
                            InventoryAllocation.tenant_id == tenant_id,
                            InventoryAllocation.header_id == header.id,
                        )
                        .order_by(InventoryAllocation.id.asc())
                        .execution_options(populate_existing=True)
                    )
                    allocations = list(await session.scalars(alloc_stmt))
                    if not allocations:
                        raise UnprocessableError("No allocations found for order item")

                    lot_ids = [alloc.lot_id for alloc in allocations]
                    lot_stmt = (
                        select(InventoryLot)
                        .where(
                            InventoryLot.tenant_id == tenant_id,
                            InventoryLot.id.in_(lot_ids),
                        )
                        .order_by(InventoryLot.expires_at.asc(), InventoryLot.id.asc())
                        .execution_options(populate_existing=True)
                    )
                    lots = list(await session.scalars(lot_stmt))
                    lot_by_id = {lot.id: lot for lot in lots}

                    snapshots = [
                        AllocationSnapshot(
                            allocation_id=alloc.id,
                            lot_id=alloc.lot_id,
                            lot_number=lot_by_id[alloc.lot_id].lot_number,
                            expires_at=lot_by_id[alloc.lot_id].expires_at,
                            allocated_qty=alloc.allocated_qty,
                            released_qty=alloc.released_qty,
                            lot_version=lot_by_id[alloc.lot_id].version,
                        )
                        for alloc in allocations
                    ]
                    release_plan = plan_reverse_fefo_releases(snapshots, release_qty)

                    # 배분 계산은 역순(DESC)으로 수행하되,
                    # 실제 UPDATE 순서는 (expires_at ASC, lot_id ASC)로 고정한다.
                    ordered_updates = sorted(
                        release_plan,
                        key=lambda pair: (pair[0].expires_at, pair[0].lot_id),
                    )
                    for snap, restore_qty in ordered_updates:
                        lot_cas = (
                            update(InventoryLot)
                            .where(
                                InventoryLot.tenant_id == tenant_id,
                                InventoryLot.id == snap.lot_id,
                                InventoryLot.version == snap.lot_version,
                                InventoryLot.available_qty + restore_qty
                                <= InventoryLot.initial_qty,
                            )
                            .values(
                                available_qty=InventoryLot.available_qty + restore_qty,
                                version=InventoryLot.version + 1,
                            )
                            .execution_options(synchronize_session=False)
                        )
                        lot_res = await session.execute(lot_cas)
                        if lot_res.rowcount != 1:
                            raise _CasRetrySignal()

                        alloc_cas = (
                            update(InventoryAllocation)
                            .where(
                                InventoryAllocation.tenant_id == tenant_id,
                                InventoryAllocation.id == snap.allocation_id,
                                InventoryAllocation.released_qty == snap.released_qty,
                                InventoryAllocation.released_qty + restore_qty
                                <= InventoryAllocation.allocated_qty,
                            )
                            .values(released_qty=InventoryAllocation.released_qty + restore_qty)
                            .execution_options(synchronize_session=False)
                        )
                        alloc_res = await session.execute(alloc_cas)
                        if alloc_res.rowcount != 1:
                            raise _CasRetrySignal()

                    details = [
                        LotReleaseDetail(
                            allocation_id=snap.allocation_id,
                            lot_id=snap.lot_id,
                            lot_number=snap.lot_number,
                            expires_at=snap.expires_at,
                            restored_qty=restore_qty,
                            total_released_qty=snap.released_qty + restore_qty,
                        )
                        for snap, restore_qty in release_plan
                    ]
                    await session.flush()
                    return details, attempt
            except _CasRetrySignal:
                if attempt == self.max_retries:
                    raise OptimisticLockConflictError() from None
                delay = compute_full_jitter_delay(
                    attempt,
                    base_delay=self.base_delay,
                    max_delay=self.max_delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)

        raise OptimisticLockConflictError()


def get_lock_strategy(
    strategy: LockStrategyType,
    *,
    max_retries: int = 8,
    base_delay: float = 0.01,
    max_delay: float = 0.2,
) -> InventoryLockStrategy:
    """요청 전략 문자열에 대응하는 동시성 제어 전략 인스턴스를 반환한다."""
    if strategy == "PESSIMISTIC":
        return PessimisticStrategy()
    return OptimisticStrategy(
        max_retries=max_retries,
        base_delay=base_delay,
        max_delay=max_delay,
    )
