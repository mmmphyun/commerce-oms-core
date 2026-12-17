from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from oms.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from oms.core.models import Tenant
from oms.modules.orders.adapters.base import NormalizedOrder
from oms.modules.orders.coupon import allocate_coupon_pro_rata, compute_item_cancel_amounts
from oms.modules.orders.models import Order, OrderItem
from oms.modules.orders.schemas import (
    OrderCancelSummary,
    OrderItemCancelApplied,
    OrderItemCancelInput,
    OrderItemResponse,
    OrderResponse,
)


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

    @staticmethod
    async def _load_locked_order_and_items(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
    ) -> tuple[Order, list[OrderItem]]:
        """주문 헤더와 품목을 별도 FOR UPDATE 쿼리로 잠가 outer-join 락 오류 없이 반환한다."""
        order_stmt = (
            select(Order)
            .where(Order.tenant_id == tenant_id, Order.id == order_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        order = await session.scalar(order_stmt)
        if order is None:
            raise NotFoundError("Order not found")

        items_stmt = (
            select(OrderItem)
            .where(OrderItem.tenant_id == tenant_id, OrderItem.order_id == order_id)
            .order_by(OrderItem.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        items = list(await session.scalars(items_stmt))
        return order, items

    @staticmethod
    def _to_order_response(order: Order, items: Sequence[OrderItem]) -> OrderResponse:
        """lazy='raise' 관계 접근 없이 잠근 주문과 품목 목록으로 OrderResponse를 조립한다."""
        return OrderResponse(
            id=order.id,
            tenant_id=order.tenant_id,
            channel=order.channel,
            external_order_id=order.external_order_id,
            status=order.status,
            gross_amount=order.gross_amount,
            coupon_discount_amount=order.coupon_discount_amount,
            net_amount=order.net_amount,
            refunded_amount=order.refunded_amount,
            coupon_code=order.coupon_code,
            ordered_at=order.ordered_at,
            created_at=order.created_at,
            items=[OrderItemResponse.model_validate(item) for item in items],
        )

    @staticmethod
    def _build_cancel_plan(
        order: Order,
        order_items: Sequence[OrderItem],
        cancel_inputs: Sequence[OrderItemCancelInput],
    ) -> tuple[OrderCancelSummary, dict[UUID, OrderItem]]:
        """부분·전액 취소 가능 여부와 품목별 끝수 보정 환불액을 계산한다."""
        if order.status not in ("PAID", "PARTIALLY_CANCELLED"):
            raise ConflictError(f"Order cannot be cancelled from status {order.status}")
        if not cancel_inputs:
            raise UnprocessableError("Cancel request must include at least one item")

        seen_ids: set[UUID] = set()
        for entry in cancel_inputs:
            if entry.order_item_id in seen_ids:
                raise UnprocessableError("Duplicate order_item_id in cancel request")
            seen_ids.add(entry.order_item_id)

        item_map = {item.id: item for item in order_items}
        had_prior_cancel = order.status == "PARTIALLY_CANCELLED" or any(
            item.cancelled_quantity > 0 for item in order_items
        )

        applied_items: list[OrderItemCancelApplied] = []
        cancel_qty_by_id: dict[UUID, int] = {}
        total_gross = 0
        total_coupon = 0
        total_cash = 0

        for entry in sorted(cancel_inputs, key=lambda req: req.order_item_id):
            item = item_map.get(entry.order_item_id)
            if item is None:
                raise NotFoundError("Order item not found for order")

            gross, coupon, cash = compute_item_cancel_amounts(
                quantity=item.quantity,
                unit_price=item.unit_price,
                allocated_coupon_amount=item.allocated_coupon_amount,
                net_amount=item.net_amount,
                cancelled_quantity=item.cancelled_quantity,
                refunded_amount=item.refunded_amount,
                refunded_coupon_amount=item.refunded_coupon_amount,
                cancel_qty=entry.cancel_qty,
            )
            cancel_qty_by_id[item.id] = entry.cancel_qty
            total_gross += gross
            total_coupon += coupon
            total_cash += cash
            applied_items.append(
                OrderItemCancelApplied(
                    order_item_id=item.id,
                    sku=item.sku,
                    cancel_qty=entry.cancel_qty,
                    cancel_gross_amount=gross,
                    cancel_coupon_amount=coupon,
                    cancel_cash_amount=cash,
                    new_cancelled_quantity=item.cancelled_quantity + entry.cancel_qty,
                    new_refunded_amount=item.refunded_amount + cash,
                    new_refunded_coupon_amount=item.refunded_coupon_amount + coupon,
                )
            )

        all_cancelled_after = all(
            item.cancelled_quantity + cancel_qty_by_id.get(item.id, 0) == item.quantity
            for item in order_items
        )
        new_status = "CANCELLED" if all_cancelled_after else "PARTIALLY_CANCELLED"
        # 분할 취소 이력이 없는 1회 전체 수량 취소만 FULL_CANCEL로 분류한다.
        is_full_cancel = (not had_prior_cancel) and all_cancelled_after

        summary = OrderCancelSummary(
            order_id=order.id,
            new_status=new_status,
            is_full_cancel=is_full_cancel,
            total_cancel_gross=total_gross,
            total_cancel_coupon=total_coupon,
            total_cancel_cash=total_cash,
            items=applied_items,
        )
        return summary, item_map

    @staticmethod
    async def lock_order_for_update(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
    ) -> OrderResponse:
        """오케스트레이터 트랜잭션 내에서 주문을 FOR UPDATE로 잠그고 현재 스냅샷을 반환한다."""
        order, items = await OrderService._load_locked_order_and_items(session, tenant_id, order_id)
        return OrderService._to_order_response(order, items)

    @staticmethod
    async def mark_allocated(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
    ) -> OrderResponse:
        """재고 선할당 완료 후 주문 상태를 CREATED -> ALLOCATED로 전이(flush)한다."""
        order, items = await OrderService._load_locked_order_and_items(session, tenant_id, order_id)
        if order.status != "CREATED":
            raise ConflictError(f"Order cannot transition to ALLOCATED from {order.status}")
        order.status = "ALLOCATED"
        order.updated_at = datetime.now(UTC)
        await session.flush()
        return OrderService._to_order_response(order, items)

    @staticmethod
    async def mark_paid(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
    ) -> OrderResponse:
        """결제 승인 후 주문 상태를 ALLOCATED -> PAID로 전이(flush)한다."""
        order, items = await OrderService._load_locked_order_and_items(session, tenant_id, order_id)
        if order.status != "ALLOCATED":
            raise ConflictError(f"Order cannot transition to PAID from {order.status}")
        order.status = "PAID"
        order.updated_at = datetime.now(UTC)
        await session.flush()
        return OrderService._to_order_response(order, items)

    @staticmethod
    async def preview_cancel_items(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
        cancel_inputs: Sequence[OrderItemCancelInput],
    ) -> OrderCancelSummary:
        """Phase 1에서 주문을 잠근 뒤 DB 변경 없이 부분 취소 가능 여부와 환불 금액을 검증한다."""
        order, order_items = await OrderService._load_locked_order_and_items(
            session, tenant_id, order_id
        )
        summary, _ = OrderService._build_cancel_plan(order, order_items, cancel_inputs)
        return summary

    @staticmethod
    async def apply_cancel_items(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
        cancel_inputs: Sequence[OrderItemCancelInput],
    ) -> OrderCancelSummary:
        """Phase 2에서 주문 품목 취소 수량·환불 누적액과 주문 상태를 갱신(flush)한다."""
        order, order_items = await OrderService._load_locked_order_and_items(
            session, tenant_id, order_id
        )
        summary, item_map = OrderService._build_cancel_plan(order, order_items, cancel_inputs)

        for applied in summary.items:
            item = item_map[applied.order_item_id]
            item.cancelled_quantity = applied.new_cancelled_quantity
            item.refunded_amount = applied.new_refunded_amount
            item.refunded_coupon_amount = applied.new_refunded_coupon_amount

        order.refunded_amount += summary.total_cancel_cash
        order.status = summary.new_status
        order.updated_at = datetime.now(UTC)
        await session.flush()
        return summary
