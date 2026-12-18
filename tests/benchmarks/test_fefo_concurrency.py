import asyncio
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from time import perf_counter
from uuid import UUID, uuid4

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from tests.benchmarks.metrics import (
    BenchmarkRow,
    PoolOccupancyTracker,
    extract_explain_summary,
    format_markdown_table,
    percentile_ms,
)

from oms.core.config import get_settings
from oms.core.db import create_session_factory
from oms.core.exceptions import InsufficientStockError, OptimisticLockConflictError
from oms.modules.inventory.lock_strategies import (
    LotSnapshot,
    OptimisticStrategy,
    PreparedAllocationItem,
    compute_full_jitter_delay,
    get_lock_strategy,
    plan_fefo_deductions,
)
from oms.modules.inventory.models import InventoryAllocation, InventoryLot
from oms.modules.inventory.schemas import (
    AllocateInventoryRequest,
    AllocationItemRequest,
    LockStrategyType,
    LotAllocationDetail,
)
from oms.modules.inventory.service import InventoryService


class _NoSavepointOptimisticStrategy:
    """SAVEPOINT 오버헤드·커넥션 점유 비교용 외부 롤백 전용 낙관적 전략."""

    strategy_name: LockStrategyType = "OPTIMISTIC"

    async def allocate(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        items: Sequence[PreparedAllocationItem],
        as_of_date: date,
    ) -> tuple[list[LotAllocationDetail], int]:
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
                cas_res = await session.execute(cas_stmt)
                if cas_res.rowcount != 1:
                    raise OptimisticLockConflictError()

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
        return details, 0

    async def release(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        header: object,
        release_qty: int,
    ) -> tuple[list[object], int]:
        del session, tenant_id, header, release_qty
        raise NotImplementedError("Benchmark allocation-only strategy")


def _create_bench_engine(pool_size: int, max_overflow: int) -> AsyncEngine:
    settings = get_settings()
    return create_async_engine(
        settings.database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_pre_ping=True,
    )


async def _seed_tenant(session: AsyncSession, code: str) -> UUID:
    tenant_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Bench {code}"},
    )
    await session.commit()
    return tenant_id


async def _seed_lots(
    session: AsyncSession,
    tenant_id: UUID,
    specs: Sequence[tuple[str, str, date, int]],
) -> None:
    await session.execute(
        text(
            """
            INSERT INTO inventory_lots (
                id, tenant_id, sku, lot_number, expires_at,
                initial_qty, available_qty
            ) VALUES (
                :id, :tid, :sku, :lot_number, :expires_at, :qty, :qty
            )
            """
        ),
        [
            {
                "id": uuid4(),
                "tid": tenant_id,
                "sku": sku,
                "lot_number": lot_number,
                "expires_at": expires_at,
                "qty": qty,
            }
            for sku, lot_number, expires_at, qty in specs
        ],
    )
    await session.commit()


async def _seed_order_items(
    session: AsyncSession,
    tenant_id: UUID,
    skus: Sequence[str],
    *,
    quantity: int = 1,
) -> list[tuple[UUID, str]]:
    order_id = uuid4()
    total_gross = len(skus) * quantity * 10_000
    await session.execute(
        text(
            """
            INSERT INTO orders (
                id, tenant_id, channel, external_order_id, status,
                gross_amount, coupon_discount_amount, net_amount,
                raw_payload, ordered_at
            ) VALUES (
                :id, :tid, 'OWN_MALL', :ext_id, 'CREATED',
                :gross, 0, :gross, CAST(:raw_payload AS jsonb), :ordered_at
            )
            """
        ),
        {
            "id": order_id,
            "tid": tenant_id,
            "ext_id": f"BENCH-{uuid4().hex[:10]}",
            "gross": total_gross,
            "raw_payload": '{"bench":true}',
            "ordered_at": datetime.now(UTC),
        },
    )

    pairs = [(uuid4(), sku) for sku in skus]
    await session.execute(
        text(
            """
            INSERT INTO order_items (
                id, tenant_id, order_id, sku, product_name,
                quantity, unit_price, gross_amount,
                allocated_coupon_amount, net_amount
            ) VALUES (
                :id, :tid, :oid, :sku, :name,
                :qty, 10000, :gross, 0, :gross
            )
            """
        ),
        [
            {
                "id": item_id,
                "tid": tenant_id,
                "oid": order_id,
                "sku": sku,
                "name": f"상품-{sku}",
                "qty": quantity,
                "gross": quantity * 10_000,
            }
            for item_id, sku in pairs
        ],
    )
    await session.commit()
    return pairs


