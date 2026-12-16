from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed_tenant(session: AsyncSession, code: str) -> UUID:
    tenant_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Tenant {code}"},
    )
    return tenant_id


async def _seed_order(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    channel: str = "COUPANG",
    external_order_id: str = "CP-1001",
    gross_amount: int = 30000,
    coupon_discount_amount: int = 5000,
    net_amount: int = 25000,
) -> UUID:
    order_id = uuid4()
    await session.execute(
        text(
            """
            INSERT INTO orders (
                id, tenant_id, channel, external_order_id, status,
                gross_amount, coupon_discount_amount, net_amount,
                raw_payload, ordered_at
            ) VALUES (
                :id, :tenant_id, :channel, :external_order_id, 'CREATED',
                :gross_amount, :coupon_discount_amount, :net_amount,
                CAST(:raw_payload AS jsonb), :ordered_at
            )
            """
        ),
        {
            "id": order_id,
            "tenant_id": tenant_id,
            "channel": channel,
            "external_order_id": external_order_id,
            "gross_amount": gross_amount,
            "coupon_discount_amount": coupon_discount_amount,
            "net_amount": net_amount,
            "raw_payload": '{"source":"test"}',
            "ordered_at": datetime(2026, 12, 16, 0, 0, tzinfo=UTC),
        },
    )
    return order_id


async def _seed_payment_tx(
    session: AsyncSession,
    tenant_id: UUID,
    order_id: UUID,
    *,
    amount: int = 25000,
    idempotency_key: str = "idem-1",
) -> UUID:
    tx_id = uuid4()
    await session.execute(
        text(
            """
            INSERT INTO payment_transactions (
                id, tenant_id, order_id, idempotency_key,
                tx_type, status, amount, pg_transaction_id
            ) VALUES (
                :id, :tenant_id, :order_id, :idempotency_key,
                'CHARGE', 'SUCCEEDED', :amount, 'pg-tx-1'
            )
            """
        ),
        {
            "id": tx_id,
            "tenant_id": tenant_id,
            "order_id": order_id,
            "idempotency_key": idempotency_key,
            "amount": amount,
        },
    )
    return tx_id


