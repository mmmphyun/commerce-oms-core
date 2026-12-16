from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from oms.core.exceptions import NotFoundError
from oms.core.models import Tenant
from oms.modules.orders.adapters.base import NormalizedOrder
from oms.modules.orders.coupon import allocate_coupon_pro_rata
from oms.modules.orders.models import Order, OrderItem
from oms.modules.orders.schemas import OrderResponse


class OrderService:
    """정규화된 주문 수집, 멱등 중복 방어 및 조회 비즈니스 로직."""

    @staticmethod
    async def ingest_order(
        session: AsyncSession,
        tenant_id: UUID,
        normalized: NormalizedOrder,
        raw_payload: dict[str, Any],
    ) -> tuple[OrderResponse, bool]:
        """정규화 주문을 적재하고 중복 여부(is_duplicate)와 함께 반환한다."""
        tenant_exists = await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
        if tenant_exists is None:
            raise NotFoundError("Tenant not found")

        item_gross_amounts = [item.quantity * item.unit_price for item in normalized.items]
        total_gross = sum(item_gross_amounts)
        allocated_coupons = allocate_coupon_pro_rata(
            item_gross_amounts,
            normalized.coupon_discount_amount,
        )
        total_net = total_gross - normalized.coupon_discount_amount

        new_order_id = uuid4()
        # 동일 (tenant_id, channel, external_order_id) 동시 도착 시
        # 선행 트랜잭션 종료 후 None을 반환받아 멱등 조회로 수렴한다.
        insert_stmt = (
            pg_insert(Order)
            .values(
                id=new_order_id,
                tenant_id=tenant_id,
                channel=normalized.channel,
                external_order_id=normalized.external_order_id,
                status="CREATED",
                gross_amount=total_gross,
                coupon_discount_amount=normalized.coupon_discount_amount,
                net_amount=total_net,
                refunded_amount=0,
                coupon_code=normalized.coupon_code,
                raw_payload=raw_payload,
                ordered_at=normalized.ordered_at,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "channel", "external_order_id"],
            )
            .returning(Order.id)
        )
        inserted_id = await session.scalar(insert_stmt)

        if inserted_id is None:
            await session.rollback()
            existing_stmt = (
                select(Order)
                .options(selectinload(Order.items))
                .where(
                    Order.tenant_id == tenant_id,
                    Order.channel == normalized.channel,
                    Order.external_order_id == normalized.external_order_id,
                )
            )
            existing_order = await session.scalar(existing_stmt)
            if existing_order is None:
                raise NotFoundError("Order could not be loaded after conflict")
            return OrderResponse.model_validate(existing_order), True

        order_items = [
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=inserted_id,
                sku=item.sku,
                product_name=item.product_name,
                quantity=item.quantity,
                cancelled_quantity=0,
                unit_price=item.unit_price,
                gross_amount=gross,
                allocated_coupon_amount=coupon_alloc,
                net_amount=gross - coupon_alloc,
                refunded_amount=0,
                refunded_coupon_amount=0,
            )
            for item, gross, coupon_alloc in zip(
                normalized.items,
                item_gross_amounts,
                allocated_coupons,
                strict=True,
            )
        ]
        session.add_all(order_items)
        await session.commit()

        created_stmt = (
            select(Order).options(selectinload(Order.items)).where(Order.id == inserted_id)
        )
        created_order = await session.scalar(created_stmt)
        if created_order is None:
            raise NotFoundError("Created order not found")
        return OrderResponse.model_validate(created_order), False

    @staticmethod
    async def get_order(session: AsyncSession, tenant_id: UUID, order_id: UUID) -> OrderResponse:
        """테넌트 범위 내 단일 주문을 품목과 함께 조회한다."""
        stmt = (
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.tenant_id == tenant_id, Order.id == order_id)
        )
        order = await session.scalar(stmt)
        if order is None:
            raise NotFoundError("Order not found")
        return OrderResponse.model_validate(order)
