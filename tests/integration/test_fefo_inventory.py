import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from oms.core.config import get_settings
from oms.core.db import create_session_factory
from oms.core.exceptions import OptimisticLockConflictError
from oms.main import create_app
from oms.modules.inventory.lock_strategies import OptimisticStrategy
from oms.modules.inventory.schemas import (
    AllocateInventoryRequest,
    AllocationItemRequest,
    ReleaseInventoryRequest,
)
from oms.modules.inventory.service import InventoryService


@pytest.fixture
async def api_client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """실제 PostgreSQL에 연결된 FastAPI lifespan 컨텍스트와 AsyncClient를 제공한다."""
    del db_session  # TRUNCATE 격리 픽스처 선행 보장
    app = create_app(get_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _seed_tenant(session: AsyncSession, code: str) -> UUID:
    tenant_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Tenant {code}"},
    )
    await session.commit()
    return tenant_id


async def _seed_order_items(
    session: AsyncSession,
    tenant_id: UUID,
    skus: list[str],
    *,
    quantity: int = 5,
    external_order_id: str | None = None,
) -> list[UUID]:
    order_id = uuid4()
    ext_id = external_order_id or f"ORD-{uuid4().hex[:10]}"
    total_gross = len(skus) * quantity * 10000
    await session.execute(
        text(
            """
            INSERT INTO orders (
                id, tenant_id, channel, external_order_id, status,
                gross_amount, coupon_discount_amount, net_amount,
                raw_payload, ordered_at
            ) VALUES (
                :id, :tenant_id, 'OWN_MALL', :ext_id, 'CREATED',
                :gross, 0, :gross, CAST('{"source":"test"}' AS jsonb), :ordered_at
            )
            """
        ),
        {
            "id": order_id,
            "tenant_id": tenant_id,
            "ext_id": ext_id,
            "gross": total_gross,
            "ordered_at": datetime.now(UTC),
        },
    )

    item_ids: list[UUID] = []
    for idx, sku in enumerate(skus):
        item_id = uuid4()
        item_gross = quantity * 10000
        await session.execute(
            text(
                """
                INSERT INTO order_items (
                    id, tenant_id, order_id, sku, product_name,
                    quantity, unit_price, gross_amount,
                    allocated_coupon_amount, net_amount
                ) VALUES (
                    :id, :tenant_id, :order_id, :sku, :name,
                    :qty, 10000, :gross, 0, :gross
                )
                """
            ),
            {
                "id": item_id,
                "tenant_id": tenant_id,
                "order_id": order_id,
                "sku": sku,
                "name": f"상품-{idx}",
                "qty": quantity,
                "gross": item_gross,
            },
        )
        item_ids.append(item_id)

    await session.commit()
    return item_ids


async def _seed_lot_raw(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    sku: str,
    lot_number: str,
    expires_at: date,
    initial_qty: int,
    available_qty: int,
) -> UUID:
    lot_id = uuid4()
    await session.execute(
        text(
            """
            INSERT INTO inventory_lots (
                id, tenant_id, sku, lot_number, expires_at,
                initial_qty, available_qty
            ) VALUES (
                :id, :tenant_id, :sku, :lot_number, :expires_at,
                :initial_qty, :available_qty
            )
            """
        ),
        {
            "id": lot_id,
            "tenant_id": tenant_id,
            "sku": sku,
            "lot_number": lot_number,
            "expires_at": expires_at,
            "initial_qty": initial_qty,
            "available_qty": available_qty,
        },
    )
    await session.commit()
    return lot_id


