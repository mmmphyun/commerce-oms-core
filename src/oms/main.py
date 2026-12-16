from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from oms.core.config import Settings, get_settings


class HealthResponse(BaseModel):
    """서비스 헬스체크 응답 스키마."""

    model_config = ConfigDict(frozen=True)

    status: str
    service: str
    environment: str


def create_app(settings: Settings | None = None) -> FastAPI:
    """FastAPI 애플리케이션 인스턴스를 생성한다."""
    resolved = settings or get_settings()
    app = FastAPI(title=resolved.app_name, version="0.1.0")

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            service=resolved.app_name,
            environment=resolved.environment,
        )

    return app


app = create_app()
