from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from oms.core.config import Settings
from oms.core.exceptions import (
    ConflictError,
    NotFoundError,
    UnprocessableError,
    UploadObjectNotFoundError,
)
from oms.core.models import Tenant
from oms.core.storage import ObjectHeadResult, ObjectStorageClient, normalize_etag
from oms.modules.settlements.models import SettlementFile
from oms.modules.settlements.schemas import (
    CompleteUploadRequest,
    CreateUploadUrlRequest,
    DownloadUrlResponse,
    FileDirectionType,
    SettlementFileResponse,
    UploadUrlResponse,
)


def build_upload_object_key(tenant_id: UUID, settlement_month: str, file_id: UUID) -> str:
    """Path Traversal 차단을 위해 서버가 생성하는 불투명 S3 Object Key를 반환한다."""
    return f"tenants/{tenant_id}/settlements/{settlement_month}/uploads/{file_id}.csv"


def build_download_filename(settlement_month: str, file_id: UUID) -> str:
    """Content-Disposition attachment 응답에 사용할 안전한 CSV 파일명을 생성한다."""
    return f"{settlement_month}_{file_id}.csv"


def normalize_media_type(content_type: str | None) -> str:
    """MIME 타입 문자열에서 charset 등 파라미터를 제거하고 소문자 미디어 타입을 반환한다."""
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def validate_uploaded_object(
    declared_size: int | None,
    declared_content_type: str,
    head: ObjectHeadResult,
    *,
    expected_etag: str | None,
    max_bytes: int,
) -> str | None:
    """MinIO head_object 메타데이터가 발급 시 선언한 제약과 일치하는지 검증한다."""
    if head.content_length < 1 or head.content_length > max_bytes:
        return (
            f"Uploaded object size {head.content_length} is outside allowed range "
            f"(1-{max_bytes} bytes)"
        )
    if declared_size is None or head.content_length != declared_size:
        return (
            f"Uploaded object size mismatch: expected {declared_size}, actual {head.content_length}"
        )
    if not head.etag:
        return "Uploaded object is missing ETag metadata"
    if expected_etag is not None:
        normalized_expected = normalize_etag(expected_etag)
        if not normalized_expected or normalized_expected != head.etag:
            return (
                f"Uploaded object ETag mismatch: expected {normalized_expected}, actual {head.etag}"
            )
    actual_media_type = normalize_media_type(head.content_type)
    expected_media_type = normalize_media_type(declared_content_type)
    if actual_media_type != expected_media_type:
        return (
            f"Uploaded object Content-Type mismatch: expected {expected_media_type}, "
            f"actual {actual_media_type or 'missing'}"
        )
    return None