async def _assert_stock_conservation(session: AsyncSession, tenant_id: UUID, sku: str) -> None:
    """재고 보존 등식(SUM(allocated - released) == SUM(initial - available))을 검증한다."""
    lot_diff = await session.scalar(
        text(
            """
            SELECT COALESCE(SUM(initial_qty - available_qty), 0)
            FROM inventory_lots
            WHERE tenant_id = :tid AND sku = :sku
            """
        ),
        {"tid": tenant_id, "sku": sku},
    )
    alloc_diff = await session.scalar(
        text(
            """
            SELECT COALESCE(SUM(ia.allocated_qty - ia.released_qty), 0)
            FROM inventory_allocations ia
            JOIN inventory_lots il
              ON il.tenant_id = ia.tenant_id AND il.id = ia.lot_id
            WHERE ia.tenant_id = :tid AND il.sku = :sku
            """
        ),
        {"tid": tenant_id, "sku": sku},
    )
    negative_count = await session.scalar(
        text(
            """
            SELECT COUNT(*)
            FROM inventory_lots
            WHERE tenant_id = :tid AND sku = :sku AND available_qty < 0
            """
        ),
        {"tid": tenant_id, "sku": sku},
    )
    assert negative_count == 0
    assert lot_diff == alloc_diff


async def test_lot_creation_validation_and_fefo_listing(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "inv-lots")
    headers = {"X-Tenant-Id": str(tenant_id)}
    today = datetime.now(UTC).date()

    res_late = await api_client.post(
        "/api/v1/inventory/lots",
        headers=headers,
        json={
            "sku": "SKU-LOT-A",
            "lot_number": "LOT-LATE",
            "expires_at": (today + timedelta(days=30)).isoformat(),
            "initial_qty": 20,
        },
    )
    assert res_late.status_code == 201

    res_early = await api_client.post(
        "/api/v1/inventory/lots",
        headers=headers,
        json={
            "sku": "SKU-LOT-A",
            "lot_number": "LOT-EARLY",
            "expires_at": (today + timedelta(days=10)).isoformat(),
            "initial_qty": 5,
        },
    )
    assert res_early.status_code == 201

    # 동일 (tenant_id, sku, lot_number) 중복 입고 -> 409
    res_dup = await api_client.post(
        "/api/v1/inventory/lots",
        headers=headers,
        json={
            "sku": "SKU-LOT-A",
            "lot_number": "LOT-EARLY",
            "expires_at": (today + timedelta(days=15)).isoformat(),
            "initial_qty": 5,
        },
    )
    assert res_dup.status_code == 409

    # 오늘 또는 과거 만료일 입고 -> 422
    res_expired = await api_client.post(
        "/api/v1/inventory/lots",
        headers=headers,
        json={
            "sku": "SKU-LOT-A",
            "lot_number": "LOT-EXPIRED",
            "expires_at": today.isoformat(),
            "initial_qty": 5,
        },
    )
    assert res_expired.status_code == 422

    # 만료·소진 로트를 DB에 추가해 기본 조회 필터링 검증
    await _seed_lot_raw(
        db_session,
        tenant_id,
        sku="SKU-LOT-A",
        lot_number="LOT-PAST",
        expires_at=today - timedelta(days=1),
        initial_qty=10,
        available_qty=10,
    )
    await _seed_lot_raw(
        db_session,
        tenant_id,
        sku="SKU-LOT-A",
        lot_number="LOT-EMPTY",
        expires_at=today + timedelta(days=5),
        initial_qty=10,
        available_qty=0,
    )

    list_res = await api_client.get(
        "/api/v1/inventory/lots",
        headers=headers,
        params={"sku": "SKU-LOT-A"},
    )
    assert list_res.status_code == 200
    assert [lot["lot_number"] for lot in list_res.json()] == ["LOT-EARLY", "LOT-LATE"]

    all_res = await api_client.get(
        "/api/v1/inventory/lots",
        headers=headers,
        params={"sku": "SKU-LOT-A", "include_expired": "true", "include_empty": "true"},
    )
    assert all_res.status_code == 200
    assert [lot["lot_number"] for lot in all_res.json()] == [
        "LOT-PAST",
        "LOT-EMPTY",
        "LOT-EARLY",
        "LOT-LATE",
    ]


