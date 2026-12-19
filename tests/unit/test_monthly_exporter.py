from collections.abc import Sequence
from uuid import UUID

import pytest

from oms.core.exceptions import StorageUnavailableError
from oms.core.storage import MultipartPart, ObjectHeadResult
from oms.modules.settlements.exporter import (
    CSV_HEADERS,
    ChunkedObjectWriter,
    build_export_object_key,
    format_csv_line,
)


class _InMemoryStorage:
    def __init__(self, *, fail_on_part: int | None = None) -> None:
        self.fail_on_part = fail_on_part
        self.put_objects: dict[str, bytes] = {}
        self.create_count = 0
        self.uploaded_parts: list[tuple[int, bytes]] = []
        self.completed_objects: dict[str, bytes] = {}
        self.aborted_upload_ids: list[str] = []

    async def ensure_bucket(self) -> None:
        return None

    async def head_object(self, object_key: str) -> ObjectHeadResult | None:
        del object_key
        return None

    async def generate_presigned_put(
        self,
        object_key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int,
    ) -> str:
        del object_key, content_type, content_length, expires_in
        return "http://example/put"

    async def generate_presigned_get(
        self,
        object_key: str,
        *,
        content_type: str,
        download_filename: str,
        expires_in: int,
    ) -> str:
        del object_key, content_type, download_filename, expires_in
        return "http://example/get"

    async def put_object(self, object_key: str, *, body: bytes, content_type: str) -> str:
        del content_type
        self.put_objects[object_key] = body
        return "single-etag"

    async def create_multipart_upload(self, object_key: str, *, content_type: str) -> str:
        del object_key, content_type
        self.create_count += 1
        return f"mp-{self.create_count}"

    async def upload_part(
        self,
        object_key: str,
        *,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> MultipartPart:
        del object_key, upload_id
        if self.fail_on_part == part_number:
            raise StorageUnavailableError("Simulated part upload failure")
        self.uploaded_parts.append((part_number, body))
        return MultipartPart(part_number=part_number, etag=f"etag-{part_number}")

    async def complete_multipart_upload(
        self,
        object_key: str,
        *,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> str:
        del upload_id
        assert [p.part_number for p in parts] == [num for num, _ in self.uploaded_parts]
        self.completed_objects[object_key] = b"".join(body for _, body in self.uploaded_parts)
        return f"composite-{len(parts)}"

    async def abort_multipart_upload(self, object_key: str, *, upload_id: str) -> None:
        del object_key
        self.aborted_upload_ids.append(upload_id)


def test_export_object_key_and_csv_header_format() -> None:
    tenant_id = UUID("11111111-1111-1111-1111-111111111111")
    file_id = UUID("22222222-2222-2222-2222-222222222222")

    assert (
        build_export_object_key(tenant_id, "2026-12", file_id)
        == f"tenants/{tenant_id}/settlements/2026-12/exports/{file_id}.csv"
    )
    header_bytes = format_csv_line(CSV_HEADERS)
    assert not header_bytes.startswith(b"\xef\xbb\xbf")
    assert header_bytes.endswith(b"\n")
    assert not header_bytes.endswith(b"\r\n")
    assert header_bytes.decode("utf-8").strip().split(",") == list(CSV_HEADERS)


async def test_chunked_writer_falls_back_to_single_put_below_threshold() -> None:
    storage = _InMemoryStorage()
    writer = ChunkedObjectWriter(
        storage=storage,
        object_key="tenants/t/exports/small.csv",
        part_size_bytes=128,
    )
    header = format_csv_line(CSV_HEADERS)
    await writer.write(header)
    summary = await writer.finish()

    assert summary.upload_mode == "SINGLE_PUT"
    assert summary.part_count == 1
    assert summary.size_bytes == len(header)
    assert summary.etag == "single-etag"
    assert storage.create_count == 0
    assert storage.put_objects["tenants/t/exports/small.csv"] == header


async def test_chunked_writer_switches_to_multipart_and_reassembles_bytes() -> None:
    storage = _InMemoryStorage()
    writer = ChunkedObjectWriter(
        storage=storage,
        object_key="tenants/t/exports/large.csv",
        part_size_bytes=64,
    )
    chunks = [b"0123456789abcdef" * 2, b"ABCDEFGH" * 6, b"tail-bytes\n"]
    for chunk in chunks:
        await writer.write(chunk)
    summary = await writer.finish()

    expected = b"".join(chunks)
    assert summary.upload_mode == "MULTIPART"
    assert summary.part_count == 2
    assert summary.size_bytes == len(expected)
    assert summary.etag == "composite-2"
    assert storage.create_count == 1
    assert storage.put_objects == {}
    assert [len(body) for _, body in storage.uploaded_parts] == [64, len(expected) - 64]
    assert storage.completed_objects["tenants/t/exports/large.csv"] == expected


async def test_chunked_writer_aborts_multipart_on_upload_error() -> None:
    storage = _InMemoryStorage(fail_on_part=2)
    writer = ChunkedObjectWriter(
        storage=storage,
        object_key="tenants/t/exports/fail.csv",
        part_size_bytes=32,
    )
    await writer.write(b"a" * 32)
    with pytest.raises(StorageUnavailableError):
        await writer.write(b"b" * 32)

    await writer.abort()
    assert storage.aborted_upload_ids == ["mp-1"]
    assert storage.completed_objects == {}
