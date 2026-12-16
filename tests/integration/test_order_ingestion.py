import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.config import Settings, get_settings
from oms.main import create_app
from oms.modules.orders.webhook_auth import compute_webhook_signature


@pytest.fixture
async def api_client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """실제 PostgreSQL에 연결된 FastAPI lifespan 컨텍스트와 AsyncClient를 제공한다."""
    del db_session  # TRUNCATE 격리 픽스처 선행 보장
    app = create_app(get_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _create_tenant(session: AsyncSession, code: str) -> UUID:
    tenant_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Tenant {code}"},
    )
    await session.commit()
    return tenant_id


def _signed_headers(
    tenant_id: UUID,
    secret: str,
    payload: dict[str, Any],
) -> tuple[bytes, dict[str, str]]:
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = compute_webhook_signature(secret, raw_body)
    return raw_body, {
        "X-Tenant-Id": str(tenant_id),
        "X-Webhook-Signature": signature,
        "Content-Type": "application/json",
    }


async def test_ingest_all_three_channels_and_get_order(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    settings: Settings = get_settings()
    tenant_id = await _create_tenant(db_session, "multi-ch")

    coupang_payload = {
        "orderId": "CP-001",
        "orderedAt": "2026-12-16T09:00:00+09:00",
        "discount": {"couponCode": "CP5000", "couponAmount": 5000},
        "orderItems": [
            {
                "vendorItemId": "SKU-ITEM-A",
                "vendorItemName": "상품A",
                "shippingCount": 1,
                "salesPrice": 10000,
            },
            {
                "vendorItemId": "SKU-ITEM-B",
                "vendorItemName": "상품B",
                "shippingCount": 1,
                "salesPrice": 10000,
            },
            {
                "vendorItemId": "SKU-ITEM-C",
                "vendorItemName": "상품C",
                "shippingCount": 1,
                "salesPrice": 10000,
            },
        ],
    }
    raw_body, headers = _signed_headers(tenant_id, settings.webhook_secret_coupang, coupang_payload)
    res = await api_client.post("/api/v1/orders/ingest/coupang", content=raw_body, headers=headers)
    assert res.status_code == 201
    body = res.json()
    assert body["is_duplicate"] is False
    assert body["order"]["gross_amount"] == 30000
    assert body["order"]["coupon_discount_amount"] == 5000
    assert body["order"]["net_amount"] == 25000
    assert "raw_payload" not in body["order"]
    allocated = sorted(item["allocated_coupon_amount"] for item in body["order"]["items"])
    assert allocated == [1666, 1667, 1667]

    order_id = body["order"]["id"]
    get_res = await api_client.get(
        f"/api/v1/orders/{order_id}",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert get_res.status_code == 200
    assert get_res.json()["external_order_id"] == "CP-001"

    raw_stored = await db_session.scalar(
        text("SELECT raw_payload->>'orderId' FROM orders WHERE id = :oid"),
        {"oid": UUID(order_id)},
    )
    assert raw_stored == "CP-001"

    smartstore_payload = {
        "order": {"orderId": "SS-001", "paymentDate": "2026-12-16T09:10:00+09:00"},
        "coupon": {"code": None, "discountPrice": 0},
        "productOrders": [
            {
                "sellerProductCode": "SKU-ITEM-D",
                "productName": "상품D",
                "quantity": 2,
                "unitPrice": 12000,
            }
        ],
    }
    ss_body, ss_headers = _signed_headers(
        tenant_id, settings.webhook_secret_smartstore, smartstore_payload
    )
    ss_res = await api_client.post(
        "/api/v1/orders/ingest/smartstore", content=ss_body, headers=ss_headers
    )
    assert ss_res.status_code == 201
    assert ss_res.json()["order"]["net_amount"] == 24000

    own_payload = {
        "external_order_id": "OWN-001",
        "ordered_at": "2026-12-16T00:15:00Z",
        "coupon_code": "OWN1000",
        "coupon_discount_amount": 1000,
        "items": [{"sku": "SKU-ITEM-E", "name": "상품E", "qty": 1, "price": 15000}],
    }
    own_body, own_headers = _signed_headers(
        tenant_id, settings.webhook_secret_own_mall, own_payload
    )
    own_res = await api_client.post(
        "/api/v1/orders/ingest/own_mall", content=own_body, headers=own_headers
    )
    assert own_res.status_code == 201
    assert own_res.json()["order"]["net_amount"] == 14000


async def test_duplicate_webhook_sequential_and_concurrent_idempotency(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    settings: Settings = get_settings()
    tenant_id = await _create_tenant(db_session, "dup-ch")
    payload = {
        "external_order_id": "OWN-DUP-1",
        "ordered_at": "2026-12-16T00:20:00Z",
        "coupon_discount_amount": 500,
        "items": [{"sku": "SKU-1", "name": "상품1", "qty": 1, "price": 5000}],
    }
    raw_body, headers = _signed_headers(tenant_id, settings.webhook_secret_own_mall, payload)

    res_a, res_b = await asyncio.gather(
        api_client.post("/api/v1/orders/ingest/own_mall", content=raw_body, headers=headers),
        api_client.post("/api/v1/orders/ingest/own_mall", content=raw_body, headers=headers),
    )
    statuses = sorted([res_a.status_code, res_b.status_code])
    assert statuses == [200, 201]
    assert res_a.json()["order"]["id"] == res_b.json()["order"]["id"]

    res_seq = await api_client.post(
        "/api/v1/orders/ingest/own_mall", content=raw_body, headers=headers
    )
    assert res_seq.status_code == 200
    assert res_seq.json()["is_duplicate"] is True

    count = await db_session.scalar(
        text("SELECT COUNT(*) FROM orders WHERE tenant_id = :tid"),
        {"tid": tenant_id},
    )
    assert count == 1


async def test_invalid_hmac_and_excess_coupon_and_cross_tenant_isolation(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    settings: Settings = get_settings()
    tenant_a = await _create_tenant(db_session, "tenant-alpha")
    tenant_b = await _create_tenant(db_session, "tenant-beta")

    payload = {
        "external_order_id": "OWN-SEC-1",
        "ordered_at": "2026-12-16T00:25:00Z",
        "coupon_discount_amount": 1000,
        "items": [{"sku": "SKU-1", "name": "상품1", "qty": 1, "price": 10000}],
    }
    raw_body, valid_headers = _signed_headers(tenant_a, settings.webhook_secret_own_mall, payload)

    # 1) HMAC 서명 누락 및 위조 -> 401
    missing_sig_res = await api_client.post(
        "/api/v1/orders/ingest/own_mall",
        content=raw_body,
        headers={"X-Tenant-Id": str(tenant_a), "Content-Type": "application/json"},
    )
    assert missing_sig_res.status_code == 401

    tampered_res = await api_client.post(
        "/api/v1/orders/ingest/own_mall",
        content=raw_body.replace(b"10000", b"90000"),
        headers=valid_headers,
    )
    assert tampered_res.status_code == 401

    # 2) 쿠폰 초과 페이로드 -> 422
    bad_coupon_payload = {
        "external_order_id": "OWN-BAD-COUPON",
        "ordered_at": "2026-12-16T00:25:00Z",
        "coupon_discount_amount": 15000,
        "items": [{"sku": "SKU-1", "name": "상품1", "qty": 1, "price": 10000}],
    }
    bad_body, bad_headers = _signed_headers(
        tenant_a, settings.webhook_secret_own_mall, bad_coupon_payload
    )
    bad_res = await api_client.post(
        "/api/v1/orders/ingest/own_mall", content=bad_body, headers=bad_headers
    )
    assert bad_res.status_code == 422

    # 3) 정상 적재 후 타 테넌트 조회 격리 -> 404
    ok_res = await api_client.post(
        "/api/v1/orders/ingest/own_mall", content=raw_body, headers=valid_headers
    )
    assert ok_res.status_code == 201
    order_id = ok_res.json()["order"]["id"]

    cross_res = await api_client.get(
        f"/api/v1/orders/{order_id}",
        headers={"X-Tenant-Id": str(tenant_b)},
    )
    assert cross_res.status_code == 404
