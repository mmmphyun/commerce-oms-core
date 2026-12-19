from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from oms.core.config import Settings, get_settings
from oms.core.db import create_engine_from_settings, create_session_factory
from oms.core.exceptions import register_exception_handlers
from oms.core.storage import MinioObjectStorage, ObjectStorageClient
from oms.modules.inventory.router import router as inventory_router
from oms.modules.orders.router import router as orders_router
from oms.modules.payments.pg_client import AsyncMockPgClient, PaymentGatewayClient
from oms.modules.payments.router import router as payments_router
from oms.modules.settlements.router import router as settlements_router


class HealthResponse(BaseModel):
    """서비스 헬스체크 응답 스키마."""

    model_config = ConfigDict(frozen=True)

    status: str
    service: str
    environment: str


def create_app(
    settings: Settings | None = None,
    pg_client: PaymentGatewayClient | None = None,
    storage_client: ObjectStorageClient | None = None,
) -> FastAPI:
    """FastAPI 애플리케이션 인스턴스를 생성한다."""
    resolved = settings or get_settings()
    resolved_pg = pg_client or AsyncMockPgClient()
    resolved_storage = storage_client or MinioObjectStorage(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine_from_settings(resolved)
        app.state.settings = resolved
        app.state.pg_client = resolved_pg
        app.state.storage_client = resolved_storage
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title=resolved.app_name, version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.pg_client = resolved_pg
    app.state.storage_client = resolved_storage
    register_exception_handlers(app)
    app.include_router(orders_router)
    app.include_router(inventory_router)
    app.include_router(payments_router)
    app.include_router(settlements_router)

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        # DB I/O를 분리해 스토리지·DB 지연 시에도 이벤트 루프 생존 여부를 독립 계측한다.
        return HealthResponse(
            status="ok",
            service=resolved.app_name,
            environment=resolved.environment,
        )

    return app


app = create_app()
