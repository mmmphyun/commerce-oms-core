from uuid import uuid4

from httpx import ASGITransport, AsyncClient

from oms.core.config import Settings
from oms.core.tenant import TenantId
from oms.main import create_app


def _build_tenant_test_app():
    app = create_app(Settings(environment="test"))

    @app.get("/_test-tenant")
    async def read_tenant(tenant_id: TenantId) -> dict[str, str]:
        return {"tenant_id": str(tenant_id)}

    return app


async def test_missing_tenant_header_returns_400() -> None:
    app = _build_tenant_test_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/_test-tenant")

    assert response.status_code == 400
    assert response.json()["code"] == "TENANT_HEADER_MISSING"


async def test_invalid_tenant_header_returns_400() -> None:
    app = _build_tenant_test_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/_test-tenant", headers={"X-Tenant-Id": "not-a-uuid"})

    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_TENANT_ID"


async def test_valid_tenant_header_returns_uuid() -> None:
    app = _build_tenant_test_app()
    tenant_uuid = str(uuid4())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/_test-tenant", headers={"X-Tenant-Id": tenant_uuid})

    assert response.status_code == 200
    assert response.json() == {"tenant_id": tenant_uuid}
