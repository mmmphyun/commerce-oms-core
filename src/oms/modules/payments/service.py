from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from oms.core.exceptions import (
    ConflictError,
    GatewayTimeoutError,
    NotFoundError,
    UnprocessableError,
)
from oms.modules.inventory.schemas import (
    AllocateInventoryRequest,
    AllocationItemRequest,
    ReleaseInventoryRequest,
)
from oms.modules.inventory.service import InventoryService
from oms.modules.orders.schemas import OrderItemCancelInput
from oms.modules.orders.service import OrderService
from oms.modules.payments.idempotency import (
    acquire_idempotency_lease,
    complete_idempotency_lease,
    compute_request_hash,
)
from oms.modules.payments.models import PaymentRefundItem, PaymentTransaction
from oms.modules.payments.pg_client import PaymentGatewayClient, PgResult
from oms.modules.payments.schemas import (
    CancelledItemDetail,
    CancelOrderRequest,
    CancelOrderResponse,
    ChargeOrderRequest,
    ChargeOrderResponse,
    PaymentTransactionResponse,
)
from oms.modules.settlements.ledger_service import LedgerService, resolve_settlement_month_kst


class PaymentService:
    """2-Phase 멱등 결제, 부분 취소 및 복식 정산 원장 오케스트레이터 서비스."""

    @staticmethod
    async def charge_order(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        tenant_id: UUID,
        order_id: UUID,
        idempotency_key: str,
        req: ChargeOrderRequest,
        pg_client: PaymentGatewayClient,
        lease_seconds: int = 30,
    ) -> tuple[int, dict[str, Any]]:
        """2-Phase + Lease TTL로 주문 선할당·PG 승인·원장 분개를 원자적으로 처리한다."""
        endpoint = f"POST:/api/v1/payments/orders/{order_id}/charge"
        request_hash = compute_request_hash(
            endpoint,
            {"order_id": str(order_id), "lock_strategy": req.lock_strategy},
        )

        # Phase 1: Lease 획득 + 주문/재고 선할당 + PENDING 트랜잭션 커밋 후 커넥션을 반환한다.
        async with session_factory() as session:
            try:
                lease = await acquire_idempotency_lease(
                    session,
                    tenant_id=tenant_id,
                    endpoint=endpoint,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    lease_seconds=lease_seconds,
                )
                if lease.kind == "REPLAY":
                    await session.rollback()
                    return lease.http_status or 200, lease.response_body or {}

                order = await OrderService.lock_order_for_update(session, tenant_id, order_id)
                if order.gross_amount <= 0:
                    raise UnprocessableError("Order gross amount must be positive")
                if order.status not in ("CREATED", "ALLOCATED"):
                    raise ConflictError(f"Order cannot be charged from status {order.status}")

                existing_txs = list(
                    await session.scalars(
                        select(PaymentTransaction)
                        .where(
                            PaymentTransaction.tenant_id == tenant_id,
                            PaymentTransaction.order_id == order_id,
                            PaymentTransaction.tx_type == "CHARGE",
                        )
                        .with_for_update()
                    )
                )
                if any(tx.status == "SUCCEEDED" for tx in existing_txs):
                    raise ConflictError("Order is already paid")

                own_pending_tx: PaymentTransaction | None = None
                for tx in existing_txs:
                    if tx.status == "PENDING":
                        if tx.idempotency_key == idempotency_key:
                            own_pending_tx = tx
                        else:
                            raise ConflictError("Another payment attempt is currently in progress")

                if own_pending_tx is None:
                    payment_tx_id = uuid4()
                    session.add(
                        PaymentTransaction(
                            id=payment_tx_id,
                            tenant_id=tenant_id,
                            order_id=order_id,
                            idempotency_key=idempotency_key,
                            tx_type="CHARGE",
                            status="PENDING",
                            amount=order.net_amount,
                        )
                    )
                else:
                    payment_tx_id = own_pending_tx.id

                if order.status == "CREATED":
                    alloc_req = AllocateInventoryRequest(
                        lock_strategy=req.lock_strategy,
                        items=[
                            AllocationItemRequest(
                                order_item_id=item.id,
                                sku=item.sku,
                                quantity=item.quantity,
                            )
                            for item in order.items
                        ],
                    )
                    await InventoryService.allocate_items(session, tenant_id, alloc_req)
                    await OrderService.mark_allocated(session, tenant_id, order_id)

                charge_amount = order.net_amount
                await session.commit()
            except Exception:
                await session.rollback()
                raise

        # 외부 PG 호출: DB 트랜잭션을 완전히 닫은 상태에서 비동기 호출을 수행한다.
        if charge_amount == 0:
            pg_result = PgResult(succeeded=True, pg_transaction_id=None)
        else:
            try:
                pg_result = await pg_client.charge(
                    idempotency_key=idempotency_key,
                    order_id=order_id,
                    amount=charge_amount,
                )
            except TimeoutError as exc:
                # 타임아웃 시 PROCESSING Lease를 유지해 만료 후 동일 키 재시도로 수렴시킨다.
                raise GatewayTimeoutError() from exc

        # Phase 2: 단일 ACID 트랜잭션으로 결제 상태, 원장 분개, 멱등 응답을 함께 커밋한다.
        async with session_factory() as session:
            try:
                order = await OrderService.lock_order_for_update(session, tenant_id, order_id)
                tx = await session.scalar(
                    select(PaymentTransaction)
                    .where(
                        PaymentTransaction.tenant_id == tenant_id,
                        PaymentTransaction.id == payment_tx_id,
                    )
                    .with_for_update()
                )
                if tx is None:
                    raise NotFoundError("Pending payment transaction not found")

                if not pg_result.succeeded:
                    failure_code = pg_result.failure_code or "PG_ERROR"
                    tx.status = "FAILED"
                    tx.failure_code = failure_code
                    err_body = {
                        "code": "PG_GATEWAY_ERROR",
                        "detail": f"Payment gateway failed: {failure_code}",
                        "payment_tx_id": str(tx.id),
                    }
                    await complete_idempotency_lease(
                        session,
                        tenant_id=tenant_id,
                        record_id=lease.record_id,
                        expected_attempt_count=lease.attempt_count,
                        final_status="FAILED",
                        http_status=502,
                        response_body=err_body,
                    )
                    await session.commit()
                    return 502, err_body

                tx.status = "SUCCEEDED"
                tx.pg_transaction_id = pg_result.pg_transaction_id
                updated_order = await OrderService.mark_paid(session, tenant_id, order_id)

                now_utc = datetime.now(UTC)
                settlement_month = resolve_settlement_month_kst(now_utc)
                journal_id = await LedgerService.record_payment_journal(
                    session,
                    tenant_id=tenant_id,
                    order_id=order_id,
                    payment_tx_id=tx.id,
                    gross_amount=order.gross_amount,
                    coupon_discount_amount=order.coupon_discount_amount,
                    net_amount=order.net_amount,
                    recorded_at=now_utc,
                )
                resp_body = ChargeOrderResponse(
                    order_id=order_id,
                    order_status=updated_order.status,
                    payment_tx_id=tx.id,
                    pg_transaction_id=tx.pg_transaction_id,
                    charged_amount=tx.amount,
                    journal_id=journal_id,
                    settlement_month=settlement_month,
                ).model_dump(mode="json")

                await complete_idempotency_lease(
                    session,
                    tenant_id=tenant_id,
                    record_id=lease.record_id,
                    expected_attempt_count=lease.attempt_count,
                    final_status="COMPLETED",
                    http_status=201,
                    response_body=resp_body,
                )
                await session.commit()
                return 201, resp_body
            except Exception:
                await session.rollback()
                raise

    @staticmethod
    async def cancel_order(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        tenant_id: UUID,
        order_id: UUID,
        idempotency_key: str,
        req: CancelOrderRequest,
        pg_client: PaymentGatewayClient,
        lease_seconds: int = 30,
    ) -> tuple[int, dict[str, Any]]:
        """2-Phase + Lease TTL로 부분·전액 취소, 원로트 복원 및 취소 분개를 처리한다."""
        cancel_item_ids = [item.order_item_id for item in req.items]
        if len(set(cancel_item_ids)) != len(cancel_item_ids):
            raise UnprocessableError("Duplicate order_item_id in cancel request")

        cancel_inputs = [
            OrderItemCancelInput(order_item_id=item.order_item_id, cancel_qty=item.cancel_qty)
            for item in req.items
        ]
        endpoint = f"POST:/api/v1/payments/orders/{order_id}/cancel"
        canonical_payload = {
            "order_id": str(order_id),
            "lock_strategy": req.lock_strategy,
            "items": [
                {"order_item_id": str(item.order_item_id), "cancel_qty": item.cancel_qty}
                for item in sorted(req.items, key=lambda entry: entry.order_item_id)
            ],
        }
        request_hash = compute_request_hash(endpoint, canonical_payload)

        # Phase 1: Lease 획득 + 취소 수량·잔여 보정 금액 검증 + PENDING 환불 트랜잭션 저장
        async with session_factory() as session:
            try:
                lease = await acquire_idempotency_lease(
                    session,
                    tenant_id=tenant_id,
                    endpoint=endpoint,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    lease_seconds=lease_seconds,
                )
                if lease.kind == "REPLAY":
                    await session.rollback()
                    return lease.http_status or 200, lease.response_body or {}

                preview = await OrderService.preview_cancel_items(
                    session, tenant_id, order_id, cancel_inputs
                )
                refund_tx_type = "FULL_REFUND" if preview.is_full_cancel else "PARTIAL_REFUND"

                existing_txs = list(
                    await session.scalars(
                        select(PaymentTransaction)
                        .where(
                            PaymentTransaction.tenant_id == tenant_id,
                            PaymentTransaction.order_id == order_id,
                        )
                        .with_for_update()
                    )
                )
                original_pg_tx_id = next(
                    (
                        tx.pg_transaction_id
                        for tx in existing_txs
                        if tx.tx_type == "CHARGE" and tx.status == "SUCCEEDED"
                    ),
                    None,
                )

                own_pending_tx: PaymentTransaction | None = None
                for tx in existing_txs:
                    if tx.tx_type in ("PARTIAL_REFUND", "FULL_REFUND") and tx.status == "PENDING":
                        if tx.idempotency_key == idempotency_key:
                            own_pending_tx = tx
                        else:
                            raise ConflictError("Another refund attempt is currently in progress")

                if own_pending_tx is None:
                    payment_tx_id = uuid4()
                    session.add(
                        PaymentTransaction(
                            id=payment_tx_id,
                            tenant_id=tenant_id,
                            order_id=order_id,
                            idempotency_key=idempotency_key,
                            tx_type=refund_tx_type,
                            status="PENDING",
                            amount=preview.total_cancel_cash,
                        )
                    )
                else:
                    payment_tx_id = own_pending_tx.id

                refund_cash_amount = preview.total_cancel_cash
                await session.commit()
            except Exception:
                await session.rollback()
                raise

        if refund_cash_amount == 0:
            pg_result = PgResult(succeeded=True, pg_transaction_id=None)
        else:
            try:
                pg_result = await pg_client.refund(
                    idempotency_key=idempotency_key,
                    order_id=order_id,
                    pg_transaction_id=original_pg_tx_id,
                    amount=refund_cash_amount,
                )
            except TimeoutError as exc:
                raise GatewayTimeoutError() from exc

        # Phase 2: 주문·품목 누적치 반영 + 원로트 역순 복원 + 감사 행·복식 원장·멱등 완료 커밋
        async with session_factory() as session:
            try:
                tx = await session.scalar(
                    select(PaymentTransaction)
                    .where(
                        PaymentTransaction.tenant_id == tenant_id,
                        PaymentTransaction.id == payment_tx_id,
                    )
                    .with_for_update()
                )
                if tx is None:
                    raise NotFoundError("Pending refund transaction not found")

                if not pg_result.succeeded:
                    failure_code = pg_result.failure_code or "PG_ERROR"
                    tx.status = "FAILED"
                    tx.failure_code = failure_code
                    err_body = {
                        "code": "PG_GATEWAY_ERROR",
                        "detail": f"Payment gateway refund failed: {failure_code}",
                        "payment_tx_id": str(tx.id),
                    }
                    await complete_idempotency_lease(
                        session,
                        tenant_id=tenant_id,
                        record_id=lease.record_id,
                        expected_attempt_count=lease.attempt_count,
                        final_status="FAILED",
                        http_status=502,
                        response_body=err_body,
                    )
                    await session.commit()
                    return 502, err_body

                summary = await OrderService.apply_cancel_items(
                    session, tenant_id, order_id, cancel_inputs
                )
                refund_item_rows: list[PaymentRefundItem] = []
                detail_items: list[CancelledItemDetail] = []
                for applied in summary.items:
                    await InventoryService.release_allocation(
                        session,
                        tenant_id,
                        ReleaseInventoryRequest(
                            order_item_id=applied.order_item_id,
                            release_qty=applied.cancel_qty,
                            lock_strategy=req.lock_strategy,
                        ),
                    )
                    refund_item_rows.append(
                        PaymentRefundItem(
                            id=uuid4(),
                            tenant_id=tenant_id,
                            payment_tx_id=tx.id,
                            order_item_id=applied.order_item_id,
                            cancelled_qty=applied.cancel_qty,
                            refunded_gross_amount=applied.cancel_gross_amount,
                            refunded_coupon_amount=applied.cancel_coupon_amount,
                            refunded_cash_amount=applied.cancel_cash_amount,
                        )
                    )
                    detail_items.append(
                        CancelledItemDetail(
                            order_item_id=applied.order_item_id,
                            sku=applied.sku,
                            cancelled_qty=applied.cancel_qty,
                            refunded_gross_amount=applied.cancel_gross_amount,
                            refunded_coupon_amount=applied.cancel_coupon_amount,
                            refunded_cash_amount=applied.cancel_cash_amount,
                        )
                    )
                session.add_all(refund_item_rows)

                tx.status = "SUCCEEDED"
                tx.pg_transaction_id = pg_result.pg_transaction_id
                now_utc = datetime.now(UTC)
                settlement_month = resolve_settlement_month_kst(now_utc)
                journal_id = await LedgerService.record_cancel_journal(
                    session,
                    tenant_id=tenant_id,
                    order_id=order_id,
                    payment_tx_id=tx.id,
                    is_full_cancel=summary.is_full_cancel,
                    cancel_gross=summary.total_cancel_gross,
                    cancel_coupon=summary.total_cancel_coupon,
                    cancel_cash=summary.total_cancel_cash,
                    recorded_at=now_utc,
                )
                tx_type_literal = "FULL_REFUND" if summary.is_full_cancel else "PARTIAL_REFUND"
                resp_body = CancelOrderResponse(
                    order_id=order_id,
                    order_status=summary.new_status,
                    payment_tx_id=tx.id,
                    tx_type=tx_type_literal,
                    pg_transaction_id=tx.pg_transaction_id,
                    refunded_gross_amount=summary.total_cancel_gross,
                    refunded_coupon_amount=summary.total_cancel_coupon,
                    refunded_cash_amount=summary.total_cancel_cash,
                    journal_id=journal_id,
                    settlement_month=settlement_month,
                    items=detail_items,
                ).model_dump(mode="json")

                await complete_idempotency_lease(
                    session,
                    tenant_id=tenant_id,
                    record_id=lease.record_id,
                    expected_attempt_count=lease.attempt_count,
                    final_status="COMPLETED",
                    http_status=200,
                    response_body=resp_body,
                )
                await session.commit()
                return 200, resp_body
            except Exception:
                await session.rollback()
                raise

    @staticmethod
    async def list_order_transactions(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
    ) -> list[PaymentTransactionResponse]:
        """테넌트 소속 주문의 결제·환불 트랜잭션 이력을 최신순으로 조회한다."""
        await OrderService.get_order(session, tenant_id, order_id)
        stmt = (
            select(PaymentTransaction)
            .where(
                PaymentTransaction.tenant_id == tenant_id,
                PaymentTransaction.order_id == order_id,
            )
            .order_by(PaymentTransaction.created_at.desc(), PaymentTransaction.id.desc())
        )
        rows = list(await session.scalars(stmt))
        return [PaymentTransactionResponse.model_validate(row) for row in rows]
