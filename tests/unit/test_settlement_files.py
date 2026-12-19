from uuid import UUID

import pytest
from pydantic import ValidationError

from oms.core.storage import ObjectHeadResult
from oms.modules.settlements.file_service import (
    build_download_filename,
    build_upload_object_key,
    normalize_media_type,
    validate_uploaded_object,
)
from oms.modules.settlements.schemas import CreateUploadUrlRequest


def test_object_key_and_download_filename_are_opaque_and_tenant_scoped() -> None:
    tenant_id = UUID("11111111-1111-1111-1111-111111111111")
    file_id = UUID("22222222-2222-2222-2222-222222222222")

    assert (
        build_upload_object_key(tenant_id, "2026-12", file_id)
        == f"tenants/{tenant_id}/settlements/2026-12/uploads/{file_id}.csv"
    )
    assert build_download_filename("2026-12", file_id) == f"2026-12_{file_id}.csv"


def test_normalize_media_type_strips_parameters() -> None:
    assert normalize_media_type("text/csv; charset=utf-8") == "text/csv"
    assert normalize_media_type(" TEXT/CSV ") == "text/csv"
    assert normalize_media_type(None) == ""


def test_create_upload_url_request_validates_month_length_and_type() -> None:
    valid = CreateUploadUrlRequest(settlement_month="2026-12", content_length=128)
    assert valid.content_type == "text/csv"

    with pytest.raises(ValidationError):
        CreateUploadUrlRequest(settlement_month="2026-13", content_length=128)

    with pytest.raises(ValidationError):
        CreateUploadUrlRequest(settlement_month="2026-12", content_length=0)

    with pytest.raises(ValidationError):
        CreateUploadUrlRequest(
            settlement_month="2026-12",
            content_length=128,
            content_type="application/pdf",  # type: ignore[arg-type]
        )


def test_validate_uploaded_object_enforces_size_etag_and_content_type() -> None:
    head = ObjectHeadResult(
        etag="abc123", content_length=64, content_type="text/csv; charset=utf-8"
    )

    assert (
        validate_uploaded_object(
            64,
            "text/csv",
            head,
            expected_etag=' "abc123" ',
            max_bytes=1024,
        )
        is None
    )

    assert (
        validate_uploaded_object(
            128,
            "text/csv",
            head,
            expected_etag=None,
            max_bytes=1024,
        )
        is not None
    )

    assert (
        validate_uploaded_object(
            64,
            "text/csv",
            head,
            expected_etag="wrong-etag",
            max_bytes=1024,
        )
        is not None
    )

    assert (
        validate_uploaded_object(
            64,
            "text/csv",
            ObjectHeadResult(etag="abc123", content_length=2048, content_type="text/csv"),
            expected_etag=None,
            max_bytes=1024,
        )
        is not None
    )

    assert (
        validate_uploaded_object(
            64,
            "text/csv",
            ObjectHeadResult(etag="abc123", content_length=64, content_type="application/json"),
            expected_etag=None,
            max_bytes=1024,
        )
        is not None
    )
