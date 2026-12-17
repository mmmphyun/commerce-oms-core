from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.config import get_settings
from oms.main import create_app
from oms.modules.payments.pg_client import AsyncMockPgClient


@pytest.fixture
async def payment_harness(
    db_session: AsyncSession,
) -> AsyncIterator[tuple[AsyncClient, AsyncMockPgClient]]:
    """AsyncMockPgClient를 주입한 FastAPI 앱 클라이언트와 Mock PG를 제공한다."""
    del db_session
    mock_pg = AsyncMockPgClient()
    app = create_app(get_settings(), pg_client=mock_pg)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, mock_pg


async def _seed_tenant(session: AsyncSession, code: str) -> UUID:
    tenant_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Tenant {code}"},
    )
    await session.commit()
    return tenant_id


async def _seed_order(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    items: list[tuple[str, int, int, int]],
    coupon_discount_amount: int,
    external_order_id: str | None = None,
) -> tuple[UUID, list[UUID]]:
    """주문과 품목(sku, qty, unit_price, allocated_coupon)을 시딩한다."""
    order_id = uuid4()
    ext_id = external_order_id or f"ORD-{uuid4().hex[:10]}"
    total_gross = sum(qty * price for _, qty, price, _ in items)
    total_net = total_gross - coupon_discount_amount

    await session.execute(
        text(
            """
            INSERT INTO orders (
                id, tenant_id, channel, external_order_id, status,
                gross_amount, coupon_discount_amount, net_amount,
                raw_payload, ordered_at
            ) VALUES (
                :id, :tenant_id, 'OWN_MALL', :ext_id, 'CREATED',
                :gross, :coupon, :net, CAST('{"source":"test"}' AS jsonb), :ordered_at
            )
            """
        ),
        {
            "id": order_id,
            "tenant_id": tenant_id,
            "ext_id": ext_id,
            "gross": total_gross,
            "coupon": coupon_discount_amount,
            "net": total_net,
            "ordered_at": datetime.now(UTC),
        },
    )

    item_ids: list[UUID] = []
    for idx, (sku, qty, unit_price, alloc_coupon) in enumerate(items):
        item_id = uuid4()
        gross = qty * unit_price
        net = gross - alloc_coupon
        await session.execute(
            text(
                """
                INSERT INTO order_items (
                    id, tenant_id, order_id, sku, product_name,
                    quantity, unit_price, gross_amount,
                    allocated_coupon_amount, net_amount
                ) VALUES (
                    :id, :tenant_id, :order_id, :sku, :name,
                    :qty, :unit_price, :gross, :alloc_coupon, :net
                )
                """
            ),
            {
                "id": item_id,
                "tenant_id": tenant_id,
                "order_id": order_id,
                "sku": sku,
                "name": f"상품-{idx}",
                "qty": qty,
                "unit_price": unit_price,
                "gross": gross,
                "alloc_coupon": alloc_coupon,
                "net": net,
            },
        )
        item_ids.append(item_id)

    await session.commit()
    return order_id, item_ids


async def _seed_lot(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    sku: str,
    lot_number: str,
    days_ahead: int,
    qty: int,
) -> UUID:
    lot_id = uuid4()
    expires_at = datetime.now(UTC).date() + timedelta(days=days_ahead)
    await session.execute(
        text(
            """
            INSERT INTO inventory_lots (
                id, tenant_id, sku, lot_number, expires_at,
                initial_qty, available_qty
            ) VALUES (
                :id, :tenant_id, :sku, :lot_number, :expires_at, :qty, :qty
            )
            """
        ),
        {
            "id": lot_id,
            "tenant_id": tenant_id,
            "sku": sku,
            "lot_number": lot_number,
            "expires_at": expires_at,
            "qty": qty,
        },
    )
    await session.commit()
    return lot_id