async def test_fefo_multi_lot_split_and_reverse_partial_release_with_expired_lot(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "inv-fefo-split")
    headers = {"X-Tenant-Id": str(tenant_id)}
    today = datetime.now(UTC).date()
    exp_a = today + timedelta(days=5)
    exp_b = today + timedelta(days=40)

    # 이미 만료된 로트 X(10개)는 출고 대상에서 제외되어야 한다.
    lot_x_id = await _seed_lot_raw(
        db_session,
        tenant_id,
        sku="SKU-ITEM-A",
        lot_number="LOT-EXPIRED-X",
        expires_at=today - timedelta(days=1),
        initial_qty=10,
        available_qty=10,
    )
    lot_a = (
        await api_client.post(
            "/api/v1/inventory/lots",
            headers=headers,
            json={
                "sku": "SKU-ITEM-A",
                "lot_number": "LOT-A",
                "expires_at": exp_a.isoformat(),
                "initial_qty": 3,
            },
        )
    ).json()
    lot_b = (
        await api_client.post(
            "/api/v1/inventory/lots",
            headers=headers,
            json={
                "sku": "SKU-ITEM-A",
                "lot_number": "LOT-B",
                "expires_at": exp_b.isoformat(),
                "initial_qty": 50,
            },
        )
    ).json()

    item_1, item_2 = await _seed_order_items(
        db_session,
        tenant_id,
        ["SKU-ITEM-A", "SKU-ITEM-A"],
        quantity=5,
    )

    alloc_res = await api_client.post(
        "/api/v1/inventory/allocations",
        headers=headers,
        json={
            "lock_strategy": "PESSIMISTIC",
            "items": [{"order_item_id": str(item_1), "sku": "SKU-ITEM-A", "quantity": 5}],
        },
    )
    assert alloc_res.status_code == 201
    alloc_body = alloc_res.json()
    assert alloc_body["retry_count"] == 0
    assert [(a["lot_number"], a["allocated_qty"]) for a in alloc_body["allocations"]] == [
        ("LOT-A", 3),
        ("LOT-B", 2),
    ]

    # 만료 로트 X는 차감되지 않음
    lot_x_qty = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": lot_x_id},
    )
    assert lot_x_qty == 10

    # 2개 부분 취소 -> 역순 복원으로 LOT-B(50)부터 복원되고 LOT-A(0)는 유지된다.
    rel_res = await api_client.post(
        "/api/v1/inventory/releases",
        headers=headers,
        json={
            "order_item_id": str(item_1),
            "release_qty": 2,
            "lock_strategy": "PESSIMISTIC",
        },
    )
    assert rel_res.status_code == 200
    assert [(r["lot_number"], r["restored_qty"]) for r in rel_res.json()["releases"]] == [
        ("LOT-B", 2)
    ]

    qty_a_after_rel1 = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": UUID(lot_a["id"])},
    )
    qty_b_after_rel1 = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": UUID(lot_b["id"])},
    )
    assert qty_a_after_rel1 == 0
    assert qty_b_after_rel1 == 50

    # LOT-A가 만료된 시점에 남은 3개 취소 -> 보존 등식 유지를 위해 LOT-A 잔량은 3으로 복원된다.
    after_exp_a = exp_a + timedelta(days=1)
    rel_res_2 = await InventoryService.release_allocation(
        db_session,
        tenant_id,
        ReleaseInventoryRequest(
            order_item_id=item_1,
            release_qty=3,
            lock_strategy="OPTIMISTIC",
        ),
    )
    await db_session.commit()
    assert [(r.lot_number, r.restored_qty) for r in rel_res_2.releases] == [("LOT-A", 3)]
    await _assert_stock_conservation(db_session, tenant_id, "SKU-ITEM-A")

    # 이후 신규 품목 할당 시 이미 만료된 LOT-A를 건너뛰고 LOT-B에서만 차감한다.
    alloc_2 = await InventoryService.allocate_items(
        db_session,
        tenant_id,
        AllocateInventoryRequest(
            lock_strategy="PESSIMISTIC",
            items=[AllocationItemRequest(order_item_id=item_2, sku="SKU-ITEM-A", quantity=5)],
        ),
        as_of_date=after_exp_a,
    )
    await db_session.commit()
    assert [(a.lot_number, a.allocated_qty) for a in alloc_2.allocations] == [("LOT-B", 5)]
    await _assert_stock_conservation(db_session, tenant_id, "SKU-ITEM-A")