async def _assert_conservation(session: AsyncSession, tenant_id: UUID) -> int:
    """음수 재고 0건과 SUM(allocated - released) == SUM(initial - available)을 검증한다."""
    negative_count = await session.scalar(
        text("SELECT COUNT(*) FROM inventory_lots WHERE tenant_id = :tid AND available_qty < 0"),
        {"tid": tenant_id},
    )
    lot_summary = (
        await session.execute(
            text(
                """
                SELECT
                    COALESCE(SUM(initial_qty - available_qty), 0) AS deducted,
                    COALESCE(SUM(available_qty), 0) AS remaining
                FROM inventory_lots
                WHERE tenant_id = :tid
                """
            ),
            {"tid": tenant_id},
        )
    ).one()
    allocated = await session.scalar(
        text(
            """
            SELECT COALESCE(SUM(allocated_qty - released_qty), 0)
            FROM inventory_allocations
            WHERE tenant_id = :tid
            """
        ),
        {"tid": tenant_id},
    )
    assert negative_count == 0
    assert int(lot_summary.deducted) == int(allocated)
    return int(lot_summary.remaining)


async def _run_concurrent_load(
    *,
    scenario: str,
    strategy_label: str,
    strategy_type: LockStrategyType,
    engine: AsyncEngine,
    tenant_id: UUID,
    item_pairs: Sequence[tuple[UUID, str]],
    as_of_date: date,
    outer_rollback_retry: bool = False,
    max_retries: int = 8,
) -> BenchmarkRow:
    session_factory: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    latencies_ms: list[float] = []
    succeeded = 0
    conflict_409 = 0
    insufficient_422 = 0
    total_retries = 0

    async def _worker(order_item_id: UUID, sku: str) -> None:
        nonlocal succeeded, conflict_409, insufficient_422, total_retries
        req = AllocateInventoryRequest(
            lock_strategy=strategy_type,
            items=[AllocationItemRequest(order_item_id=order_item_id, sku=sku, quantity=1)],
        )
        t0 = perf_counter()
        if not outer_rollback_retry:
            strategy_obj = get_lock_strategy(strategy_type, max_retries=max_retries)
            try:
                async with session_factory() as session:
                    try:
                        res = await InventoryService.allocate_items(
                            session,
                            tenant_id,
                            req,
                            as_of_date=as_of_date,
                            strategy=strategy_obj,
                        )
                        await session.commit()
                        succeeded += 1
                        total_retries += res.retry_count
                    except OptimisticLockConflictError:
                        await session.rollback()
                        conflict_409 += 1
                        total_retries += max_retries
                    except InsufficientStockError:
                        await session.rollback()
                        insufficient_422 += 1
            finally:
                latencies_ms.append((perf_counter() - t0) * 1000.0)
            return

        # 방식 B: 충돌 시 세션을 닫아 커넥션을 풀에 반환한 뒤 Full Jitter 대기 후 재시도한다.
        strategy_no_sp = _NoSavepointOptimisticStrategy()
        try:
            for attempt in range(max_retries + 1):
                try:
                    async with session_factory() as session:
                        await InventoryService.allocate_items(
                            session,
                            tenant_id,
                            req,
                            as_of_date=as_of_date,
                            strategy=strategy_no_sp,  # type: ignore[arg-type]
                        )
                        await session.commit()
                        succeeded += 1
                        total_retries += attempt
                        return
                except OptimisticLockConflictError:
                    if attempt == max_retries:
                        conflict_409 += 1
                        total_retries += attempt
                        return
                    delay = compute_full_jitter_delay(attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)
                except InsufficientStockError:
                    insufficient_422 += 1
                    total_retries += attempt
                    return
        finally:
            latencies_ms.append((perf_counter() - t0) * 1000.0)

    with PoolOccupancyTracker(engine) as tracker:
        wall_start = perf_counter()
        await asyncio.gather(*(_worker(item_id, sku) for item_id, sku in item_pairs))
        elapsed = perf_counter() - wall_start

    async with session_factory() as verify_session:
        remaining = await _assert_conservation(verify_session, tenant_id)

    total_req = len(item_pairs)
    return BenchmarkRow(
        scenario=scenario,
        strategy=strategy_label,
        total_requests=total_req,
        succeeded=succeeded,
        conflict_409=conflict_409,
        insufficient_422=insufficient_422,
        remaining_qty=remaining,
        total_retries=total_retries,
        peak_pool_checked_out=tracker.peak_checked_out,
        p50_ms=percentile_ms(latencies_ms, 50),
        p95_ms=percentile_ms(latencies_ms, 95),
        p99_ms=percentile_ms(latencies_ms, 99),
        elapsed_seconds=elapsed,
        tps=total_req / elapsed if elapsed > 0 else 0.0,
    )


