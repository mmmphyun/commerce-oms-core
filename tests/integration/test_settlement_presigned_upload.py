from collections.abc import AsyncIterator
from urllib.parse import urlparse
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.config import Settings, get_settings
from oms.core.storage import normalize_etag
from oms.main import create_app


@pytest.fixture
async def settlement_client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """실제 PostgreSQL과 MinIO에 연결된 FastAPI 테스트 클라이언트를 제공한다."""
    del db_session
    app = create_app(get_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _seed_tenant(session: AsyncSession, code: str) -> UUID:
    tenant_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": code, "name": f"Tenant {code}"},
    )
    await session.commit()
    return tenant_id


async def test_presigned_upload_complete_download_e2e_and_idempotency(
    db_session: AsyncSession,
    settlement_client: AsyncClient,
) -> None:
    tenant_id = await _seed_tenant(db_session, "SETTLE_E2E")
    csv_bytes = b"order_id,sku,amount\nORD-001,SKU-ITEM-A,15000\nORD-002,SKU-ITEM-B,20000\n"

    issue_resp = await settlement_client.post(
        "/api/v1/settlements/files/upload-url",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={
            "settlement_month": "2026-12",
            "content_length": len(csv_bytes),
            "content_type": "text/csv",
        },
    )
    assert issue_resp.status_code == 201
    issue_body = issue_resp.json()
    file_id = issue_body["file"]["id"]
    assert issue_body["file"]["status"] == "PENDING"
    assert issue_body["file"]["direction"] == "UPLOAD_EXTERNAL"
    assert issue_body["method"] == "PUT"
    assert issue_body["required_headers"] == {
        "Content-Type": "text/csv",
        "Content-Length": str(len(csv_bytes)),
    }

    async with AsyncClient() as direct_client:
        put_resp = await direct_client.put(
            issue_body["upload_url"],
            content=csv_bytes,
            headers=issue_body["required_headers"],
        )
    assert put_resp.status_code == 200
    put_etag = normalize_etag(put_resp.headers["etag"])
    assert put_etag

    complete_resp = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={"expected_etag": put_resp.headers["etag"]},
    )
    assert complete_resp.status_code == 200
    completed = complete_resp.json()
    assert completed["status"] == "READY"
    assert completed["size_bytes"] == len(csv_bytes)
    assert completed["etag"] == put_etag
    assert completed["completed_at"] is not None

    retry_no_etag = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert retry_no_etag.status_code == 200
    assert retry_no_etag.json()["etag"] == put_etag

    retry_same_etag = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={"expected_etag": put_etag},
    )
    assert retry_same_etag.status_code == 200

    download_issue_resp = await settlement_client.get(
        f"/api/v1/settlements/files/{file_id}/download-url",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert download_issue_resp.status_code == 200
    download_body = download_issue_resp.json()
    assert download_body["method"] == "GET"

    async with AsyncClient() as direct_client:
        get_resp = await direct_client.get(download_body["download_url"])
    assert get_resp.status_code == 200
    assert get_resp.content == csv_bytes
    assert "attachment" in get_resp.headers["content-disposition"]
    assert f"2026-12_{file_id}.csv" in get_resp.headers["content-disposition"]
    assert "text/csv" in get_resp.headers["content-type"]

    list_resp = await settlement_client.get(
        "/api/v1/settlements/files",
        headers={"X-Tenant-Id": str(tenant_id)},
        params={"settlement_month": "2026-12", "direction": "UPLOAD_EXTERNAL"},
    )
    assert list_resp.status_code == 200
    listed_ids = [item["id"] for item in list_resp.json()]
    assert listed_ids == [file_id]


async def test_presigned_put_rejects_tampered_length_and_content_type_at_minio_edge(
    db_session: AsyncSession,
    settlement_client: AsyncClient,
) -> None:
    tenant_id = await _seed_tenant(db_session, "SETTLE_EDGE")
    declared_bytes = b"order_id,sku,amount\nORD-101,SKU-ITEM-A,10000\n"

    issue_resp = await settlement_client.post(
        "/api/v1/settlements/files/upload-url",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={
            "settlement_month": "2026-12",
            "content_length": len(declared_bytes),
            "content_type": "text/csv",
        },
    )
    assert issue_resp.status_code == 201
    upload_url = issue_resp.json()["upload_url"]

    tampered_bytes = declared_bytes + b"ORD-102,SKU-ITEM-B,99999\n"
    async with AsyncClient() as direct_client:
        wrong_len_resp = await direct_client.put(
            upload_url,
            content=tampered_bytes,
            headers={"Content-Type": "text/csv"},
        )
        wrong_type_resp = await direct_client.put(
            upload_url,
            content=declared_bytes,
            headers={"Content-Type": "application/json"},
        )

    assert wrong_len_resp.status_code == 403
    assert wrong_type_resp.status_code == 403


async def test_complete_before_upload_returns_409_and_keeps_pending_until_uploaded(
    db_session: AsyncSession,
    settlement_client: AsyncClient,
) -> None:
    tenant_id = await _seed_tenant(db_session, "SETTLE_409")
    csv_bytes = b"order_id,sku,amount\nORD-201,SKU-ITEM-A,5000\n"

    issue_resp = await settlement_client.post(
        "/api/v1/settlements/files/upload-url",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={
            "settlement_month": "2026-12",
            "content_length": len(csv_bytes),
            "content_type": "text/csv",
        },
    )
    assert issue_resp.status_code == 201
    issue_body = issue_resp.json()
    file_id = issue_body["file"]["id"]

    early_complete = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={},
    )
    assert early_complete.status_code == 409
    assert early_complete.json()["code"] == "UPLOAD_OBJECT_NOT_FOUND"

    status_row = await db_session.scalar(
        text("SELECT status FROM settlement_files WHERE id = :id"),
        {"id": UUID(file_id)},
    )
    assert status_row == "PENDING"

    async with AsyncClient() as direct_client:
        put_resp = await direct_client.put(
            issue_body["upload_url"],
            content=csv_bytes,
            headers=issue_body["required_headers"],
        )
    assert put_resp.status_code == 200

    final_complete = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert final_complete.status_code == 200
    assert final_complete.json()["status"] == "READY"


