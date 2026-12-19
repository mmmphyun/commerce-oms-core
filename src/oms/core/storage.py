import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from starlette.concurrency import run_in_threadpool

from oms.core.config import Settings
from oms.core.exceptions import AppError, StorageTimeoutError, StorageUnavailableError

_NOT_FOUND_ERROR_CODES = frozenset({"404", "NoSuchKey", "NoSuchBucket", "NotFound"})
_NO_SUCH_UPLOAD_ERROR_CODES = frozenset({"404", "NoSuchUpload"})
_BUCKET_EXISTS_ERROR_CODES = frozenset({"BucketAlreadyOwnedByYou", "BucketAlreadyExists"})


@dataclass(frozen=True, slots=True)
class ObjectHeadResult:
    """객체 스토리지 HEAD 조회 결과 메타데이터."""

    etag: str
    content_length: int
    content_type: str | None


@dataclass(frozen=True, slots=True)
class MultipartPart:
    """S3/MinIO Multipart Upload 완료 파트 메타데이터."""

    part_number: int
    etag: str


def normalize_etag(etag: str) -> str:
    """S3/MinIO ETag 헤더의 앞뒤 공백 및 쌍따옴표(")를 제거한다."""
    return etag.strip().strip('"')


class ObjectStorageClient(Protocol):
    """비동기 이벤트 루프를 차단하지 않는 객체 스토리지 클라이언트 계약."""

    async def ensure_bucket(self) -> None: ...

    async def head_object(self, object_key: str) -> ObjectHeadResult | None: ...

    async def generate_presigned_put(
        self,
        object_key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int,
    ) -> str: ...

    async def generate_presigned_get(
        self,
        object_key: str,
        *,
        content_type: str,
        download_filename: str,
        expires_in: int,
    ) -> str: ...

    async def put_object(
        self,
        object_key: str,
        *,
        body: bytes,
        content_type: str,
    ) -> str: ...

    async def create_multipart_upload(
        self,
        object_key: str,
        *,
        content_type: str,
    ) -> str: ...

    async def upload_part(
        self,
        object_key: str,
        *,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> MultipartPart: ...

    async def complete_multipart_upload(
        self,
        object_key: str,
        *,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> str: ...

    async def abort_multipart_upload(
        self,
        object_key: str,
        *,
        upload_id: str,
    ) -> None: ...


def _build_s3_client(settings: Settings, endpoint_url: str) -> Any:
    """SigV4 Path-Style과 명시적 타임아웃을 적용한 동기 boto3 S3 클라이언트를 생성한다.

    Why:
    - boto3 최신 버전은 기본 설정에서 Presigned PUT에 자동 체크섬 파라미터를 주입해
      표준 HTTP 클라이언트의 단순 PUT과 충돌할 수 있으므로 when_required로 제한한다.
    """
    config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        connect_timeout=settings.minio_connect_timeout_seconds,
        read_timeout=settings.minio_read_timeout_seconds,
        retries={"max_attempts": 1},
    )
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=settings.minio_access_key,
        aws_secret_access_key=settings.minio_secret_key,
        region_name=settings.minio_region,
        config=config,
    )


def _extract_error_code_and_status(exc: ClientError) -> tuple[str | None, int | None]:
    response = getattr(exc, "response", {}) or {}
    error_code = response.get("Error", {}).get("Code")
    http_status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return error_code, http_status


def _is_not_found_error(exc: ClientError) -> bool:
    error_code, http_status = _extract_error_code_and_status(exc)
    return error_code in _NOT_FOUND_ERROR_CODES or http_status == 404


def _translate_boto_error(exc: Exception) -> AppError:
    """동기 boto3/botocore 예외를 표준 HTTP 게이트웨이 예외(502/504)로 변환한다."""
    if isinstance(exc, ConnectTimeoutError | ReadTimeoutError):
        return StorageTimeoutError("Object storage request timed out")
    if isinstance(exc, EndpointConnectionError | ClientError | BotoCoreError):
        return StorageUnavailableError("Object storage service is unavailable")
    return StorageUnavailableError("Unexpected object storage failure")


