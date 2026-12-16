from httpx import ASGITransport, AsyncClient

from oms.core.config import Settings
from oms.main import create_app


async def test_health_endpoint_returns_ok() -> None:
    app = create_app(Settings(environment="test"))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "commerce-oms-core",
        "environment": "test",
    }


def test_settings_defaults_enforce_pool_and_endpoint_boundary() -> None:
    settings = Settings()

    assert settings.db_pool_size == 20
    assert settings.db_max_overflow == 30
    assert settings.db_pool_timeout == 30
    assert hasattr(settings, "minio_internal_endpoint")
    assert hasattr(settings, "minio_public_endpoint")
