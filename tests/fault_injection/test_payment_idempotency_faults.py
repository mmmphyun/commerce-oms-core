import asyncio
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
async def fault_harness(
    db_session: AsyncSession,
) -> AsyncIterator[tuple[AsyncClient, AsyncMockPgClient]]:
    """장애 주입 가능한 Mock PG와 FastAPI 앱 클라이언트를 제공한다."""
    del db_session
    mock_pg = AsyncMockPgClient()
    app = create_app(get_settings(), pg_client=mock_pg)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, mock_pg


async def _seed_tenant_order_and_lot(
    session: AsyncSession,
    code: str,
) -> tuple[UUID, UUID, UUID]:
    tenant_id = uuid4()
    order_id = uuid4()
    item_id = uuid4()
    lot_id = uuid4()

    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Tenant {code}"},
    )
    await session.execute(
        text(
            """
            INSERT INTO orders (
                id, tenant_id, channel, external_order_id, status,
                gross_amount, coupon_discount_amount, net_amount,
                raw_payload, ordered_at
            ) VALUES (
                :id, :tid, 'OWN_MALL', :ext_id, 'CREATED',
                30000, 5000, 25000, CAST('{"source":"fault"}' AS jsonb), :ordered_at
            )
            """
        ),
        {
            "id": order_id,
            "tid": tenant_id,
            "ext_id": f"FLT-{uuid4().hex[:8]}",
            "ordered_at": datetime.now(UTC),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO order_items (
                id, tenant_id, order_id, sku, product_name,
                quantity, unit_price, gross_amount,
                allocated_coupon_amount, net_amount
            ) VALUES (
                :id, :tid, :oid, 'SKU-ITEM-A', '상품A',
                3, 10000, 30000, 5000, 25000
            )
            """
        ),
        {"id": item_id, "tid": tenant_id, "oid": order_id},
    )
    await session.execute(
        text(
            """
            INSERT INTO inventory_lots (
                id, tenant_id, sku, lot_number, expires_at,
                initial_qty, available_qty
            ) VALUES (
                :id, :tid, 'SKU-ITEM-A', 'LOT-FLT-1', :exp, 10, 10
            )
            """
        ),
        {
            "id": lot_id,
            "tid": tenant_id,
            "exp": datetime.now(UTC).date() + timedelta(days=20),
        },
    )
    await session.commit()
    return tenant_id, order_id, lot_id


async def test_concurrent_20_requests_same_key_calls_pg_once(
    fault_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, mock_pg = fault_harness
    mock_pg.latency_seconds = 0.05
    tenant_id, order_id, lot_id = await _seed_tenant_order_and_lot(db_session, "fault-20")

    headers = {"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "idem-burst-20"}
    responses = await asyncio.gather(
        *[
            client.post(
                f"/api/v1/payments/orders/{order_id}/charge",
                headers=headers,
                json={"lock_strategy": "PESSIMISTIC"},
            )
            for _ in range(20)
        ]
    )

    assert mock_pg.charge_call_count == 1
    assert all(res.status_code in (201, 409) for res in responses)
    created_bodies = [res.json() for res in responses if res.status_code == 201]
    assert len(created_bodies) >= 1
    tx_ids = {body["payment_tx_id"] for body in created_bodies}
    assert len(tx_ids) == 1

    tx_count = await db_session.scalar(
        text("SELECT COUNT(*) FROM payment_transactions WHERE tenant_id = :tid"),
        {"tid": tenant_id},
    )
    journal_count = await db_session.scalar(
        text("SELECT COUNT(DISTINCT journal_id) FROM settlement_ledger WHERE tenant_id = :tid"),
        {"tid": tenant_id},
    )
    lot_qty = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": lot_id},
    )
    assert tx_count == 1
    assert journal_count == 1
    assert lot_qty == 7


async def test_request_hash_mismatch_rejected_with_422(
    fault_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, mock_pg = fault_harness
    tenant_id, order_id, _ = await _seed_tenant_order_and_lot(db_session, "fault-hash")
    headers = {"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "idem-hash-reuse"}

    ok_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers=headers,
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert ok_res.status_code == 201
    assert mock_pg.charge_call_count == 1

    # 동일 Idempotency-Key로 다른 lock_strategy(페이로드 변경) 전송 -> 422
    mismatch_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers=headers,
        json={"lock_strategy": "OPTIMISTIC"},
    )
    assert mismatch_res.status_code == 422
    assert mismatch_res.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert mock_pg.charge_call_count == 1


async def test_pg_timeout_then_lease_expiry_converges_without_double_charge(
    fault_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, mock_pg = fault_harness
    mock_pg.fail_next_timeouts = 1
    mock_pg.timeout_after_capture = True
    tenant_id, order_id, lot_id = await _seed_tenant_order_and_lot(db_session, "fault-timeout")

    headers = {"X-Tenant-Id": str(tenant_id), "Idempotency-Key": "idem-timeout-1"}
    timeout_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers=headers,
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert timeout_res.status_code == 504
    assert timeout_res.json()["code"] == "PG_GATEWAY_TIMEOUT"

    # Lease 만료 전 재시도 -> 409 IDEMPOTENCY_IN_PROGRESS 차단
    blocked_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers=headers,
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert blocked_res.status_code == 409
    assert blocked_res.json()["code"] == "IDEMPOTENCY_IN_PROGRESS"
    assert mock_pg.charge_call_count == 1

    # Lease 만료 시뮬레이션 후 동일 키 재시도 -> CAS 회수(attempt_count=2) + 201 수렴
    await db_session.execute(
        text(
            """
            UPDATE idempotency_keys
            SET locked_until = NOW() - INTERVAL '1 second'
            WHERE tenant_id = :tid AND idempotency_key = 'idem-timeout-1'
            """
        ),
        {"tid": tenant_id},
    )
    await db_session.commit()

    recovered_res = await client.post(
        f"/api/v1/payments/orders/{order_id}/charge",
        headers=headers,
        json={"lock_strategy": "PESSIMISTIC"},
    )
    assert recovered_res.status_code == 201
    assert recovered_res.json()["order_status"] == "PAID"
    assert recovered_res.json()["pg_transaction_id"] is not None
    assert mock_pg.charge_call_count == 2

    attempt_count = await db_session.scalar(
        text(
            "SELECT attempt_count FROM idempotency_keys "
            "WHERE tenant_id = :tid AND idempotency_key = 'idem-timeout-1'"
        ),
        {"tid": tenant_id},
    )
    tx_count = await db_session.scalar(
        text("SELECT COUNT(*) FROM payment_transactions WHERE tenant_id = :tid"),
        {"tid": tenant_id},
    )
    journal_count = await db_session.scalar(
        text("SELECT COUNT(DISTINCT journal_id) FROM settlement_ledger WHERE tenant_id = :tid"),
        {"tid": tenant_id},
    )
    lot_qty = await db_session.scalar(
        text("SELECT available_qty FROM inventory_lots WHERE id = :lid"),
        {"lid": lot_id},
    )
    assert attempt_count == 2
    assert tx_count == 1
    assert journal_count == 1
    assert lot_qty == 7


async def test_concurrent_different_keys_same_order_blocked(
    fault_harness: tuple[AsyncClient, AsyncMockPgClient],
    db_session: AsyncSession,
) -> None:
    client, mock_pg = fault_harness
    mock_pg.latency_seconds = 0.05
    tenant_id, order_id, _ = await _seed_tenant_order_and_lot(db_session, "fault-diff-keys")

    responses = await asyncio.gather(
        *[
            client.post(
                f"/api/v1/payments/orders/{order_id}/charge",
                headers={"X-Tenant-Id": str(tenant_id), "Idempotency-Key": f"diff-key-{idx}"},
                json={"lock_strategy": "PESSIMISTIC"},
            )
            for idx in range(5)
        ]
    )

    statuses = [res.status_code for res in responses]
    assert statuses.count(201) == 1
    assert statuses.count(409) == 4
    assert mock_pg.charge_call_count == 1