async def test_double_allocation_blocked_by_ddl_and_cross_tenant_fk(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    tenant_a = await _seed_tenant(db_session, "inv-dup-a")
    tenant_b = await _seed_tenant(db_session, "inv-dup-b")
    headers_a = {"X-Tenant-Id": str(tenant_a)}
    headers_b = {"X-Tenant-Id": str(tenant_b)}
    today = datetime.now(UTC).date()

    for lot_num, days, qty in [("LOT-1", 10, 5), ("LOT-2", 20, 10)]:
        res = await api_client.post(
            "/api/v1/inventory/lots",
            headers=headers_a,
            json={
                "sku": "SKU-DUP-A",
                "lot_number": lot_num,
                "expires_at": (today + timedelta(days=days)).isoformat(),
                "initial_qty": qty,
            },
        )
        assert res.status_code == 201

    [item_a] = await _seed_order_items(db_session, tenant_a, ["SKU-DUP-A"], quantity=5)
    payload = {
        "lock_strategy": "PESSIMISTIC",
        "items": [{"order_item_id": str(item_a), "sku": "SKU-DUP-A", "quantity": 5}],
    }

    res_1, res_2 = await asyncio.gather(
        api_client.post("/api/v1/inventory/allocations", headers=headers_a, json=payload),
        api_client.post("/api/v1/inventory/allocations", headers=headers_a, json=payload),
    )
    assert sorted([res_1.status_code, res_2.status_code]) == [201, 409]

    # 순차 중복 요청도 409로 차단되며, 총 차감량은 5개를 넘지 않는다.
    res_3 = await api_client.post("/api/v1/inventory/allocations", headers=headers_a, json=payload)
    assert res_3.status_code == 409
    await _assert_stock_conservation(db_session, tenant_a, "SKU-DUP-A")
    allocated_sum = await db_session.scalar(
        text(
            "SELECT COALESCE(SUM(allocated_qty), 0) "
            "FROM inventory_allocations WHERE order_item_id = :oid"
        ),
        {"oid": item_a},
    )
    assert allocated_sum == 5

    # 타 테넌트가 tenant_a의 order_item_id 할당 시도 -> 복합 FK 위반 -> 404
    await api_client.post(
        "/api/v1/inventory/lots",
        headers=headers_b,
        json={
            "sku": "SKU-DUP-A",
            "lot_number": "LOT-B-1",
            "expires_at": (today + timedelta(days=10)).isoformat(),
            "initial_qty": 10,
        },
    )
    cross_res = await api_client.post(
        "/api/v1/inventory/allocations",
        headers=headers_b,
        json=payload,
    )
    assert cross_res.status_code == 404


async def test_pessimistic_hot_lot_concurrency_and_cross_sku_no_deadlock(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "inv-pess-conc")
    headers = {"X-Tenant-Id": str(tenant_id)}
    today = datetime.now(UTC).date()

    await api_client.post(
        "/api/v1/inventory/lots",
        headers=headers,
        json={
            "sku": "SKU-HOT",
            "lot_number": "LOT-HOT-1",
            "expires_at": (today + timedelta(days=15)).isoformat(),
            "initial_qty": 12,
        },
    )
    hot_items = await _seed_order_items(
        db_session,
        tenant_id,
        ["SKU-HOT"] * 20,
        quantity=1,
    )
    hot_responses = await asyncio.gather(
        *[
            api_client.post(
                "/api/v1/inventory/allocations",
                headers=headers,
                json={
                    "lock_strategy": "PESSIMISTIC",
                    "items": [{"order_item_id": str(oid), "sku": "SKU-HOT", "quantity": 1}],
                },
            )
            for oid in hot_items
        ]
    )
    status_codes = [res.status_code for res in hot_responses]
    assert status_codes.count(201) == 12
    assert status_codes.count(422) == 8
    for res in hot_responses:
        if res.status_code == 422:
            assert res.json()["code"] == "INSUFFICIENT_STOCK"

    await _assert_stock_conservation(db_session, tenant_id, "SKU-HOT")

    # 교차 SKU([A, B] vs [B, A]) 동시 10쌍 -> 데드락 0건, 전원 201
    for sku in ("SKU-CROSS-A", "SKU-CROSS-B"):
        await api_client.post(
            "/api/v1/inventory/lots",
            headers=headers,
            json={
                "sku": sku,
                "lot_number": f"LOT-{sku}",
                "expires_at": (today + timedelta(days=20)).isoformat(),
                "initial_qty": 30,
            },
        )

    cross_requests: list[list[dict[str, object]]] = []
    for idx in range(10):
        item_a, item_b = await _seed_order_items(
            db_session,
            tenant_id,
            ["SKU-CROSS-A", "SKU-CROSS-B"],
            quantity=1,
        )
        pair = [
            {"order_item_id": str(item_a), "sku": "SKU-CROSS-A", "quantity": 1},
            {"order_item_id": str(item_b), "sku": "SKU-CROSS-B", "quantity": 1},
        ]
        if idx % 2 == 1:
            pair.reverse()
        cross_requests.append(pair)

    cross_responses = await asyncio.gather(
        *[
            api_client.post(
                "/api/v1/inventory/allocations",
                headers=headers,
                json={"lock_strategy": "PESSIMISTIC", "items": items},
            )
            for items in cross_requests
        ]
    )
    assert all(res.status_code == 201 for res in cross_responses)
    await _assert_stock_conservation(db_session, tenant_id, "SKU-CROSS-A")
    await _assert_stock_conservation(db_session, tenant_id, "SKU-CROSS-B")


async def test_optimistic_cas_concurrency_and_savepoint_rollback(
    api_client: AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
) -> None:
    tenant_id = await _seed_tenant(db_session, "inv-opt-conc")
    headers = {"X-Tenant-Id": str(tenant_id)}
    today = datetime.now(UTC).date()

    for lot_num, days, qty in [("LOT-O1", 5, 4), ("LOT-O2", 15, 6), ("LOT-O3", 30, 10)]:
        res = await api_client.post(
            "/api/v1/inventory/lots",
            headers=headers,
            json={
                "sku": "SKU-OPT",
                "lot_number": lot_num,
                "expires_at": (today + timedelta(days=days)).isoformat(),
                "initial_qty": qty,
            },
        )
        assert res.status_code == 201

    item_ids = await _seed_order_items(
        db_session,
        tenant_id,
        ["SKU-OPT"] * 15,
        quantity=2,
    )
    responses = await asyncio.gather(
        *[
            api_client.post(
                "/api/v1/inventory/allocations",
                headers=headers,
                json={
                    "lock_strategy": "OPTIMISTIC",
                    "items": [{"order_item_id": str(oid), "sku": "SKU-OPT", "quantity": 2}],
                },
            )
            for oid in item_ids
        ]
    )

    for res in responses:
        if res.status_code == 201:
            assert res.json()["lock_strategy"] == "OPTIMISTIC"
            assert res.json()["retry_count"] >= 0
        elif res.status_code == 422:
            assert res.json()["code"] == "INSUFFICIENT_STOCK"
        elif res.status_code == 409:
            assert res.json()["code"] == "OPTIMISTIC_LOCK_CONFLICT"
        else:
            pytest.fail(f"Unexpected status {res.status_code}: {res.text}")

    assert sum(1 for res in responses if res.status_code == 201) >= 1
    await _assert_stock_conservation(db_session, tenant_id, "SKU-OPT")

    # 결정론적 SAVEPOINT 롤백 검증:
    # 로트 1(1개) 차감 직후, 외부 세션이 로트 2(1개)의 version을 선점 변경해 2번째 CAS가 실패할 때
    # SAVEPOINT가 로트 1 차감을 원복하고 max_retries=0에서 409를 반환하는지 검증한다.
    rb_tenant = await _seed_tenant(db_session, "inv-opt-rb")
    lot1_id = await _seed_lot_raw(
        db_session,
        rb_tenant,
        sku="SKU-RB",
        lot_number="LOT-RB-1",
        expires_at=today + timedelta(days=5),
        initial_qty=1,
        available_qty=1,
    )
    lot2_id = await _seed_lot_raw(
        db_session,
        rb_tenant,
        sku="SKU-RB",
        lot_number="LOT-RB-2",
        expires_at=today + timedelta(days=15),
        initial_qty=5,
        available_qty=5,
    )
    [rb_item] = await _seed_order_items(db_session, rb_tenant, ["SKU-RB"], quantity=2)

    # 별도 엔진으로 외부 커넥션의 로트2 선점 업데이트를 수행해 현재 세션 트랜잭션과 분리한다.
    other_engine = create_async_engine(get_settings().database_url)
    try:
        session_factory = create_session_factory(db_engine)
        other_factory = create_session_factory(other_engine)

        async with session_factory() as s1:
            original_execute = s1.execute
            cas_seen = 0

            async def _interleaving_execute(stmt, *args, **kwargs):
                nonlocal cas_seen
                is_lot_update = getattr(stmt, "is_update", False)
                if is_lot_update:
                    cas_seen += 1
                    if cas_seen == 2:
                        # 1번 로트 CAS 성공 후 2번 로트 CAS 직전 외부 트랜잭션이 version을 +1 한다.
                        async with other_factory() as s2:
                            await s2.execute(
                                text(
                                    "UPDATE inventory_lots "
                                    "SET version = version + 1 WHERE id = :lid"
                                ),
                                {"lid": lot2_id},
                            )
                            await s2.commit()
                return await original_execute(stmt, *args, **kwargs)

            s1.execute = _interleaving_execute  # type: ignore[method-assign]
            with pytest.raises(OptimisticLockConflictError):
                await InventoryService.allocate_items(
                    s1,
                    rb_tenant,
                    AllocateInventoryRequest(
                        lock_strategy="OPTIMISTIC",
                        items=[
                            AllocationItemRequest(order_item_id=rb_item, sku="SKU-RB", quantity=2)
                        ],
                    ),
                    as_of_date=today,
                    strategy=OptimisticStrategy(max_retries=0, base_delay=0.0, max_delay=0.0),
                )
            await s1.rollback()
    finally:
        await other_engine.dispose()

    lot1_qty = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": lot1_id},
    )
    header_count = await db_session.scalar(
        text("SELECT COUNT(*) FROM inventory_allocation_headers WHERE tenant_id = :tid"),
        {"tid": rb_tenant},
    )
    assert lot1_qty == 1
    assert header_count == 0