class SettlementFileService:
    """외부 정산 CSV Presigned 업로드·검증·다운로드 서비스.

    Constraints:
    - 외부 MinIO I/O(ensure_bucket, head_object) 구간 동안 DB 커넥션을 점유하지 않도록
      session_factory를 Phase 1/Phase 2로 분리해 커넥션 풀 고갈을 차단한다.
    """

    @staticmethod
    async def create_upload_url(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        tenant_id: UUID,
        req: CreateUploadUrlRequest,
        storage: ObjectStorageClient,
        settings: Settings,
    ) -> UploadUrlResponse:
        """PENDING 메타데이터를 저장하고 크기·타입이 SigV4 바인딩된 Presigned PUT URL을 발급한다."""
        if req.content_length > settings.settlement_upload_max_bytes:
            raise UnprocessableError(
                f"Upload content_length exceeds maximum allowed bytes "
                f"({settings.settlement_upload_max_bytes})"
            )

        await storage.ensure_bucket()

        file_id = uuid4()
        object_key = build_upload_object_key(tenant_id, req.settlement_month, file_id)

        async with session_factory() as session:
            tenant_exists = await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
            if tenant_exists is None:
                raise NotFoundError("Tenant not found")

            record = SettlementFile(
                id=file_id,
                tenant_id=tenant_id,
                direction="UPLOAD_EXTERNAL",
                settlement_month=req.settlement_month,
                object_key=object_key,
                status="PENDING",
                content_type=req.content_type,
                size_bytes=req.content_length,
            )
            session.add(record)
            await session.commit()
            await session.refresh(record)
            file_resp = SettlementFileResponse.model_validate(record)

        expires_in = settings.presigned_upload_ttl_seconds
        expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
        upload_url = await storage.generate_presigned_put(
            object_key,
            content_type=req.content_type,
            content_length=req.content_length,
            expires_in=expires_in,
        )
        return UploadUrlResponse(
            file=file_resp,
            upload_url=upload_url,
            required_headers={
                "Content-Type": req.content_type,
                "Content-Length": str(req.content_length),
            },
            expires_in_seconds=expires_in,
            expires_at=expires_at,
        )

    @staticmethod
    async def complete_upload(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        tenant_id: UUID,
        file_id: UUID,
        req: CompleteUploadRequest,
        storage: ObjectStorageClient,
        settings: Settings,
    ) -> SettlementFileResponse:
        """MinIO head_object로 실제 크기·ETag·MIME을 검증한 뒤 READY 또는 FAILED로 확정한다."""
        async with session_factory() as session:
            record = await session.scalar(
                select(SettlementFile).where(
                    SettlementFile.tenant_id == tenant_id,
                    SettlementFile.id == file_id,
                )
            )
            if record is None:
                raise NotFoundError("Settlement file not found")
            if record.direction != "UPLOAD_EXTERNAL":
                raise ConflictError("Only external upload files can be completed via this endpoint")
            if record.status == "READY":
                if req.expected_etag is not None and normalize_etag(req.expected_etag) != (
                    record.etag or ""
                ):
                    raise ConflictError("Settlement file already completed with a different ETag")
                return SettlementFileResponse.model_validate(record)
            if record.status == "FAILED":
                raise ConflictError("Failed settlement file cannot be completed")

            object_key = record.object_key
            declared_size = record.size_bytes
            declared_content_type = record.content_type

        head = await storage.head_object(object_key)
        if head is None:
            raise UploadObjectNotFoundError("Uploaded object not found in storage")

        mismatch = validate_uploaded_object(
            declared_size,
            declared_content_type,
            head,
            expected_etag=req.expected_etag,
            max_bytes=settings.settlement_upload_max_bytes,
        )

        async with session_factory() as session:
            locked = await session.scalar(
                select(SettlementFile)
                .where(
                    SettlementFile.tenant_id == tenant_id,
                    SettlementFile.id == file_id,
                )
                .with_for_update()
            )
            if locked is None:
                raise NotFoundError("Settlement file not found")
            if locked.status == "READY":
                if req.expected_etag is not None and normalize_etag(req.expected_etag) != (
                    locked.etag or ""
                ):
                    raise ConflictError("Settlement file already completed with a different ETag")
                return SettlementFileResponse.model_validate(locked)
            if locked.status == "FAILED":
                raise ConflictError("Failed settlement file cannot be completed")

            now = datetime.now(UTC)
            if mismatch is not None:
                locked.status = "FAILED"
                locked.error_message = mismatch
                locked.completed_at = now
                await session.commit()
                raise UnprocessableError(mismatch)

            locked.status = "READY"
            locked.etag = head.etag
            locked.size_bytes = head.content_length
            locked.error_message = None
            locked.completed_at = now
            await session.commit()
            await session.refresh(locked)
            return SettlementFileResponse.model_validate(locked)

    @staticmethod
    async def create_download_url(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        tenant_id: UUID,
        file_id: UUID,
        storage: ObjectStorageClient,
        settings: Settings,
    ) -> DownloadUrlResponse:
        """READY 상태 파일에 대해 Content-Disposition attachment가 서명된 GET URL을 발급한다."""
        async with session_factory() as session:
            record = await session.scalar(
                select(SettlementFile).where(
                    SettlementFile.tenant_id == tenant_id,
                    SettlementFile.id == file_id,
                )
            )
            if record is None:
                raise NotFoundError("Settlement file not found")
            if record.status != "READY":
                raise ConflictError("Settlement file is not ready for download")
            file_resp = SettlementFileResponse.model_validate(record)

        expires_in = settings.presigned_download_ttl_seconds
        expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
        download_url = await storage.generate_presigned_get(
            file_resp.object_key,
            content_type=file_resp.content_type,
            download_filename=build_download_filename(file_resp.settlement_month, file_resp.id),
            expires_in=expires_in,
        )
        return DownloadUrlResponse(
            file=file_resp,
            download_url=download_url,
            expires_in_seconds=expires_in,
            expires_at=expires_at,
        )

    @staticmethod
    async def list_files(
        session: AsyncSession,
        tenant_id: UUID,
        *,
        settlement_month: str | None = None,
        direction: FileDirectionType | None = None,
    ) -> list[SettlementFileResponse]:
        """테넌트 소속 정산 파일 목록을 최신 생성 순으로 조회한다."""
        stmt = select(SettlementFile).where(SettlementFile.tenant_id == tenant_id)
        if settlement_month is not None:
            stmt = stmt.where(SettlementFile.settlement_month == settlement_month)
        if direction is not None:
            stmt = stmt.where(SettlementFile.direction == direction)
        stmt = stmt.order_by(SettlementFile.created_at.desc(), SettlementFile.id.desc())
        rows = list(await session.scalars(stmt))
        return [SettlementFileResponse.model_validate(row) for row in rows]