async def test_charge_allocates_stock_posts_balanced_ledger_and_replays_idempotently(
    payment_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, mock_pg = payment_harness
    tenant_id = await _seed_tenant(db_session, "pay-basic")
    lot_early = await _seed_lot(
        db_session, tenant_id, sku="SKU-ITEM-A", lot_number="LOT-1", days_ahead=5, qty=2
    )
    lot_late = await _seed_lot(
        db_session, tenant_id, sku="SKU-ITEM-A", lot_number="LOT-2", days_ahead=20, qty=10
    )
    order_id, _ = await _seed_order(
        db_session,
        tenant_id,
        items=[("SKU-ITEM-A", 3, 10_000, 5_000)],
        coupon_discount_amount=5_000,
    )

    headers = {"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "charge-basic-1"}
    res_1 = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers=headers,
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert res_1.status_code == 201
    body_1 = res_1.json()
    assert body_1["order_status"] == "PAID"
    assert body_1["charged_amount"] == 25_000
    assert mock_pg.charge_call_count == 1

    # 동일 Idempotency-Key 재요청 -> PG 호출 0회 추가, 저장된 201 응답 재생
    res_2 = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers=headers,
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert res_2.status_code == 201
    assert res_2.json() == body_1
    assert mock_pg.charge_call_count == 1

    # FEFO 차감 검증 (LOT-1: 2->0, LOT-2: 10->9)
    qty_early = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": lot_early},
    )
    qty_late = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": lot_late},
    )
    assert qty_early == 0
    assert qty_late == 9

    # 복식 원장 3행 검증
    ledger_rows = (
        await db_session.execute(
            text(
                """
                SELECT account_code, entry_side, amount, event_type
                FROM settlement_ledger
                WHERE tenant_id = :tid AND order_id = :oid
                ORDER BY id ASC
                """
            ),
            {"tid": tenant_id, "oid": order_id},
        )
    ).all()
    assert [(r.account_code, r.entry_side, r.amount, r.event_type) for r in ledger_rows] == [
        ("PG_RECEIVABLE", "DEBIT", 25_000, "PAYMENT_CAPTURED"),
        ("COUPON_EXPENSE", "DEBIT", 5_000, "PAYMENT_CAPTURED"),
        ("SALES_REVENUE", "CREDIT", 30_000, "PAYMENT_CAPTURED"),
    ]


