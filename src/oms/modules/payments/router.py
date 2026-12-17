from uuid import UUID

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from oms.core.config import Settings, get_settings
from oms.core.db import DbSession
from oms.core.tenant import TenantId
from oms.modules.payments.idempotency import validate_idempotency_key
from oms.modules.payments.pg_client import PaymentGatewayClient
from oms.modules.payments.schemas import (
    CancelOrderRequest,
    CancelOrderResponse,
    ChargeOrderRequest,
    ChargeOrderResponse,
    PaymentTransactionResponse,
)
from oms.modules.payments.service import PaymentService

router = APIRouter(prefix="/api/v1/payments", tags=["payments"])


@router.post(
    "/orders/{order_id}/charge",
    response_model=ChargeOrderResponse,
    status_code=201,
)
async def charge_order(
    order_id: UUID,
    payload: ChargeOrderRequest,
    request: Request,
    tenant_id: TenantId,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    """2-Phase 멱등성 보장으로 주문 재고 선할당·결제 승인·원장 분개를 처리한다."""
    validated_key = validate_idempotency_key(idempotency_key)
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    pg_client: PaymentGatewayClient = request.app.state.pg_client
    settings: Settings = getattr(request.app.state, "settings", None) or get_settings()

    http_status, body = await PaymentService.charge_order(
        session_factory,
        tenant_id=tenant_id,
        order_id=order_id,
        idempotency_key=validated_key,
        req=payload,
        pg_client=pg_client,
        lease_seconds=settings.idempotency_lease_seconds,
    )
    return JSONResponse(status_code=http_status, content=body)


@router.post(
    "/orders/{order_id}/cancel",
    response_model=CancelOrderResponse,
)
async def cancel_order(
    order_id: UUID,
    payload: CancelOrderRequest,
    request: Request,
    tenant_id: TenantId,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    """2-Phase 멱등성 보장으로 부분·전액 취소, 원로트 복원 및 취소 분개를 처리한다."""
    validated_key = validate_idempotency_key(idempotency_key)
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    pg_client: PaymentGatewayClient = request.app.state.pg_client
    settings: Settings = getattr(request.app.state, "settings", None) or get_settings()

    http_status, body = await PaymentService.cancel_order(
        session_factory,
        tenant_id=tenant_id,
        order_id=order_id,
        idempotency_key=validated_key,
        req=payload,
        pg_client=pg_client,
        lease_seconds=settings.idempotency_lease_seconds,
    )
    return JSONResponse(status_code=http_status, content=body)


@router.get(
    "/orders/{order_id}/transactions",
    response_model=list[PaymentTransactionResponse],
)
async def list_order_transactions(
    order_id: UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> list[PaymentTransactionResponse]:
    """테넌트 소속 주문의 결제·환불 트랜잭션 이력을 조회한다."""
    return await PaymentService.list_order_transactions(db, tenant_id, order_id)