class MinioObjectStorage:
    """이중 엔드포인트 분리 및 run_in_threadpool 격리를 제공하는 MinIO/S3 스토리지 래퍼.

    Constraints:
    - 내부 서버 통신(head_bucket, create_bucket, head_object)은 minio_internal_endpoint를 사용한다.
    - 외부 클라이언트용 Presigned URL 서명은 minio_public_endpoint로 Host 헤더 불일치를 차단한다.
    - 모든 동기 boto3 호출은 워커 스레드 풀로 격리해 FastAPI 이벤트 루프 블로킹을 방지한다.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        internal_client: Any | None = None,
        public_client: Any | None = None,
    ) -> None:
        self._bucket = settings.minio_bucket
        self._internal_client = internal_client or _build_s3_client(
            settings,
            settings.minio_internal_endpoint,
        )
        self._public_client = public_client or _build_s3_client(
            settings,
            settings.minio_public_endpoint,
        )
        self._bucket_ready = False
        self._bucket_lock = asyncio.Lock()

    def _ensure_bucket_sync(self) -> None:
        try:
            self._internal_client.head_bucket(Bucket=self._bucket)
            return
        except ClientError as exc:
            if not _is_not_found_error(exc):
                raise _translate_boto_error(exc) from exc
        except Exception as exc:
            raise _translate_boto_error(exc) from exc

        try:
            self._internal_client.create_bucket(Bucket=self._bucket)
        except ClientError as exc:
            error_code, _ = _extract_error_code_and_status(exc)
            if error_code in _BUCKET_EXISTS_ERROR_CODES:
                return
            raise _translate_boto_error(exc) from exc
        except Exception as exc:
            raise _translate_boto_error(exc) from exc

    async def ensure_bucket(self) -> None:
        """첫 스토리지 사용 시 대상 버킷을 1회 멱등 생성한다(동시 진입 asyncio.Lock 직렬화)."""
        if self._bucket_ready:
            return
        async with self._bucket_lock:
            if self._bucket_ready:
                return
            await run_in_threadpool(self._ensure_bucket_sync)
            self._bucket_ready = True

    def _head_object_sync(self, object_key: str) -> ObjectHeadResult | None:
        try:
            response = self._internal_client.head_object(Bucket=self._bucket, Key=object_key)
        except ClientError as exc:
            if _is_not_found_error(exc):
                return None
            raise _translate_boto_error(exc) from exc
        except Exception as exc:
            raise _translate_boto_error(exc) from exc

        return ObjectHeadResult(
            etag=normalize_etag(str(response.get("ETag", ""))),
            content_length=int(response.get("ContentLength", 0)),
            content_type=response.get("ContentType"),
        )

    async def head_object(self, object_key: str) -> ObjectHeadResult | None:
        """객체 존재 여부와 ETag·바이트·Content-Type을 조회한다(미존재 시 None 반환)."""
        return await run_in_threadpool(self._head_object_sync, object_key)

    def _generate_presigned_put_sync(
        self,
        object_key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int,
    ) -> str:
        try:
            return str(
                self._public_client.generate_presigned_url(
                    "put_object",
                    Params={
                        "Bucket": self._bucket,
                        "Key": object_key,
                        "ContentType": content_type,
                        "ContentLength": content_length,
                    },
                    ExpiresIn=expires_in,
                )
            )
        except Exception as exc:
            raise _translate_boto_error(exc) from exc

    async def generate_presigned_put(
        self,
        object_key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int,
    ) -> str:
        """Content-Type과 Content-Length를 SigV4 서명에 바인딩한 Presigned PUT URL을 발급한다."""
        return await run_in_threadpool(
            self._generate_presigned_put_sync,
            object_key,
            content_type=content_type,
            content_length=content_length,
            expires_in=expires_in,
        )

    def _generate_presigned_get_sync(
        self,
        object_key: str,
        *,
        content_type: str,
        download_filename: str,
        expires_in: int,
    ) -> str:
        disposition = f'attachment; filename="{download_filename}"'
        try:
            return str(
                self._public_client.generate_presigned_url(
                    "get_object",
                    Params={
                        "Bucket": self._bucket,
                        "Key": object_key,
                        "ResponseContentType": content_type,
                        "ResponseContentDisposition": disposition,
                    },
                    ExpiresIn=expires_in,
                )
            )
        except Exception as exc:
            raise _translate_boto_error(exc) from exc

    async def generate_presigned_get(
        self,
        object_key: str,
        *,
        content_type: str,
        download_filename: str,
        expires_in: int,
    ) -> str:
        """attachment 강제 응답 헤더가 서명된 Presigned GET 다운로드 URL을 발급한다."""
        return await run_in_threadpool(
            self._generate_presigned_get_sync,
            object_key,
            content_type=content_type,
            download_filename=download_filename,
            expires_in=expires_in,
        )

    def _put_object_sync(
        self,
        object_key: str,
        *,
        body: bytes,
        content_type: str,
    ) -> str:
        try:
            response = self._internal_client.put_object(
                Bucket=self._bucket,
                Key=object_key,
                Body=body,
                ContentType=content_type,
            )
        except Exception as exc:
            raise _translate_boto_error(exc) from exc
        return normalize_etag(str(response.get("ETag", "")))

    async def put_object(
        self,
        object_key: str,
        *,
        body: bytes,
        content_type: str,
    ) -> str:
        """5MiB 미만 객체를 단일 PUT으로 업로드하고 정규화된 ETag를 반환한다."""
        return await run_in_threadpool(
            self._put_object_sync,
            object_key,
            body=body,
            content_type=content_type,
        )

    def _create_multipart_upload_sync(
        self,
        object_key: str,
        *,
        content_type: str,
    ) -> str:
        try:
            response = self._internal_client.create_multipart_upload(
                Bucket=self._bucket,
                Key=object_key,
                ContentType=content_type,
            )
        except Exception as exc:
            raise _translate_boto_error(exc) from exc
        return str(response["UploadId"])

    async def create_multipart_upload(
        self,
        object_key: str,
        *,
        content_type: str,
    ) -> str:
        """Multipart Upload 세션을 생성하고 UploadId를 반환한다."""
        return await run_in_threadpool(
            self._create_multipart_upload_sync,
            object_key,
            content_type=content_type,
        )

    def _upload_part_sync(
        self,
        object_key: str,
        *,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> MultipartPart:
        try:
            response = self._internal_client.upload_part(
                Bucket=self._bucket,
                Key=object_key,
                UploadId=upload_id,
                PartNumber=part_number,
                Body=body,
            )
        except Exception as exc:
            raise _translate_boto_error(exc) from exc
        return MultipartPart(
            part_number=part_number,
            etag=normalize_etag(str(response.get("ETag", ""))),
        )

    async def upload_part(
        self,
        object_key: str,
        *,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> MultipartPart:
        """Multipart Upload 파트 1개를 전송하고 파트 번호·ETag를 반환한다."""
        return await run_in_threadpool(
            self._upload_part_sync,
            object_key,
            upload_id=upload_id,
            part_number=part_number,
            body=body,
        )

    def _complete_multipart_upload_sync(
        self,
        object_key: str,
        *,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> str:
        multipart_payload = {
            "Parts": [{"PartNumber": part.part_number, "ETag": f'"{part.etag}"'} for part in parts]
        }
        try:
            response = self._internal_client.complete_multipart_upload(
                Bucket=self._bucket,
                Key=object_key,
                UploadId=upload_id,
                MultipartUpload=multipart_payload,
            )
        except Exception as exc:
            raise _translate_boto_error(exc) from exc
        return normalize_etag(str(response.get("ETag", "")))

    async def complete_multipart_upload(
        self,
        object_key: str,
        *,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> str:
        """업로드된 파트 목록을 병합 확정하고 최종 복합 ETag를 반환한다."""
        return await run_in_threadpool(
            self._complete_multipart_upload_sync,
            object_key,
            upload_id=upload_id,
            parts=parts,
        )

    def _abort_multipart_upload_sync(
        self,
        object_key: str,
        *,
        upload_id: str,
    ) -> None:
        try:
            self._internal_client.abort_multipart_upload(
                Bucket=self._bucket,
                Key=object_key,
                UploadId=upload_id,
            )
        except ClientError as exc:
            error_code, http_status = _extract_error_code_and_status(exc)
            # 이미 완료·취소된 UploadId 정리는 멱등 성공으로 간주해 이중 오류를 방지한다.
            if error_code in _NO_SUCH_UPLOAD_ERROR_CODES or http_status == 404:
                return
            raise _translate_boto_error(exc) from exc
        except Exception as exc:
            raise _translate_boto_error(exc) from exc

    async def abort_multipart_upload(
        self,
        object_key: str,
        *,
        upload_id: str,
    ) -> None:
        """실패한 Multipart Upload 세션을 중단해 고아 파트 누적을 방지한다."""
        await run_in_threadpool(
            self._abort_multipart_upload_sync,
            object_key,
            upload_id=upload_id,
        )