def _rows_to_markdown(rows: Sequence[BenchmarkRow]) -> str:
    headers = [
        "Scenario",
        "Strategy",
        "OK/Total",
        "409",
        "422",
        "RemQty",
        "Retries",
        "PeakPool",
        "p50(ms)",
        "p95(ms)",
        "p99(ms)",
        "TPS",
    ]
    formatted = [
        [
            row.scenario,
            row.strategy,
            f"{row.succeeded}/{row.total_requests}",
            str(row.conflict_409),
            str(row.insufficient_422),
            str(row.remaining_qty),
            str(row.total_retries),
            str(row.peak_pool_checked_out),
            f"{row.p50_ms:.2f}",
            f"{row.p95_ms:.2f}",
            f"{row.p99_ms:.2f}",
            f"{row.tps:.1f}",
        ]
        for row in rows
    ]
    return format_markdown_table(headers, formatted)


async def test_benchmark_hot_lot_sufficient_vs_distributed_100_concurrency(
    db_session: AsyncSession,
) -> None:
    today = datetime.now(UTC).date()
    exp_near = today + timedelta(days=10)
    results: list[BenchmarkRow] = []

    engine = _create_bench_engine(pool_size=20, max_overflow=30)
    try:
        # 1) 단일 Hot-Lot 충분 재고(100개) vs 동시 100건
        for strat_type in ("PESSIMISTIC", "OPTIMISTIC"):
            tid = await _seed_tenant(db_session, f"bench-hot100-{strat_type.lower()}")
            await _seed_lots(db_session, tid, [("SKU-HOT-100", "LOT-H1", exp_near, 100)])
            items = await _seed_order_items(db_session, tid, ["SKU-HOT-100"] * 100)
            row = await _run_concurrent_load(
                scenario="Hot-Lot(100/100)",
                strategy_label=strat_type,
                strategy_type=strat_type,
                engine=engine,
                tenant_id=tid,
                item_pairs=items,
                as_of_date=today,
            )
            results.append(row)
            if strat_type == "PESSIMISTIC":
                assert row.succeeded == 100
                assert row.conflict_409 == 0
                assert row.remaining_qty == 0
            else:
                assert row.succeeded + row.conflict_409 == 100
                assert row.succeeded >= 1

        # 2) 다중 SKU·다중 로트 분산(10 SKU x 3 로트 x 4개 = 120개) vs 동시 100건
        dist_skus = [f"SKU-DIST-{idx:02d}" for idx in range(10) for _ in range(10)]
        for strat_type in ("PESSIMISTIC", "OPTIMISTIC"):
            tid = await _seed_tenant(db_session, f"bench-dist-{strat_type.lower()}")
            lot_specs = [
                (
                    f"SKU-DIST-{sku_idx:02d}",
                    f"LOT-D{lot_idx}",
                    today + timedelta(days=5 + lot_idx * 10),
                    4,
                )
                for sku_idx in range(10)
                for lot_idx in range(3)
            ]
            await _seed_lots(db_session, tid, lot_specs)
            items = await _seed_order_items(db_session, tid, dist_skus)
            row = await _run_concurrent_load(
                scenario="Distributed(10x3)",
                strategy_label=strat_type,
                strategy_type=strat_type,
                engine=engine,
                tenant_id=tid,
                item_pairs=items,
                as_of_date=today,
            )
            results.append(row)
            if strat_type == "PESSIMISTIC":
                assert row.succeeded == 100
                assert row.conflict_409 == 0
                assert row.remaining_qty == 20
            else:
                assert row.succeeded + row.conflict_409 == 100
    finally:
        await engine.dispose()

    print("\n[BENCHMARK 1] Hot-Lot 충분 재고 vs 다중 SKU·다중 로트 분산 (동시 100건)")
    print(_rows_to_markdown(results))


