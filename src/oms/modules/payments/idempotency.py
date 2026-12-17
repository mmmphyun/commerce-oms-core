import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.exceptions import (
    ConflictError,
    IdempotencyInProgressError,
    IdempotencyKeyMissingError,
    IdempotencyKeyReusedError,
    NotFoundError,
)
from oms.modules.payments.models import IdempotencyKey


@dataclass(frozen=True, slots=True)
class IdempotencyAcquireResult:
    """2-Phase 멱등키 Lease 획득 또는 기존 응답 재생 결과."""

    kind: Literal["ACQUIRED", "REPLAY"]
    record_id: UUID
    attempt_count: int
    http_status: int | None
    response_body: dict[str, Any] | None


def validate_idempotency_key(raw_key: str | None) -> str:
    """Idempotency-Key 헤더 존재 여부와 길이(1-128자)를 검증한다."""
    if raw_key is None:
        raise IdempotencyKeyMissingError()
    normalized = raw_key.strip()
    if not normalized or len(normalized) > 128:
        raise IdempotencyKeyMissingError()
    return normalized


def compute_request_hash(endpoint: str, payload: dict[str, Any]) -> str:
    """엔드포인트와 정규화 JSON 페이로드의 SHA-256 다이제스트(64자 hex)를 반환한다."""
    canonical = json.dumps(
        {"endpoint": endpoint, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_pg_sqlstate(exc: IntegrityError) -> str | None:
    orig = exc.orig
    if orig is None:
        return None
    sqlstate = getattr(orig, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate
    cause = getattr(orig, "__cause__", None)
    cause_state = getattr(cause, "sqlstate", None)
    return cause_state if isinstance(cause_state, str) else None


async def acquire_idempotency_lease(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    endpoint: str,
    idempotency_key: str,
    request_hash: str,
    lease_seconds: int,
    now: datetime | None = None,
) -> IdempotencyAcquireResult:
    """PROCESSING Lease를 원자적으로 획득하거나 완료 응답 재생·충돌 예외를 반환한다.

    Constraints:
    - 완료(COMPLETED/FAILED) 키는 저장된 응답을 재생(REPLAY)한다.
    - PROCESSING 중 Lease가 만료된 키만 attempt_count CAS로 소유권을 회수한다.
    """
    current_time = now if now is not None else datetime.now(UTC)
    locked_until = current_time + timedelta(seconds=lease_seconds)

    insert_stmt = (
        pg_insert(IdempotencyKey)
        .values(
            id=uuid4(),
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            endpoint=endpoint,
            request_hash=request_hash,
            status="PROCESSING",
            http_status=None,
            response_body=None,
            locked_until=locked_until,
            attempt_count=1,
        )
        .on_conflict_do_nothing(
            index_elements=["tenant_id", "endpoint", "idempotency_key"],
        )
        .returning(IdempotencyKey.id, IdempotencyKey.attempt_count)
    )
    try:
        inserted = (await session.execute(insert_stmt)).first()
    except IntegrityError as exc:
        if _extract_pg_sqlstate(exc) == "23503":
            raise NotFoundError("Tenant not found") from exc
        raise

    if inserted is not None:
        return IdempotencyAcquireResult(
            kind="ACQUIRED",
            record_id=inserted.id,
            attempt_count=inserted.attempt_count,
            http_status=None,
            response_body=None,
        )

    existing_stmt = select(IdempotencyKey).where(
        IdempotencyKey.tenant_id == tenant_id,
        IdempotencyKey.endpoint == endpoint,
        IdempotencyKey.idempotency_key == idempotency_key,
    )
    existing = await session.scalar(existing_stmt)
    if existing is None:
        raise IdempotencyInProgressError()

    if existing.request_hash != request_hash:
        raise IdempotencyKeyReusedError()

    if existing.status in ("COMPLETED", "FAILED"):
        return IdempotencyAcquireResult(
            kind="REPLAY",
            record_id=existing.id,
            attempt_count=existing.attempt_count,
            http_status=existing.http_status,
            response_body=existing.response_body,
        )

    if existing.locked_until > current_time:
        raise IdempotencyInProgressError()

    # Lease가 만료된 PROCESSING 고착 키는 attempt_count CAS로 단일 워커만 회수한다.
    cas_stmt = (
        update(IdempotencyKey)
        .where(
            IdempotencyKey.id == existing.id,
            IdempotencyKey.tenant_id == tenant_id,
            IdempotencyKey.status == "PROCESSING",
            IdempotencyKey.locked_until <= current_time,
            IdempotencyKey.attempt_count == existing.attempt_count,
        )
        .values(
            locked_until=locked_until,
            attempt_count=IdempotencyKey.attempt_count + 1,
        )
        .returning(IdempotencyKey.attempt_count)
    )
    new_attempt = await session.scalar(cas_stmt)
    if new_attempt is None:
        raise IdempotencyInProgressError()

    return IdempotencyAcquireResult(
        kind="ACQUIRED",
        record_id=existing.id,
        attempt_count=new_attempt,
        http_status=None,
        response_body=None,
    )


async def complete_idempotency_lease(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    record_id: UUID,
    expected_attempt_count: int,
    final_status: Literal["COMPLETED", "FAILED"],
    http_status: int,
    response_body: dict[str, Any],
) -> None:
    """Phase 2 커밋 직전 attempt_count 펜싱 토큰을 검증하며 최종 응답을 저장한다."""
    stmt = (
        update(IdempotencyKey)
        .where(
            IdempotencyKey.id == record_id,
            IdempotencyKey.tenant_id == tenant_id,
            IdempotencyKey.status == "PROCESSING",
            IdempotencyKey.attempt_count == expected_attempt_count,
        )
        .values(
            status=final_status,
            http_status=http_status,
            response_body=response_body,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    if result.rowcount != 1:
        raise ConflictError("Idempotency lease ownership lost before completion")