async def test_complete_with_etag_mismatch_marks_failed_and_blocks_subsequent_calls(
    db_session: AsyncSession,
    settlement_client: AsyncClient,
) -> None:
    tenant_id = await _seed_tenant(db_session, "SETTLE_FAIL")
    csv_bytes = b"order_id,sku,amount\nORD-301,SKU-ITEM-A,7000\n"

    issue_resp = await settlement_client.post(
        "/api/v1/settlements/files/upload-url",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={
            "settlement_month": "2026-12",
            "content_length": len(csv_bytes),
            "content_type": "text/csv",
        },
    )
    assert issue_resp.status_code == 201
    issue_body = issue_resp.json()
    file_id = issue_body["file"]["id"]

    async with AsyncClient() as direct_client:
        put_resp = await direct_client.put(
            issue_body["upload_url"],
            content=csv_bytes,
            headers=issue_body["required_headers"],
        )
    assert put_resp.status_code == 200

    mismatch_resp = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_id)},
        json={"expected_etag": "00000000000000000000000000000000"},
    )
    assert mismatch_resp.status_code == 422
    assert mismatch_resp.json()["code"] == "UNPROCESSABLE_ENTITY"

    db_row = (
        await db_session.execute(
            text("SELECT status, error_message FROM settlement_files WHERE id = :id"),
            {"id": UUID(file_id)},
        )
    ).one()
    assert db_row.status == "FAILED"
    assert db_row.error_message is not None and "ETag mismatch" in db_row.error_message

    retry_after_fail = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert retry_after_fail.status_code == 409

    download_after_fail = await settlement_client.get(
        f"/api/v1/settlements/files/{file_id}/download-url",
        headers={"X-Tenant-Id": str(tenant_id)},
    )
    assert download_after_fail.status_code == 409


async def test_settlement_files_enforce_tenant_isolation(
    db_session: AsyncSession,
    settlement_client: AsyncClient,
) -> None:
    tenant_a = await _seed_tenant(db_session, "SETTLE_TENANT_A")
    tenant_b = await _seed_tenant(db_session, "SETTLE_TENANT_B")
    csv_bytes = b"order_id,sku,amount\nORD-401,SKU-ITEM-A,12000\n"

    issue_resp = await settlement_client.post(
        "/api/v1/settlements/files/upload-url",
        headers={"X-Tenant-Id": str(tenant_a)},
        json={
            "settlement_month": "2026-12",
            "content_length": len(csv_bytes),
            "content_type": "text/csv",
        },
    )
    assert issue_resp.status_code == 201
    issue_body = issue_resp.json()
    file_id = issue_body["file"]["id"]

    async with AsyncClient() as direct_client:
        put_resp = await direct_client.put(
            issue_body["upload_url"],
            content=csv_bytes,
            headers=issue_body["required_headers"],
        )
    assert put_resp.status_code == 200

    cross_complete = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_b)},
    )
    assert cross_complete.status_code == 404

    own_complete = await settlement_client.post(
        f"/api/v1/settlements/files/{file_id}/complete",
        headers={"X-Tenant-Id": str(tenant_a)},
    )
    assert own_complete.status_code == 200

    cross_download = await settlement_client.get(
        f"/api/v1/settlements/files/{file_id}/download-url",
        headers={"X-Tenant-Id": str(tenant_b)},
    )
    assert cross_download.status_code == 404

    cross_list = await settlement_client.get(
        "/api/v1/settlements/files",
        headers={"X-Tenant-Id": str(tenant_b)},
    )
    assert cross_list.status_code == 200
    assert cross_list.json() == []


async def test_dual_endpoint_separates_internal_ops_from_public_presigned_host(
    db_session: AsyncSession,
) -> None:
    tenant_id = await _seed_tenant(db_session, "SETTLE_DUAL")
    base = get_settings()
    split_settings = Settings(
        database_url=base.database_url,
        minio_internal_endpoint=base.minio_internal_endpoint,
        minio_public_endpoint="http://public-edge.example:9000",
        minio_access_key=base.minio_access_key,
        minio_secret_key=base.minio_secret_key,
        minio_bucket=base.minio_bucket,
        minio_region=base.minio_region,
    )
    app = create_app(split_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/settlements/files/upload-url",
                headers={"X-Tenant-Id": str(tenant_id)},
                json={
                    "settlement_month": "2026-12",
                    "content_length": 32,
                    "content_type": "text/csv",
                },
            )

    assert resp.status_code == 201
    parsed = urlparse(resp.json()["upload_url"])
    assert parsed.netloc == "public-edge.example:9000"
