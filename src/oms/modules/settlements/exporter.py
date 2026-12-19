import csv
import io
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Select, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from oms.core.config import Settings
from oms.core.exceptions import NotFoundError
from oms.core.models import Tenant
from oms.core.storage import MultipartPart, ObjectStorageClient
from oms.modules.settlements.models import SettlementFile, SettlementLedger
from oms.modules.settlements.schemas import (
    ExportMonthlyResponse,
    ExportUploadMode,
    SettlementFileResponse,
)

CSV_HEADERS: tuple[str, ...] = (
    "id",
    "journal_id",
    "order_id",
    "payment_tx_id",
    "event_type",
    "account_code",
    "entry_side",
    "amount",
    "settlement_month",
    "recorded_at",
)


def build_export_object_key(tenant_id: UUID, settlement_month: str, file_id: UUID) -> str:
    """월별 원장 익스포트 불변 스냅샷의 서버 생성 Object Key를 반환한다."""
    return f"tenants/{tenant_id}/settlements/{settlement_month}/exports/{file_id}.csv"


def format_csv_line(values: Sequence[object]) -> bytes:
    """단일 행 시퀀스를 RFC 4180(LF) UTF-8(무BOM) 바이트로 직렬화한다."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(values)
    return buf.getvalue().encode("utf-8")


@dataclass(frozen=True, slots=True)
class StreamUploadSummary:
    """스트리밍 업로드 완료 메타데이터 요약."""

    etag: str
    size_bytes: int
    upload_mode: ExportUploadMode
    part_count: int


class ChunkedObjectWriter:
    """S3/MinIO Multipart 최소 파트 크기(5MiB) 제약을 지키는 청크 버퍼링 업로더.

    Why:
    - 마지막 파트를 제외한 모든 파트가 5MiB 미만이면 S3/MinIO가 EntityTooSmall로 거부한다.
    - 전체 크기가 5MiB 미만이면 create_multipart_upload 오버헤드를 피하기 위해
      단일 put_object로 폴백한다.
    - Multipart 시작 이후 예외 발생 시 abort()가 고아 파트 누적을 차단한다.
    """

    def __init__(
        self,
        *,
        storage: ObjectStorageClient,
        object_key: str,
        content_type: str = "text/csv",
        part_size_bytes: int = 5 * 1024 * 1024,
    ) -> None:
        if part_size_bytes <= 0:
            raise ValueError("part_size_bytes must be positive")
        self._storage = storage
        self._object_key = object_key
        self._content_type = content_type
        self._part_size_bytes = part_size_bytes
        self._buffer = bytearray()
        self._total_bytes = 0
        self._upload_id: str | None = None
        self._parts: list[MultipartPart] = []

    async def _flush_part(self, *, exact_size: int | None) -> None:
        if self._upload_id is None:
            self._upload_id = await self._storage.create_multipart_upload(
                self._object_key,
                content_type=self._content_type,
            )

        if exact_size is None:
            payload = bytes(self._buffer)
            self._buffer.clear()
        else:
            payload = bytes(self._buffer[:exact_size])
            del self._buffer[:exact_size]

        part_number = len(self._parts) + 1
        part = await self._storage.upload_part(
            self._object_key,
            upload_id=self._upload_id,
            part_number=part_number,
            body=payload,
        )
        self._parts.append(part)

    async def write(self, data: bytes) -> None:
        """버퍼에 바이트를 누적하고 part_size_bytes 도달 시 즉시 Multipart 파트로 전송한다."""
        if not data:
            return
        self._buffer.extend(data)
        self._total_bytes += len(data)
        while len(self._buffer) >= self._part_size_bytes:
            await self._flush_part(exact_size=self._part_size_bytes)

    async def finish(self) -> StreamUploadSummary:
        """버퍼 잔여 바이트를 마무리 전송하고 최종 객체 메타데이터를 반환한다."""
        if self._upload_id is None:
            payload = bytes(self._buffer)
            self._buffer.clear()
            etag = await self._storage.put_object(
                self._object_key,
                body=payload,
                content_type=self._content_type,
            )
            return StreamUploadSummary(
                etag=etag,
                size_bytes=self._total_bytes,
                upload_mode="SINGLE_PUT",
                part_count=1,
            )

        if self._buffer:
            await self._flush_part(exact_size=None)

        etag = await self._storage.complete_multipart_upload(
            self._object_key,
            upload_id=self._upload_id,
            parts=self._parts,
        )
        self._upload_id = None
        return StreamUploadSummary(
            etag=etag,
            size_bytes=self._total_bytes,
            upload_mode="MULTIPART",
            part_count=len(self._parts),
        )

    async def abort(self) -> None:
        """진행 중인 Multipart Upload 세션을 중단하고 버퍼를 비운다."""
        self._buffer.clear()
        if self._upload_id is None:
            return
        upload_id = self._upload_id
        self._upload_id = None
        await self._storage.abort_multipart_upload(self._object_key, upload_id=upload_id)


def build_monthly_ledger_export_stmt(
    tenant_id: UUID,
    settlement_month: str,
) -> Select[tuple[Any, ...]]:
    """idx_ledger_tenant_month_id 인덱스를 타는 SQLAlchemy Core 스트리밍 쿼리를 생성한다.

    Constraints:
    - ORM 인스턴스 생성과 Identity Map 누적 메모리를 제거하기 위해 Core 테이블 컬럼만 선택한다.
    """
    table = SettlementLedger.__table__
    return (
        select(
            table.c.id,
            table.c.journal_id,
            table.c.order_id,
            table.c.payment_tx_id,
            table.c.event_type,
            table.c.account_code,
            table.c.entry_side,
            table.c.amount,
            table.c.settlement_month,
            table.c.recorded_at,
        )
        .where(
            table.c.tenant_id == tenant_id,
            table.c.settlement_month == settlement_month,
        )
        .order_by(table.c.id.asc())
    )


async def _mark_export_failed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    file_id: UUID,
    error_message: str,
) -> None:
    async with session_factory() as session:
        locked = await session.scalar(
            select(SettlementFile)
            .where(
                SettlementFile.tenant_id == tenant_id,
                SettlementFile.id == file_id,
            )
            .with_for_update()
        )
        if locked is not None and locked.status == "PENDING":
            locked.status = "FAILED"
            locked.error_message = error_message[:1000]
            locked.completed_at = datetime.now(UTC)
            await session.commit()


class MonthlyLedgerExporter:
    """월별 정산 원장을 O(chunk) 메모리로 MinIO에 스트리밍 익스포트하는 코어 서비스.

    Constraints:
    - IDENTITY 시퀀스의 비순차 커밋으로 인한 행 누락 및 대차 불일치를 막기 위해
      스트리밍 조회 전체를 단일 REPEATABLE READ READ ONLY 스냅샷에서 수행한다.
    - 향후 대용량 배치 비동기 워커(202 Accepted) 전환 시 본 서비스를 그대로 재사용할 수 있도록
      HTTP 라우터 계층과 완전히 분리한다.
    """

    @staticmethod
    async def export_monthly_csv(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        tenant_id: UUID,
        settlement_month: str,
        storage: ObjectStorageClient,
        settings: Settings,
    ) -> ExportMonthlyResponse:
        """지정 정산월 원장 전체를 불변 CSV 스냅샷으로 업로드하고 READY 상태로 확정한다."""
        await storage.ensure_bucket()

        file_id = uuid4()
        object_key = build_export_object_key(tenant_id, settlement_month, file_id)

        async with session_factory() as session:
            tenant_exists = await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
            if tenant_exists is None:
                raise NotFoundError("Tenant not found")

            pending_record = SettlementFile(
                id=file_id,
                tenant_id=tenant_id,
                direction="EXPORT_MONTHLY",
                settlement_month=settlement_month,
                object_key=object_key,
                status="PENDING",
                content_type="text/csv",
            )
            session.add(pending_record)
            await session.commit()

        writer = ChunkedObjectWriter(
            storage=storage,
            object_key=object_key,
            content_type="text/csv",
            part_size_bytes=settings.export_multipart_part_bytes,
        )
        row_count = 0
        debit_total = 0
        credit_total = 0

        try:
            await writer.write(format_csv_line(CSV_HEADERS))

            async with session_factory() as stream_session:
                conn = await stream_session.connection(
                    execution_options={"isolation_level": "REPEATABLE READ"}
                )
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                stmt = build_monthly_ledger_export_stmt(
                    tenant_id,
                    settlement_month,
                ).execution_options(yield_per=settings.export_stream_yield_per)
                result = await conn.stream(stmt)
                try:
                    async for partition in result.partitions(settings.export_stream_yield_per):
                        chunk_buf = io.StringIO()
                        chunk_writer = csv.writer(chunk_buf, lineterminator="\n")
                        for row in partition:
                            entry_side = str(row[6])
                            amount = int(row[7])
                            if entry_side == "DEBIT":
                                debit_total += amount
                            else:
                                credit_total += amount
                            row_count += 1
                            recorded_at = row[9]
                            chunk_writer.writerow(
                                (
                                    row[0],
                                    row[1],
                                    row[2],
                                    row[3],
                                    row[4],
                                    row[5],
                                    entry_side,
                                    amount,
                                    row[8],
                                    recorded_at.isoformat(),
                                )
                            )
                        await writer.write(chunk_buf.getvalue().encode("utf-8"))
                finally:
                    await result.close()

            # DB 스트리밍 커넥션을 먼저 반환한 뒤 최종 파트 전송 및 Multipart 병합을 완료한다.
            summary = await writer.finish()
        except Exception as exc:
            with suppress(Exception):
                await writer.abort()
            with suppress(Exception):
                await _mark_export_failed(
                    session_factory,
                    tenant_id=tenant_id,
                    file_id=file_id,
                    error_message=str(exc),
                )
            raise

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
                raise NotFoundError("Settlement export record not found")
            locked.status = "READY"
            locked.size_bytes = summary.size_bytes
            locked.etag = summary.etag
            locked.row_count = row_count
            locked.error_message = None
            locked.completed_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(locked)
            file_resp = SettlementFileResponse.model_validate(locked)

        return ExportMonthlyResponse(
            file=file_resp,
            upload_mode=summary.upload_mode,
            part_count=summary.part_count,
            debit_total=debit_total,
            credit_total=credit_total,
        )