async def test_benchmark_hot_lot_flash_sale_underselling_50_of_100(
    db_session: AsyncSession,
) -> None:
    today = datetime.now(UTC).date()
    exp_near = today + timedelta(days=7)
    results: list[BenchmarkRow] = []

    engine = _create_bench_engine(pool_size=20, max_overflow=30)
    try:
        for strat_type in ("PESSIMISTIC", "OPTIMISTIC"):
            tid = await _seed_tenant(db_session, f"bench-flash50-{strat_type.lower()}")
            await _seed_lots(db_session, tid, [("SKU-FLASH-50", "LOT-F1", exp_near, 50)])
            items = await _seed_order_items(db_session, tid, ["SKU-FLASH-50"] * 100)
            row = await _run_concurrent_load(
                scenario="FlashSale(50/100)",
                strategy_label=strat_type,
                strategy_type=strat_type,
                engine=engine,
                tenant_id=tid,
                item_pairs=items,
                as_of_date=today,
            )
            results.append(row)
            if strat_type == "PESSIMISTIC":
                assert row.succeeded == 50
                assert row.insufficient_422 == 50
                assert row.conflict_409 == 0
                assert row.remaining_qty == 0
            else:
                assert row.succeeded <= 50
                assert row.remaining_qty == 50 - row.succeeded
                assert row.succeeded + row.conflict_409 + row.insufficient_422 == 100
    finally:
        await engine.dispose()

    print("\n[BENCHMARK 2] 선착순 품절 시나리오 (재고 50개 vs 동시 100건, Under-selling 실증)")
    print(_rows_to_markdown(results))


