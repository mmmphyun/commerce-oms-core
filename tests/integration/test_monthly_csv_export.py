import csv
import io
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.config import Settings, get_settings
from oms.core.exceptions import StorageUnavailableError
from oms.core.storage import MinioObjectStorage, MultipartPart, ObjectHeadResult
from oms.main import create_app
from oms.modules.settlements.exporter import CSV_HEADERS


@pytest.fixture
async def export_client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """실제 PostgreSQL과 MinIO에 연결된 FastAPI 테스트 클라이언트를 제공한다."""
    del db_session
    app = create_app(get_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _seed_tenant_order_and_tx(session: AsyncSession, code: str) -> tuple[UUID, UUID, UUID]:
    tenant_id = uuid4()
    order_id = uuid4()
    tx_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Tenant {code}"},
    )
    await session.execute(
        text(
            """
            INSERT INTO orders (
                id, tenant_id, channel, external_order_id, status,
                gross_amount, coupon_discount_amount, net_amount,
                raw_payload, ordered_at
            ) VALUES (
                :id, :tenant_id, 'OWN_MALL', :ext_id, 'PAID',
                10000, 0, 10000, CAST('{"source":"export-test"}' AS jsonb), :ordered_at
            )
            """
        ),
        {
            "id": order_id,
            "tenant_id": tenant_id,
            "ext_id": f"EXT-{code}-{uuid4().hex[:8]}",
            "ordered_at": datetime.now(UTC),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO payment_transactions (
                id, tenant_id, order_id, idempotency_key, tx_type, status, amount
            ) VALUES (
                :id, :tenant_id, :order_id, :idem_key, 'CHARGE', 'SUCCEEDED', 10000
            )
            """
        ),
        {
            "id": tx_id,
            "tenant_id": tenant_id,
            "order_id": order_id,
            "idem_key": f"idem-{code}-{uuid4().hex[:8]}",
        },
    )
    await session.commit()
    return tenant_id, order_id, tx_id


async def _seed_balanced_journals(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    order_id: UUID,
    payment_tx_id: UUID,
    settlement_month: str,
    journal_count: int,
    amount: int = 10000,
) -> None:
    await session.execute(
        text(
            """
            WITH journals AS (
                SELECT gen_random_uuid() AS journal_id
                FROM generate_series(1, :journal_count)
            )
            INSERT INTO settlement_ledger (
                tenant_id, journal_id, order_id, payment_tx_id,
                event_type, account_code, entry_side, amount, settlement_month
            )
            SELECT
                :tenant_id,
                j.journal_id,
                :order_id,
                :payment_tx_id,
                'PAYMENT_CAPTURED',
                sides.account_code,
                sides.entry_side,
                :amount,
                :settlement_month
            FROM journals AS j
            CROSS JOIN (
                VALUES
                    ('PG_RECEIVABLE', 'DEBIT'),
                    ('SALES_REVENUE', 'CREDIT')
            ) AS sides(account_code, entry_side)
            """
        ),
        {
            "tenant_id": tenant_id,
            "order_id": order_id,
            "payment_tx_id": payment_tx_id,
            "settlement_month": settlement_month,
            "journal_count": journal_count,
            "amount": amount,
        },
    )
    await session.commit()


class _FailingPartStorage:
    def __init__(self, inner: MinioObjectStorage, *, fail_on_part: int) -> None:
        self._inner = inner
        self._fail_on_part = fail_on_part
        self.abort_count = 0

    async def ensure_bucket(self) -> None:
        await self._inner.ensure_bucket()

    async def head_object(self, object_key: str) -> ObjectHeadResult | None:
        return await self._inner.head_object(object_key)

    async def generate_presigned_put(
        self,
        object_key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int,
    ) -> str:
        return await self._inner.generate_presigned_put(
            object_key,
            content_type=content_type,
            content_length=content_length,
            expires_in=expires_in,
        )

    async def generate_presigned_get(
        self,
        object_key: str,
        *,
        content_type: str,
        download_filename: str,
        expires_in: int,
    ) -> str:
        return await self._inner.generate_presigned_get(
            object_key,
            content_type=content_type,
            download_filename=download_filename,
            expires_in=expires_in,
        )

    async def put_object(self, object_key: str, *, body: bytes, content_type: str) -> str:
        return await self._inner.put_object(object_key, body=body, content_type=content_type)

    async def create_multipart_upload(self, object_key: str, *, content_type: str) -> str:
        return await self._inner.create_multipart_upload(object_key, content_type=content_type)

    async def upload_part(
        self,
        object_key: str,
        *,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> MultipartPart:
        if part_number == self._fail_on_part:
            raise StorageUnavailableError("Injected multipart upload failure")
        return await self._inner.upload_part(
            object_key,
            upload_id=upload_id,
            part_number=part_number,
            body=body,
        )

    async def complete_multipart_upload(
        self,
        object_key: str,
        *,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> str:
        return await self._inner.complete_multipart_upload(
            object_key,
            upload_id=upload_id,
            parts=parts,
        )

    async def abort_multipart_upload(self, object_key: str, *, upload_id: str) -> None:
        self.abort_count += 1
        await self._inner.abort_multipart_upload(object_key, upload_id=upload_id)


async def test_monthly_export_small_month_single_put_and_presigned_download(
    db_session: AsyncSession,
    export_client: AsyncClient,
) -> None:
    tenant_id, order_id, tx_id = await _seed_tenant_order_and_tx(db_session, "EXP_SMALL")
    await _seed_balanced_journals(
        db_session,
        tenant_id=tenant_id,
        order_id=order_id,
        payment_tx_id=tx_id,
        settlement_month="2026-12",
        journal_count=10,
        amount=10000,
    )
    await _seed_balanced_journals(
        db_session,
        tenant_id=tenant_id,
        order_id=order_id,
        payment_tx_id=tx_id,
        settlement_month="2026-11",
        journal_count=3,
        amount=10000,
    )

    resp = await export_client.post(
        "/api/v1/settlements/exports/monthly",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={"settlement_month": "2026-12"},
    )
    assert resp.status_code == 201
    body = resp.json()
    file_id = body["file"]["id"]
    assert body["upload_mode"] == "SINGLE_PUT"
    assert body["part_count"] == 1
    assert body["file"]["status"] == "READY"
    assert body["file"]["direction"] == "EXPORT_MONTHLY"
    assert body["file"]["row_count"] == 20
    assert body["debit_total"] == 100000
    assert body["credit_total"] == 100000

    download_url_resp = await export_client.get(
        f"/api/v1/settlements/files/{file_id}/download-url",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert download_url_resp.status_code == 200
    async with AsyncClient() as direct_client:
        csv_resp = await direct_client.get(download_url_resp.json()["download_url"])
    assert csv_resp.status_code == 200
    assert not csv_resp.content.startswith(b"\xef\xbb\xbf")

    rows = list(csv.DictReader(io.StringIO(csv_resp.content.decode("utf-8"))))
    assert tuple(rows[0].keys()) == CSV_HEADERS
    assert len(rows) == 20
    ids = [int(row["id"]) for row in rows]
    assert ids == sorted(ids)
    assert sum(int(r["amount"]) for r in rows if r["entry_side"] == "DEBIT") == 100000
    assert sum(int(r["amount"]) for r in rows if r["entry_side"] == "CREDIT") == 100000
    assert all(r["settlement_month"] == "2026-12" for r in rows)

    list_resp = await export_client.get(
        "/api/v1/settlements/files",
        headers={"X-Tenant-Id": str(tenant_id)},
        params={"settlement_month": "2026-12", "direction": "EXPORT_MONTHLY"},
    )
    assert list_resp.status_code == 200
    assert [item["id"] for item in list_resp.json()] == [file_id]


async def test_monthly_export_empty_month_creates_header_only_ready_csv(
    db_session: AsyncSession,
    export_client: AsyncClient,
) -> None:
    tenant_id, _, _ = await _seed_tenant_order_and_tx(db_session, "EXP_EMPTY")

    resp = await export_client.post(
        "/api/v1/settlements/exports/monthly",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={"settlement_month": "2026-01"},
    )
    assert resp.status_code == 201
    body = resp.json()
    file_id = body["file"]["id"]
    assert body["upload_mode"] == "SINGLE_PUT"
    assert body["file"]["status"] == "READY"
    assert body["file"]["row_count"] == 0
    assert body["debit_total"] == 0
    assert body["credit_total"] == 0

    download_url_resp = await export_client.get(
        f"/api/v1/settlements/files/{file_id}/download-url",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert download_url_resp.status_code == 200
    async with AsyncClient() as direct_client:
        csv_resp = await direct_client.get(download_url_resp.json()["download_url"])
    assert csv_resp.status_code == 200
    lines = csv_resp.content.decode("utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].split(",") == list(CSV_HEADERS)


async def test_monthly_export_enforces_tenant_isolation_and_immutable_snapshots(
    db_session: AsyncSession,
    export_client: AsyncClient,
) -> None:
    tenant_a, order_a, tx_a = await _seed_tenant_order_and_tx(db_session, "EXP_ISO_A")
    tenant_b, order_b, tx_b = await _seed_tenant_order_and_tx(db_session, "EXP_ISO_B")
    await _seed_balanced_journals(
        db_session,
        tenant_id=tenant_a,
        order_id=order_a,
        payment_tx_id=tx_a,
        settlement_month="2026-12",
        journal_count=2,
        amount=10000,
    )
    await _seed_balanced_journals(
        db_session,
        tenant_id=tenant_b,
        order_id=order_b,
        payment_tx_id=tx_b,
        settlement_month="2026-12",
        journal_count=5,
        amount=10000,
    )

    first = await export_client.post(
        "/api/v1/settlements/exports/monthly",
        headers={"X-Tenant-Id": str(tenant_a)},
        json={"settlement_month": "2026-12"},
    )
    second = await export_client.post(
        "/api/v1/settlements/exports/monthly",
        headers={"X-Tenant-Id": str(tenant_a)},
        json={"settlement_month": "2026-12"},
    )
    assert first.status_code == 201
    assert second.status_code == 201
    first_file = first.json()["file"]
    second_file = second.json()["file"]
    assert first_file["id"] != second_file["id"]
    assert first_file["object_key"] != second_file["object_key"]
    assert first_file["row_count"] == 4
    assert first.json()["debit_total"] == 20000
    assert first.json()["credit_total"] == 20000


async def test_monthly_export_failure_aborts_multipart_and_marks_failed(
    db_session: AsyncSession,
) -> None:
    tenant_id, order_id, tx_id = await _seed_tenant_order_and_tx(db_session, "EXP_ABORT")
    await _seed_balanced_journals(
        db_session,
        tenant_id=tenant_id,
        order_id=order_id,
        payment_tx_id=tx_id,
        settlement_month="2026-12",
        journal_count=10,
        amount=10000,
    )

    base = get_settings()
    small_part_settings = Settings(
        database_url=base.database_url,
        minio_internal_endpoint=base.minio_internal_endpoint,
        minio_public_endpoint=base.minio_public_endpoint,
        minio_access_key=base.minio_access_key,
        minio_secret_key=base.minio_secret_key,
        minio_bucket=base.minio_bucket,
        minio_region=base.minio_region,
        export_multipart_part_bytes=256,
        export_stream_yield_per=5,
    )
    failing_storage = _FailingPartStorage(MinioObjectStorage(small_part_settings), fail_on_part=2)
    app = create_app(small_part_settings, storage_client=failing_storage)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/settlements/exports/monthly",
                headers={"X-Tenant-Id": str(tenant_id)},
                json={"settlement_month": "2026-12"},
            )

    assert resp.status_code == 502
    assert failing_storage.abort_count == 1

    db_row = (
        await db_session.execute(
            text(
                """
                SELECT status, error_message
                FROM settlement_files
                WHERE tenant_id = :tenant_id AND direction = 'EXPORT_MONTHLY'
                """
            ),
            {"tenant_id": tenant_id},
        )
    ).one()
    assert db_row.status == "FAILED"
    assert db_row.error_message is not None and "Injected multipart" in db_row.error_message
