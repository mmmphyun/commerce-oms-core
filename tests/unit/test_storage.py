from urllib.parse import parse_qs, urlparse

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from oms.core.config import Settings
from oms.core.exceptions import StorageTimeoutError, StorageUnavailableError
from oms.core.storage import MinioObjectStorage, ObjectHeadResult, normalize_etag


def _client_error(code: str, status_code: int) -> ClientError:
    return ClientError(
        error_response={
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status_code},
        },
        operation_name="TestOperation",
    )


class _StubInternalClient:
    def __init__(self) -> None:
        self.head_bucket_calls = 0
        self.create_bucket_calls = 0
        self.head_bucket_error: Exception | None = None
        self.create_bucket_error: Exception | None = None
        self.head_object_response: dict[str, object] | None = None
        self.head_object_error: Exception | None = None

    def head_bucket(self, *, Bucket: str) -> None:
        del Bucket
        self.head_bucket_calls += 1
        if self.head_bucket_error is not None:
            raise self.head_bucket_error

    def create_bucket(self, *, Bucket: str) -> None:
        del Bucket
        self.create_bucket_calls += 1
        if self.create_bucket_error is not None:
            raise self.create_bucket_error

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        del Bucket, Key
        if self.head_object_error is not None:
            raise self.head_object_error
        return self.head_object_response or {}


def test_normalize_etag_strips_quotes_and_whitespace() -> None:
    assert normalize_etag(' "abc123def" ') == "abc123def"
    assert normalize_etag("plain-etag") == "plain-etag"


async def test_presigned_urls_use_public_endpoint_and_enforce_headers() -> None:
    settings = Settings(
        minio_internal_endpoint="http://minio-internal:9000",
        minio_public_endpoint="http://public.example:9000",
        minio_bucket="oms-settlements",
    )
    storage = MinioObjectStorage(settings)
    key = "tenants/11111111-1111-1111-1111-111111111111/settlements/2026-12/uploads/f1.csv"

    put_url = await storage.generate_presigned_put(
        key,
        content_type="text/csv",
        content_length=128,
        expires_in=300,
    )
    parsed_put = urlparse(put_url)
    put_qs = parse_qs(parsed_put.query)

    assert parsed_put.scheme == "http"
    assert parsed_put.netloc == "public.example:9000"
    assert parsed_put.path == f"/oms-settlements/{key}"
    assert put_qs["X-Amz-Expires"] == ["300"]
    assert put_qs["X-Amz-SignedHeaders"] == ["content-length;content-type;host"]
    assert not any(param.startswith("x-amz-checksum-") for param in put_qs)

    get_url = await storage.generate_presigned_get(
        key,
        content_type="text/csv",
        download_filename="2026-12_f1.csv",
        expires_in=300,
    )
    parsed_get = urlparse(get_url)
    get_qs = parse_qs(parsed_get.query)

    assert parsed_get.netloc == "public.example:9000"
    assert parsed_get.path == f"/oms-settlements/{key}"
    assert get_qs["response-content-type"] == ["text/csv"]
    assert get_qs["response-content-disposition"] == ['attachment; filename="2026-12_f1.csv"']
    assert get_qs["X-Amz-Expires"] == ["300"]


async def test_ensure_bucket_creates_when_missing_and_caches_ready_state() -> None:
    stub = _StubInternalClient()
    stub.head_bucket_error = _client_error("NoSuchBucket", 404)
    storage = MinioObjectStorage(Settings(), internal_client=stub, public_client=stub)

    await storage.ensure_bucket()
    await storage.ensure_bucket()

    assert stub.head_bucket_calls == 1
    assert stub.create_bucket_calls == 1


async def test_ensure_bucket_ignores_bucket_already_owned_race() -> None:
    stub = _StubInternalClient()
    stub.head_bucket_error = _client_error("404", 404)
    stub.create_bucket_error = _client_error("BucketAlreadyOwnedByYou", 409)
    storage = MinioObjectStorage(Settings(), internal_client=stub, public_client=stub)

    await storage.ensure_bucket()
    await storage.ensure_bucket()

    assert stub.head_bucket_calls == 1
    assert stub.create_bucket_calls == 1


async def test_head_object_parses_result_and_maps_errors() -> None:
    stub = _StubInternalClient()
    stub.head_object_response = {
        "ETag": '"deadbeef01"',
        "ContentLength": 256,
        "ContentType": "text/csv; charset=utf-8",
    }
    storage = MinioObjectStorage(Settings(), internal_client=stub, public_client=stub)

    result = await storage.head_object("tenants/t/file.csv")
    assert result == ObjectHeadResult(
        etag="deadbeef01",
        content_length=256,
        content_type="text/csv; charset=utf-8",
    )

    stub.head_object_error = _client_error("NoSuchKey", 404)
    assert await storage.head_object("tenants/t/missing.csv") is None

    stub.head_object_error = ReadTimeoutError(endpoint_url="http://localhost:9000")
    with pytest.raises(StorageTimeoutError):
        await storage.head_object("tenants/t/timeout.csv")

    stub.head_object_error = _client_error("InternalError", 500)
    with pytest.raises(StorageUnavailableError):
        await storage.head_object("tenants/t/error.csv")