async def test_benchmark_fefo_partial_index_explain_analyze_buffers(
    db_session: AsyncSession,
) -> None:
    today = datetime.now(UTC).date()
    tid = await _seed_tenant(db_session, "bench-partial-idx")

    # 소진된 로트 5,000행(모두 미래 만료일)을 적재해 일반 인덱스 대비 부분 인덱스 효과를 극대화한다.
    await db_session.execute(
        text(
            """
            INSERT INTO inventory_lots (
                id, tenant_id, sku, lot_number, expires_at,
                initial_qty, available_qty, version
            )
            SELECT
                gen_random_uuid(),
                :tid,
                'SKU-IDX-BENCH',
                'LOT-EMPTY-' || gs,
                CAST(:base_date AS date) + ((gs % 30) + 1),
                10,
                0,
                1
            FROM generate_series(1, 5000) AS gs
            """
        ),
        {"tid": tid, "base_date": today},
    )
    active_specs = [
        ("SKU-IDX-BENCH", f"LOT-ACT-{i:02d}", today + timedelta(days=31 + i), 10) for i in range(20)
    ]
    await _seed_lots(db_session, tid, active_specs)
    await db_session.execute(text("ANALYZE inventory_lots"))
    await db_session.commit()

    explain_sql = f"""
        EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
        SELECT id, lot_number, expires_at, available_qty, version
        FROM inventory_lots
        WHERE tenant_id = '{tid}'::uuid
          AND sku = 'SKU-IDX-BENCH'
          AND expires_at > DATE '{today.isoformat()}'
          AND available_qty > 0
        ORDER BY expires_at ASC, id ASC
        FOR UPDATE
    """

    raw_idx_plan = await db_session.scalar(text(explain_sql))
    idx_summary = extract_explain_summary(raw_idx_plan)
    await db_session.rollback()

    await db_session.execute(text("SET LOCAL enable_indexscan = off"))
    await db_session.execute(text("SET LOCAL enable_bitmapscan = off"))
    await db_session.execute(text("SET LOCAL enable_indexonlyscan = off"))
    raw_seq_plan = await db_session.scalar(text(explain_sql))
    seq_summary = extract_explain_summary(raw_seq_plan)
    await db_session.rollback()

    assert "idx_inventory_lots_fefo" in idx_summary.index_names
    assert idx_summary.total_blocks < seq_summary.total_blocks

    table = format_markdown_table(
        ["Scan Mode", "Nodes", "Index", "Hit Blocks", "Read Blocks", "Total Blocks", "Exec(ms)"],
        [
            [
                "Partial Index",
                " -> ".join(idx_summary.node_types),
                ", ".join(idx_summary.index_names) or "-",
                str(idx_summary.shared_hit_blocks),
                str(idx_summary.shared_read_blocks),
                str(idx_summary.total_blocks),
                f"{idx_summary.execution_time_ms:.3f}",
            ],
            [
                "Forced Seq Scan",
                " -> ".join(seq_summary.node_types),
                "-",
                str(seq_summary.shared_hit_blocks),
                str(seq_summary.shared_read_blocks),
                str(seq_summary.total_blocks),
                f"{seq_summary.execution_time_ms:.3f}",
            ],
        ],
    )
    print("\n[BENCHMARK 3] 부분 인덱스 idx_inventory_lots_fefo EXPLAIN (ANALYZE, BUFFERS) 실측")
    print(table)


async def test_benchmark_connection_pool_sizing_20_vs_50_vs_80(
    db_session: AsyncSession,
) -> None:
    today = datetime.now(UTC).date()
    exp_near = today + timedelta(days=14)
    rows: list[BenchmarkRow] = []

    for pool_size, max_overflow in ((10, 10), (20, 30), (40, 40)):
        max_cap = pool_size + max_overflow
        tid = await _seed_tenant(db_session, f"bench-pool-{max_cap}")
        await _seed_lots(db_session, tid, [("SKU-POOL", "LOT-P1", exp_near, 100)])
        items = await _seed_order_items(db_session, tid, ["SKU-POOL"] * 100)

        engine = _create_bench_engine(pool_size=pool_size, max_overflow=max_overflow)
        try:
            row = await _run_concurrent_load(
                scenario=f"Pool({pool_size}+{max_overflow}={max_cap})",
                strategy_label="PESSIMISTIC",
                strategy_type="PESSIMISTIC",
                engine=engine,
                tenant_id=tid,
                item_pairs=items,
                as_of_date=today,
            )
            assert row.succeeded == 100
            assert row.peak_pool_checked_out <= max_cap
            rows.append(row)
        finally:
            await engine.dispose()

    print("\n[BENCHMARK 4] 커넥션 풀 상한(20 vs 50 vs 80)별 동시 100건 PESSIMISTIC 실측")
    print(_rows_to_markdown(rows))