async def test_three_step_partial_cancel_residual_adjustment_refund_items_and_lot_restore(
    payment_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, _ = payment_harness
    tenant_id = await _seed_tenant(db_session, "pay-3step")
    lot_early = await _seed_lot(
        db_session, tenant_id, sku="SKU-ITEM-A", lot_number="LOT-E", days_ahead=5, qty=2
    )
    lot_late = await _seed_lot(
        db_session, tenant_id, sku="SKU-ITEM-A", lot_number="LOT-L", days_ahead=30, qty=5
    )
    order_id, [item_id] = await _seed_order(
        db_session,
        tenant_id,
        items=[("SKU-ITEM-A", 3, 10_000, 5_000)],
        coupon_discount_amount=5_000,
    )

    charge_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "charge-3step"},
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert charge_res.status_code == 201

    refunds: list[tuple[int, int]] = []
    for step in range(1, 4):
        res = await client.post(
            f"/api/v1/payments/orders/{order_id}/cancel",
            headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": f"cancel-step-{step}"},
            json={
                "lock_strategy": "PESSIMISTIC",
                "items": [{"order_item_id": str(item_id), "cancel_qty": 1}],
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["tx_type"] == "PARTIAL_REFUND"
        refunds.append((body["refunded_coupon_amount"], body["refunded_cash_amount"]))
        if step < 3:
            assert body["order_status"] == "PARTIALLY_CANCELLED"
        else:
            assert body["order_status"] == "CANCELLED"

    # 3회 분할 취소 끝수 보정 오차 0원 검증
    assert refunds == [(1_666, 8_334), (1_666, 8_334), (1_668, 8_332)]
    assert sum(c for c, _ in refunds) == 5_000
    assert sum(cash for _, cash in refunds) == 25_000

    # 품목별 부분 취소 감사 테이블(payment_refund_items) 3건 영구 기록 검증
    refund_item_rows = (
        await db_session.execute(
            text(
                """
                SELECT cancelled_qty, refunded_coupon_amount, refunded_cash_amount
                FROM payment_refund_items
                WHERE tenant_id = :tid AND order_item_id = :oid
                ORDER BY created_at ASC, id ASC
                """
            ),
            {"tid": tenant_id, "oid": item_id},
        )
    ).all()
    assert len(refund_item_rows) == 3
    assert sum(r.refunded_coupon_amount for r in refund_item_rows) == 5_000
    assert sum(r.refunded_cash_amount for r in refund_item_rows) == 25_000

    # 3회 모두 PARTIAL_CANCEL 분개 기록 + 로트 전량 원복 검증
    event_types = list(
        await db_session.scalars(
            text(
                "SELECT DISTINCT event_type FROM settlement_ledger "
                "WHERE tenant_id = :tid AND order_id = :oid AND event_type <> 'PAYMENT_CAPTURED'"
            ),
            {"tid": tenant_id, "oid": order_id},
        )
    )
    assert event_types == ["PARTIAL_CANCEL"]

    assert (
        await db_session.scalar(
            text("SELECT available_qty FROM inventory_lots WHERE id = :lid"), {"lid": lot_early}
        )
        == 2
    )
    assert (
        await db_session.scalar(
            text("SELECT available_qty FROM inventory_lots WHERE id = :lid"), {"lid": lot_late}
        )
        == 5
    )

    tx_list_res = await client.get(
        f"/api/v1/payments/orders/{order_id}/transactions",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert tx_list_res.status_code == 200
    assert len(tx_list_res.json()) == 4


async def test_full_coupon_zero_won_charge_and_partial_cancel(
    payment_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, mock_pg = payment_harness
    tenant_id = await _seed_tenant(db_session, "pay-zero")
    await _seed_lot(
        db_session, tenant_id, sku="SKU-ITEM-A", lot_number="LOT-Z", days_ahead=10, qty=5
    )
    order_id, [item_id] = await _seed_order(
        db_session,
        tenant_id,
        items=[("SKU-ITEM-A", 2, 10_000, 20_000)],
        coupon_discount_amount=20_000,
    )

    charge_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "charge-zero-1"},
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert charge_res.status_code == 201
    assert charge_res.json()["charged_amount"] == 0
    assert charge_res.json()["pg_transaction_id"] is None
    assert mock_pg.charge_call_count == 0

    cancel_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/cancel",
        headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "cancel-zero-1"},
        json={
            "lock_strategy": "PESSIMISTIC",
            "items": [{"order_item_id": str(item_id), "cancel_qty": 2}],
        },
    )
    assert cancel_res.status_code == 200
    assert cancel_res.json()["tx_type"] == "FULL_REFUND"
    assert cancel_res.json()["refunded_cash_amount"] == 0
    assert mock_pg.refund_call_count == 0

    # 무상 주문(gross_amount == 0)은 결제 거부(422)
    free_order_id, _ = await _seed_order(
        db_session,
        tenant_id,
        items=[("SKU-ITEM-A", 1, 0, 0)],
        coupon_discount_amount=0,
    )
    free_res = await client.post(
        f"/api/v1/payments/orders/{free_order_id}/charge",
        headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "charge-free-1"},
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert free_res.status_code == 422


async def test_pg_hard_failure_keeps_allocated_and_allows_retry_with_new_key(
    payment_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, mock_pg = payment_harness
    mock_pg.fail_next_errors = 1
    tenant_id = await _seed_tenant(db_session, "pay-retry-new-key")
    lot_id = await _seed_lot(
        db_session, tenant_id, sku="SKU-ITEM-A", lot_number="LOT-R", days_ahead=10, qty=5
    )
    order_id, _ = await _seed_order(
        db_session,
        tenant_id,
        items=[("SKU-ITEM-A", 2, 10_000, 0)],
        coupon_discount_amount=0,
    )

    # 1차 PG 500 실패 -> 502, 주문은 ALLOCATED 유지(재고 2개 선점 유지)
    fail_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "charge-fail-1"},
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert fail_res.status_code == 502
    assert mock_pg.charge_call_count == 1

    # 동일 키 재요청 -> 종료 상태(FAILED)이므로 PG 재호출 없이 502 재생
    replay_fail = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "charge-fail-1"},
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert replay_fail.status_code == 502
    assert mock_pg.charge_call_count == 1

    # 새 Idempotency-Key 재결제 -> 이미 ALLOCATED이므로 재고 재차감 없이 201 성공
    ok_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "charge-ok-2"},
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert ok_res.status_code == 201
    assert ok_res.json()["order_status"] == "PAID"
    assert mock_pg.charge_call_count == 2

    lot_qty = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": lot_id},
    )
    assert lot_qty == 3