async def test_cross_tenant_composite_fk_is_blocked(db_session: AsyncSession) -> None:
    tenant_a = await _seed_tenant(db_session, "tenant-a")
    tenant_b = await _seed_tenant(db_session, "tenant-b")
    order_a = await _seed_order(db_session, tenant_a)
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                INSERT INTO order_items (
                    id, tenant_id, order_id, sku, product_name,
                    quantity, unit_price, gross_amount,
                    allocated_coupon_amount, net_amount
                ) VALUES (
                    :id, :tenant_id, :order_id, 'SKU-ITEM-A', '상품A',
                    1, 30000, 30000, 5000, 25000
                )
                """
            ),
            {"id": uuid4(), "tenant_id": tenant_b, "order_id": order_a},
        )
    await db_session.rollback()


async def test_settlement_ledger_allows_balanced_journal_and_blocks_mutation(
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "tenant-ledger")
    order_id = await _seed_order(db_session, tenant_id)
    tx_id = await _seed_payment_tx(db_session, tenant_id, order_id)
    journal_id = uuid4()

    rows = [
        ("PG_RECEIVABLE", "DEBIT", 25000),
        ("COUPON_EXPENSE", "DEBIT", 5000),
        ("SALES_REVENUE", "CREDIT", 30000),
    ]
    for account_code, entry_side, amount in rows:
        await db_session.execute(
            text(
                """
                INSERT INTO settlement_ledger (
                    tenant_id, journal_id, order_id, payment_tx_id,
                    event_type, account_code, entry_side, amount, settlement_month
                ) VALUES (
                    :tenant_id, :journal_id, :order_id, :payment_tx_id,
                    'PAYMENT_CAPTURED', :account_code, :entry_side, :amount, '2026-12'
                )
                """
            ),
            {
                "tenant_id": tenant_id,
                "journal_id": journal_id,
                "order_id": order_id,
                "payment_tx_id": tx_id,
                "account_code": account_code,
                "entry_side": entry_side,
                "amount": amount,
            },
        )
    await db_session.commit()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("UPDATE settlement_ledger SET amount = 99999 WHERE journal_id = :jid"),
            {"jid": journal_id},
        )
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("DELETE FROM settlement_ledger WHERE journal_id = :jid"),
            {"jid": journal_id},
        )
    await db_session.rollback()


async def test_settlement_ledger_rejects_unbalanced_journal_on_commit(
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "tenant-unbalanced")
    order_id = await _seed_order(db_session, tenant_id)
    tx_id = await _seed_payment_tx(db_session, tenant_id, order_id)
    await db_session.commit()

    journal_id = uuid4()
    for account_code, entry_side, amount in [
        ("PG_RECEIVABLE", "DEBIT", 25000),
        ("SALES_REVENUE", "CREDIT", 30000),
    ]:
        await db_session.execute(
            text(
                """
                INSERT INTO settlement_ledger (
                    tenant_id, journal_id, order_id, payment_tx_id,
                    event_type, account_code, entry_side, amount, settlement_month
                ) VALUES (
                    :tenant_id, :journal_id, :order_id, :payment_tx_id,
                    'PAYMENT_CAPTURED', :account_code, :entry_side, :amount, '2026-12'
                )
                """
            ),
            {
                "tenant_id": tenant_id,
                "journal_id": journal_id,
                "order_id": order_id,
                "payment_tx_id": tx_id,
                "account_code": account_code,
                "entry_side": entry_side,
                "amount": amount,
            },
        )

    with pytest.raises(IntegrityError, match="Unbalanced settlement journal"):
        await db_session.commit()
    await db_session.rollback()

    result = await db_session.execute(
        text("SELECT COUNT(*) FROM settlement_ledger WHERE journal_id = :jid"),
        {"jid": journal_id},
    )
    assert result.scalar_one() == 0


async def test_inventory_lots_fefo_partial_index_and_qty_constraints(
    db_session: AsyncSession,
) -> None:
    index_def_result = await db_session.execute(
        text(
            """
            SELECT indexdef
            FROM pg_indexes
            WHERE tablename = 'inventory_lots' AND indexname = 'idx_inventory_lots_fefo'
            """
        )
    )
    index_def = index_def_result.scalar_one()
    assert "WHERE (available_qty > 0)" in index_def

    tenant_id = await _seed_tenant(db_session, "tenant-lot")
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                INSERT INTO inventory_lots (
                    id, tenant_id, sku, lot_number, expires_at,
                    initial_qty, available_qty
                ) VALUES (
                    :id, :tenant_id, 'SKU-LOT-A', 'LOT-NEG', :exp, 10, -1
                )
                """
            ),
            {"id": uuid4(), "tenant_id": tenant_id, "exp": date(2027, 6, 1)},
        )
    await db_session.rollback()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                INSERT INTO inventory_lots (
                    id, tenant_id, sku, lot_number, expires_at,
                    initial_qty, available_qty
                ) VALUES (
                    :id, :tenant_id, 'SKU-LOT-A', 'LOT-OVER', :exp, 10, 11
                )
                """
            ),
            {"id": uuid4(), "tenant_id": tenant_id, "exp": date(2027, 6, 1)},
        )
    await db_session.rollback()


async def test_orders_duplicate_channel_external_id_and_refund_cap(
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "tenant-order")
    await _seed_order(db_session, tenant_id, channel="SMARTSTORE", external_order_id="SS-999")
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await _seed_order(db_session, tenant_id, channel="SMARTSTORE", external_order_id="SS-999")
    await db_session.rollback()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                UPDATE orders
                SET refunded_amount = 25001
                WHERE tenant_id = :tenant_id AND external_order_id = 'SS-999'
                """
            ),
            {"tenant_id": tenant_id},
        )
    await db_session.rollback()


async def test_order_items_coupon_and_cancel_constraints(db_session: AsyncSession) -> None:
    tenant_id = await _seed_tenant(db_session, "tenant-item")
    order_id = await _seed_order(db_session, tenant_id)
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                INSERT INTO order_items (
                    id, tenant_id, order_id, sku, product_name,
                    quantity, cancelled_quantity, unit_price,
                    gross_amount, allocated_coupon_amount, net_amount
                ) VALUES (
                    :id, :tenant_id, :order_id, 'SKU-1', '상품B',
                    2, 3, 15000, 30000, 5000, 25000
                )
                """
            ),
            {"id": uuid4(), "tenant_id": tenant_id, "order_id": order_id},
        )
    await db_session.rollback()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                INSERT INTO order_items (
                    id, tenant_id, order_id, sku, product_name,
                    quantity, unit_price, gross_amount,
                    allocated_coupon_amount, net_amount, refunded_amount
                ) VALUES (
                    :id, :tenant_id, :order_id, 'SKU-1', '상품B',
                    2, 15000, 30000, 5000, 25000, 25001
                )
                """
            ),
            {"id": uuid4(), "tenant_id": tenant_id, "order_id": order_id},
        )
    await db_session.rollback()
