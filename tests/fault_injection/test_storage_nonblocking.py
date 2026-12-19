import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient

from oms.core.config import Settings
from oms.core.storage import MinioObjectStorage
from oms.main import create_app
from oms.modules.settlements.models import SettlementFile


class _SlowSyncBotoClient:
    """이벤트 루프 블로킹 여부를 검증하기 위해 동기 sleep(1.0s)을 주입한 boto3 스텁."""

    def __init__(self, *, sleep_seconds: float = 1.0, bucket_exists: bool = True) -> None:
        self.sleep_seconds = sleep_seconds
        self.bucket_exists = bucket_exists

    def head_bucket(self, *, Bucket: str) -> None:
        del Bucket
        time.sleep(self.sleep_seconds)

    def create_bucket(self, *, Bucket: str) -> None:
        del Bucket

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        del Bucket, Key
        time.sleep(self.sleep_seconds)
        return {
            "ETag": '"slow-etag-123"',
            "ContentLength": 64,
            "ContentType": "text/csv",
        }

    def generate_presigned_url(
        self,
        client_method: str,
        *,
        Params: dict[str, object],
        ExpiresIn: int,
    ) -> str:
        del client_method, ExpiresIn
        return f"http://localhost:9000/{Params['Bucket']}/{Params['Key']}?X-Amz-Signature=stub"


class _FakeSession:
    def __init__(self, *, file_record: SettlementFile | None, tenant_id: UUID) -> None:
        self._file_record = file_record
        self._tenant_id = tenant_id
        self._added: list[SettlementFile] = []

    async def scalar(self, stmt: object) -> object:
        stmt_text = str(stmt)
        if "FROM tenants" in stmt_text:
            return self._tenant_id
        return self._file_record

    def add(self, obj: SettlementFile) -> None:
        self._added.append(obj)

    async def commit(self) -> None:
        return None

    async def refresh(self, obj: SettlementFile) -> None:
        if obj.created_at is None:
            obj.created_at = datetime.now(UTC)


def _fake_session_factory(
    *,
    file_record: SettlementFile | None,
    tenant_id: UUID,
) -> object:
    @asynccontextmanager
    async def _factory() -> AsyncIterator[_FakeSession]:
        yield _FakeSession(file_record=file_record, tenant_id=tenant_id)

    return _factory


async def test_complete_upload_1s_blocking_boto_does_not_block_health() -> None:
    tenant_id = uuid4()
    file_id = uuid4()
    record = SettlementFile(
        id=file_id,
        tenant_id=tenant_id,
        direction="UPLOAD_EXTERNAL",
        settlement_month="2026-12",
        object_key=f"tenants/{tenant_id}/settlements/2026-12/uploads/{file_id}.csv",
        status="PENDING",
        content_type="text/csv",
        size_bytes=64,
        created_at=datetime.now(UTC),
    )
    settings = Settings(environment="test")
    slow_boto = _SlowSyncBotoClient(sleep_seconds=1.0)
    storage = MinioObjectStorage(settings, internal_client=slow_boto, public_client=slow_boto)
    app = create_app(settings, storage_client=storage)
    app.state.session_factory = _fake_session_factory(file_record=record, tenant_id=tenant_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        started = time.perf_counter()
        complete_task = asyncio.create_task(
            client.post(
                f"/api/v1/settlements/files/{file_id}/complete",
                headers={"X-Tenant-Id": str(tenant_id)},
                json={},
            )
        )
        await asyncio.sleep(0.05)

        health_latencies: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            health_resp = await client.get("/health")
            elapsed = time.perf_counter() - t0
            assert health_resp.status_code == 200
            health_latencies.append(elapsed)

        complete_resp = await complete_task
        total_elapsed = time.perf_counter() - started

    assert complete_resp.status_code == 200
    assert complete_resp.json()["status"] == "READY"
    assert total_elapsed >= 0.95
    assert max(health_latencies) < 0.05


async def test_create_upload_url_1s_blocking_ensure_bucket_does_not_block_health() -> None:
    tenant_id = uuid4()
    settings = Settings(environment="test")
    slow_boto = _SlowSyncBotoClient(sleep_seconds=1.0)
    storage = MinioObjectStorage(settings, internal_client=slow_boto, public_client=slow_boto)
    app = create_app(settings, storage_client=storage)
    app.state.session_factory = _fake_session_factory(file_record=None, tenant_id=tenant_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        started = time.perf_counter()
        upload_task = asyncio.create_task(
            client.post(
                "/api/v1/settlements/files/upload-url",
                headers={"X-Tenant-Id": str(tenant_id)},
                json={
                    "settlement_month": "2026-12",
                    "content_length": 64,
                    "content_type": "text/csv",
                },
            )
        )
        await asyncio.sleep(0.05)

        health_latencies: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            health_resp = await client.get("/health")
            elapsed = time.perf_counter() - t0
            assert health_resp.status_code == 200
            health_latencies.append(elapsed)

        upload_resp = await upload_task
        total_elapsed = time.perf_counter() - started

    assert upload_resp.status_code == 201
    assert upload_resp.json()["file"]["status"] == "PENDING"
    assert total_elapsed >= 0.95
    assert max(health_latencies) < 0.05