async def test_cancel_edge_cases_validation_and_cross_tenant_isolation(
    payment_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, _ = payment_harness
    tenant_a = await _seed_tenant(db_session, "pay-edge-a")
    tenant_b = await _seed_tenant(db_session, "pay-edge-b")
    await _seed_lot(
        db_session, tenant_a, sku="SKU-ITEM-A", lot_number="LOT-A", days_ahead=10, qty=10
    )
    order_id, [item_a] = await _seed_order(
        db_session,
        tenant_a,
        items=[("SKU-ITEM-A", 2, 10_000, 0)],
        coupon_discount_amount=0,
    )
    other_order_id, [other_item] = await _seed_order(
        db_session,
        tenant_a,
        items=[("SKU-ITEM-A", 1, 10_000, 0)],
        coupon_discount_amount=0,
    )
    del other_order_id

    # Idempotency-Key 누락 -> 400
    missing_key_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers={"X-Tenant-Id": str(tenant_a)},
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert missing_key_res.status_code == 400

    # 미결제(CREATED) 주문 취소 시도 -> 409
    unpaid_cancel = await client.post(
        f"/api/v1/payments/orders/{order_id}/cancel",
        headers={"X-Tenant-Id": str(tenant_a), "Idempotency-Key": "cancel-unpaid"},
        json={"items": [{"order_item_id": str(item_a), "cancel_qty": 1}]},
    )
    assert unpaid_cancel.status_code == 409

    # 정상 결제 후 엣지 케이스 검증
    assert (
        await client.post(
            f"/api/v1/payments/orders/{order_id}/charge",
            headers={"X-Tenant-Id": str(tenant_a), "Idempotency-Key": "charge-edge"},
            json={"lock_strategy": "PESSIMISTIC"},
        )
    ).status_code == 201

    # 타 테넌트 접근 -> 404
    cross_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/cancel",
        headers={"X-Tenant-Id": str(tenant_b), "Idempotency-Key": "cancel-cross"},
        json={"items": [{"order_item_id": str(item_a), "cancel_qty": 1}]},
    )
    assert cross_res.status_code == 404

    # 타 주문 소속 품목 -> 404
    foreign_item_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/cancel",
        headers={"X-Tenant-Id": str(tenant_a), "Idempotency-Key": "cancel-foreign-item"},
        json={"items": [{"order_item_id": str(other_item), "cancel_qty": 1}]},
    )
    assert foreign_item_res.status_code == 404

    # 중복 order_item_id -> 422
    dup_item_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/cancel",
        headers={"X-Tenant-Id": str(tenant_a), "Idempotency-Key": "cancel-dup-item"},
        json={
            "items": [
                {"order_item_id": str(item_a), "cancel_qty": 1},
                {"order_item_id": str(item_a), "cancel_qty": 1},
            ]
        },
    )
    assert dup_item_res.status_code == 422

    # 잔여 수량 초과 -> 422
    excess_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/cancel",
        headers={"X-Tenant-Id": str(tenant_a), "Idempotency-Key": "cancel-excess"},
        json={"items": [{"order_item_id": str(item_a), "cancel_qty": 3}]},
    )
    assert excess_res.status_code == 422
