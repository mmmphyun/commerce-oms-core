import json
from uuid import UUID

from fastapi import APIRouter, Header, Request, Response, status

from oms.core.config import Settings, get_settings
from oms.core.db import DbSession
from oms.core.exceptions import UnprocessableError
from oms.core.tenant import TenantId
from oms.modules.orders.adapters import get_adapter, normalize_channel
from oms.modules.orders.schemas import OrderIngestResponse, OrderResponse
from oms.modules.orders.service import OrderService
from oms.modules.orders.webhook_auth import verify_webhook_signature

router = APIRouter(prefix="/api/v1/orders", tags=["orders"])


@router.post("/ingest/{channel}", response_model=OrderIngestResponse)
async def ingest_channel_order(
    channel: str,
    request: Request,
    response: Response,
    tenant_id: TenantId,
    db: DbSession,
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
) -> OrderIngestResponse:
    """판매 채널 주문 웹훅을 서명 검증 후 공통 주문으로 정규화·멱등 적재한다."""
    channel_type = normalize_channel(channel)
    raw_body = await request.body()
    settings: Settings = getattr(request.app.state, "settings", None) or get_settings()
    verify_webhook_signature(channel_type, raw_body, x_webhook_signature, settings)

    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UnprocessableError("Webhook body must be valid UTF-8 JSON") from exc

    if not isinstance(payload, dict):
        raise UnprocessableError("Webhook JSON payload must be an object")

    adapter = get_adapter(channel_type)
    normalized = adapter.parse(payload)
    order, is_duplicate = await OrderService.ingest_order(db, tenant_id, normalized, payload)
    response.status_code = status.HTTP_200_OK if is_duplicate else status.HTTP_201_CREATED
    return OrderIngestResponse(is_duplicate=is_duplicate, order=order)


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> OrderResponse:
    """테넌트 소속 단일 주문을 품목 상세와 함께 조회한다."""
    return await OrderService.get_order(db, tenant_id, order_id)
