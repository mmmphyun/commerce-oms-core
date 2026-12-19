from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from oms.core.config import Settings, get_settings
from oms.core.db import DbSession
from oms.core.storage import ObjectStorageClient
from oms.core.tenant import TenantId
from oms.modules.settlements.exporter import MonthlyLedgerExporter
from oms.modules.settlements.file_service import SettlementFileService
from oms.modules.settlements.schemas import (
    SETTLEMENT_MONTH_PATTERN,
    CompleteUploadRequest,
    CreateUploadUrlRequest,
    DownloadUrlResponse,
    ExportMonthlyRequest,
    ExportMonthlyResponse,
    FileDirectionType,
    SettlementFileResponse,
    UploadUrlResponse,
)

router = APIRouter(prefix="/api/v1/settlements", tags=["settlements"])


def _resolve_runtime_deps(
    request: Request,
) -> tuple[async_sessionmaker[AsyncSession], ObjectStorageClient, Settings]:
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    storage_client: ObjectStorageClient = request.app.state.storage_client
    settings: Settings = getattr(request.app.state, "settings", None) or get_settings()
    return session_factory, storage_client, settings


@router.post(
    "/files/upload-url",
    response_model=UploadUrlResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_upload_url(
    payload: CreateUploadUrlRequest,
    request: Request,
    tenant_id: TenantId,
) -> UploadUrlResponse:
    """외부 정산 CSV 직접 업로드를 위한 Presigned PUT URL을 발급한다."""
    session_factory, storage_client, settings = _resolve_runtime_deps(request)
    return await SettlementFileService.create_upload_url(
        session_factory,
        tenant_id=tenant_id,
        req=payload,
        storage=storage_client,
        settings=settings,
    )


@router.post(
    "/files/{file_id}/complete",
    response_model=SettlementFileResponse,
)
async def complete_upload(
    file_id: UUID,
    request: Request,
    tenant_id: TenantId,
    payload: Annotated[CompleteUploadRequest | None, Body()] = None,
) -> SettlementFileResponse:
    """MinIO head_object 메타데이터를 검증해 업로드 파일을 READY 또는 FAILED로 확정한다."""
    session_factory, storage_client, settings = _resolve_runtime_deps(request)
    return await SettlementFileService.complete_upload(
        session_factory,
        tenant_id=tenant_id,
        file_id=file_id,
        req=payload or CompleteUploadRequest(),
        storage=storage_client,
        settings=settings,
    )


@router.get(
    "/files/{file_id}/download-url",
    response_model=DownloadUrlResponse,
)
async def create_download_url(
    file_id: UUID,
    request: Request,
    tenant_id: TenantId,
) -> DownloadUrlResponse:
    """READY 상태 정산 파일의 attachment 강제 Presigned GET 다운로드 URL을 발급한다."""
    session_factory, storage_client, settings = _resolve_runtime_deps(request)
    return await SettlementFileService.create_download_url(
        session_factory,
        tenant_id=tenant_id,
        file_id=file_id,
        storage=storage_client,
        settings=settings,
    )


@router.get(
    "/files",
    response_model=list[SettlementFileResponse],
)
async def list_files(
    tenant_id: TenantId,
    db: DbSession,
    settlement_month: Annotated[str | None, Query(pattern=SETTLEMENT_MONTH_PATTERN)] = None,
    direction: Annotated[FileDirectionType | None, Query()] = None,
) -> list[SettlementFileResponse]:
    """테넌트 소속 정산 파일 메타데이터 목록을 조회한다."""
    return await SettlementFileService.list_files(
        db,
        tenant_id,
        settlement_month=settlement_month,
        direction=direction,
    )


@router.post(
    "/exports/monthly",
    response_model=ExportMonthlyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def export_monthly_ledger(
    payload: ExportMonthlyRequest,
    request: Request,
    tenant_id: TenantId,
) -> ExportMonthlyResponse:
    """월별 정산 원장을 O(chunk) 스트리밍으로 MinIO에 불변 CSV 스냅샷으로 저장한다."""
    session_factory, storage_client, settings = _resolve_runtime_deps(request)
    return await MonthlyLedgerExporter.export_monthly_csv(
        session_factory,
        tenant_id=tenant_id,
        settlement_month=payload.settlement_month,
        storage=storage_client,
        settings=settings,
    )