async def test_concurrent_partial_release_serialization(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "inv-rel-conc")
    headers = {"X-Tenant-Id": str(tenant_id)}
    today = datetime.now(UTC).date()

    await api_client.post(
        "/api/v1/inventory/lots",
        headers=headers,
        json={
            "sku": "SKU-REL",
            "lot_number": "LOT-REL-1",
            "expires_at": (today + timedelta(days=20)).isoformat(),
            "initial_qty": 5,
        },
    )
    [item_id] = await _seed_order_items(db_session, tenant_id, ["SKU-REL"], quantity=5)
    alloc_res = await api_client.post(
        "/api/v1/inventory/allocations",
        headers=headers,
        json={
            "lock_strategy": "PESSIMISTIC",
            "items": [{"order_item_id": str(item_id), "sku": "SKU-REL", "quantity": 5}],
        },
    )
    assert alloc_res.status_code == 201

    rel_payload = {
        "order_item_id": str(item_id),
        "release_qty": 3,
        "lock_strategy": "PESSIMISTIC",
    }
    res_a, res_b = await asyncio.gather(
        api_client.post("/api/v1/inventory/releases", headers=headers, json=rel_payload),
        api_client.post("/api/v1/inventory/releases", headers=headers, json=rel_payload),
    )
    assert sorted([res_a.status_code, res_b.status_code]) == [200, 422]

    lot_qty = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE tenant_id = :tid AND sku = 'SKU-REL'"),
        {"tid": tenant_id},
    )
    assert lot_qty == 3
    await _assert_stock_conservation(db_session, tenant_id, "SKU-REL")
