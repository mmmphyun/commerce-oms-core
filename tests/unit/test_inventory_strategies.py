from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from oms.core.exceptions import (
    InsufficientStockError,
    OptimisticLockConflictError,
    UnprocessableError,
)
from oms.modules.inventory.lock_strategies import (
    AllocationSnapshot,
    LotSnapshot,
    OptimisticStrategy,
    PreparedAllocationItem,
    compute_full_jitter_delay,
    get_lock_strategy,
    plan_fefo_deductions,
    plan_reverse_fefo_releases,
)
from oms.modules.inventory.models import InventoryLot
from oms.modules.inventory.schemas import (
    AllocateInventoryRequest,
    AllocationItemRequest,
    CreateLotRequest,
)


def test_plan_fefo_deductions_splits_across_multiple_lots() -> None:
    lot_a = LotSnapshot(uuid4(), "LOT-001", date(2027, 1, 10), available_qty=3, version=1)
    lot_b = LotSnapshot(uuid4(), "LOT-002", date(2027, 6, 10), available_qty=50, version=1)
    lot_empty = LotSnapshot(uuid4(), "LOT-000", date(2027, 1, 5), available_qty=0, version=1)

    plan = plan_fefo_deductions([lot_empty, lot_a, lot_b], requested_qty=5)

    assert [(lot.lot_number, qty) for lot, qty in plan] == [("LOT-001", 3), ("LOT-002", 2)]


def test_plan_fefo_deductions_raises_422_when_stock_insufficient() -> None:
    lot_a = LotSnapshot(uuid4(), "LOT-001", date(2027, 1, 10), available_qty=3, version=1)
    lot_b = LotSnapshot(uuid4(), "LOT-002", date(2027, 6, 10), available_qty=1, version=1)

    with pytest.raises(InsufficientStockError) as exc_info:
        plan_fefo_deductions([lot_a, lot_b], requested_qty=5)

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "INSUFFICIENT_STOCK"


def test_plan_reverse_fefo_releases_restores_longest_expiry_first() -> None:
    low_id = UUID("00000000-0000-0000-0000-000000000001")
    high_id = UUID("00000000-0000-0000-0000-000000000002")
    alloc_early = AllocationSnapshot(uuid4(), uuid4(), "LOT-A", date(2027, 1, 10), 3, 0, 1)
    alloc_mid_low = AllocationSnapshot(uuid4(), low_id, "LOT-B1", date(2027, 6, 10), 2, 0, 1)
    alloc_mid_high = AllocationSnapshot(uuid4(), high_id, "LOT-B2", date(2027, 6, 10), 2, 0, 1)

    plan = plan_reverse_fefo_releases([alloc_early, alloc_mid_low, alloc_mid_high], release_qty=3)

    assert [(snap.lot_number, qty) for snap, qty in plan] == [
        ("LOT-B2", 2),
        ("LOT-B1", 1),
    ]


def test_plan_reverse_fefo_releases_rejects_excess_quantity() -> None:
    alloc = AllocationSnapshot(uuid4(), uuid4(), "LOT-A", date(2027, 1, 10), 5, 3, 1)

    with pytest.raises(UnprocessableError) as exc_info:
        plan_reverse_fefo_releases([alloc], release_qty=3)

    assert exc_info.value.status_code == 422


def test_compute_full_jitter_delay_respects_exponential_cap() -> None:
    observed_bounds: list[tuple[float, float]] = []

    def fake_rng(low: float, high: float) -> float:
        observed_bounds.append((low, high))
        return high

    delays = [
        compute_full_jitter_delay(attempt, base_delay=0.01, max_delay=0.05, rng=fake_rng)
        for attempt in range(5)
    ]

    assert observed_bounds == [
        (0.0, 0.01),
        (0.0, 0.02),
        (0.0, 0.04),
        (0.0, 0.05),
        (0.0, 0.05),
    ]
    assert delays == [0.01, 0.02, 0.04, 0.05, 0.05]


def test_inventory_request_schema_boundaries() -> None:
    with pytest.raises(ValidationError):
        CreateLotRequest(
            sku="SKU-LOT-A", lot_number="LOT-1", expires_at=date(2027, 1, 1), initial_qty=0
        )

    with pytest.raises(ValidationError):
        AllocateInventoryRequest(
            lock_strategy="INVALID",  # type: ignore[arg-type]
            items=[AllocationItemRequest(order_item_id=uuid4(), sku="SKU-ITEM-A", quantity=1)],
        )

    with pytest.raises(ValidationError):
        AllocateInventoryRequest(items=[])


async def test_optimistic_strategy_raises_409_after_max_retries_exhausted() -> None:
    lot = InventoryLot(
        id=uuid4(),
        tenant_id=uuid4(),
        sku="SKU-ITEM-A",
        lot_number="LOT-001",
        expires_at=date(2027, 6, 1),
        initial_qty=10,
        available_qty=10,
        version=1,
    )

    class _FakeSession:
        def __init__(self) -> None:
            self.nested_entries = 0
            self.cas_calls = 0

        @asynccontextmanager
        async def begin_nested(self):
            self.nested_entries += 1
            yield

        async def scalars(self, _stmt):
            return [lot]

        async def execute(self, _stmt):
            self.cas_calls += 1
            return SimpleNamespace(rowcount=0)

        def add(self, _obj) -> None:
            pass

        async def flush(self) -> None:
            pass

    fake_session = _FakeSession()
    strategy = get_lock_strategy("OPTIMISTIC", max_retries=8, base_delay=0.0, max_delay=0.0)
    assert isinstance(strategy, OptimisticStrategy)

    item = PreparedAllocationItem(
        header_id=uuid4(),
        order_item_id=uuid4(),
        sku="SKU-ITEM-A",
        quantity=2,
    )
    with pytest.raises(OptimisticLockConflictError) as exc_info:
        await strategy.allocate(fake_session, lot.tenant_id, [item], date(2026, 12, 17))  # type: ignore[arg-type]

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "OPTIMISTIC_LOCK_CONFLICT"
    assert fake_session.nested_entries == 9
    assert fake_session.cas_calls == 9