async def test_benchmark_savepoint_vs_outer_rollback_retry(
    db_session: AsyncSession,
) -> None:
    today = datetime.now(UTC).date()
    exp_near = today + timedelta(days=20)

    # Part A: 무충돌 순차 50건 정상 경로 오버헤드 비교 (SAVEPOINT 포함 vs 미포함)
    normal_rows: list[list[str]] = []
    engine_seq = _create_bench_engine(pool_size=5, max_overflow=5)
    try:
        seq_factory = create_session_factory(engine_seq)
        for label, use_savepoint in (("SAVEPOINT(begin_nested)", True), ("No-SAVEPOINT", False)):
            tid = await _seed_tenant(db_session, f"bench-sp-seq-{int(use_savepoint)}")
            await _seed_lots(db_session, tid, [("SKU-SP-SEQ", "LOT-S1", exp_near, 50)])
            items = await _seed_order_items(db_session, tid, ["SKU-SP-SEQ"] * 50)
            strat = (
                OptimisticStrategy(max_retries=8, base_delay=0.0, max_delay=0.0)
                if use_savepoint
                else _NoSavepointOptimisticStrategy()
            )
            latencies_ms: list[float] = []
            for item_id, sku in items:
                req = AllocateInventoryRequest(
                    lock_strategy="OPTIMISTIC",
                    items=[AllocationItemRequest(order_item_id=item_id, sku=sku, quantity=1)],
                )
                t0 = perf_counter()
                async with seq_factory() as session:
                    await InventoryService.allocate_items(
                        session,
                        tid,
                        req,
                        as_of_date=today,
                        strategy=strat,  # type: ignore[arg-type]
                    )
                    await session.commit()
                latencies_ms.append((perf_counter() - t0) * 1000.0)

            async with seq_factory() as verify_session:
                rem = await _assert_conservation(verify_session, tid)
                assert rem == 0
            total_ms = sum(latencies_ms)
            normal_rows.append(
                [
                    label,
                    "50",
                    f"{total_ms:.2f}",
                    f"{percentile_ms(latencies_ms, 50):.3f}",
                    f"{percentile_ms(latencies_ms, 95):.3f}",
                    f"{total_ms / 50.0:.3f}",
                ]
            )
    finally:
        await engine_seq.dispose()

    print("\n[BENCHMARK 5-A] 무충돌 순차 50건 정상 경로 SAVEPOINT 오버헤드 비교")
    print(
        format_markdown_table(
            ["Mode", "Count", "Total(ms)", "p50(ms)", "p95(ms)", "Avg(ms/req)"],
            normal_rows,
        )
    )

    # Part B: 고경합 동시 100건(Hot-Lot 100개) - SAVEPOINT 점유 vs 외부 롤백 반환
    contended_rows: list[BenchmarkRow] = []
    for pool_size, max_overflow in ((10, 10), (20, 30)):
        max_cap = pool_size + max_overflow
        for label, outer_retry in (
            ("SAVEPOINT-Retry", False),
            ("OuterRollback-Retry", True),
        ):
            tid = await _seed_tenant(db_session, f"bench-sp-{max_cap}-{int(outer_retry)}")
            await _seed_lots(db_session, tid, [("SKU-SP-CONC", "LOT-SC1", exp_near, 100)])
            items = await _seed_order_items(db_session, tid, ["SKU-SP-CONC"] * 100)

            engine = _create_bench_engine(pool_size=pool_size, max_overflow=max_overflow)
            try:
                row = await _run_concurrent_load(
                    scenario=f"Pool={max_cap}",
                    strategy_label=label,
                    strategy_type="OPTIMISTIC",
                    engine=engine,
                    tenant_id=tid,
                    item_pairs=items,
                    as_of_date=today,
                    outer_rollback_retry=outer_retry,
                )
                assert row.succeeded + row.conflict_409 == 100
                contended_rows.append(row)
            finally:
                await engine.dispose()

    print("\n[BENCHMARK 5-B] 고경합 동시 100건 SAVEPOINT 점유 vs 외부 롤백 커넥션 반환 비교")
    print(_rows_to_markdown(contended_rows))
