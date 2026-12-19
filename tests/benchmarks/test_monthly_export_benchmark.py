import csv
import gc
import io
import time
import tracemalloc
from datetime import UTC, datetime
from uuid import UUID, uuid4

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.benchmarks.metrics import extract_explain_summary, format_markdown_table

from oms.core.config import get_settings
from oms.core.db import create_session_factory
from oms.core.storage import MinioObjectStorage
from oms.modules.settlements.exporter import MonthlyLedgerExporter
from oms.modules.settlements.file_service import build_download_filename


async def _seed_ledger_rows(
    session: AsyncSession,
    *,
    target_journals: int,
    noise_journals: int,
) -> tuple[UUID, str]:
    tenant_id = uuid4()
    order_id = uuid4()
    tx_id = uuid4()
    await session.execute(
        text("INSERT INTO tenants (id, code, name) VALUES (:id, :code, :name)"),
        {"id": tenant_id, "code": "BENCH_EXPORT", "name": "Benchmark Export Tenant"},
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
                10000, 0, 10000, CAST('{"source":"bench"}' AS jsonb), :ordered_at
            )
            """
        ),
        {
            "id": order_id,
            "tenant_id": tenant_id,
            "ext_id": f"BENCH-{uuid4().hex[:8]}",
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
            "idem_key": f"bench-idem-{uuid4().hex[:8]}",
        },
    )

    for month, count in (("2026-12", target_journals), ("2026-11", noise_journals)):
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
                    10000,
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
                "payment_tx_id": tx_id,
                "settlement_month": month,
                "journal_count": count,
            },
        )

    await session.commit()
    await session.execute(text("ANALYZE settlement_ledger;"))
    await session.commit()
    return tenant_id, "2026-12"


async def test_monthly_export_50k_rows_streaming_memory_and_index_plan(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
) -> None:
    target_journals = 25_000
    expected_rows = target_journals * 2
    expected_side_total = target_journals * 10_000
    tenant_id, target_month = await _seed_ledger_rows(
        db_session,
        target_journals=target_journals,
        noise_journals=2_000,
    )

    explain_raw = (
        await db_session.execute(
            text(
                """
                EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                SELECT id, journal_id, order_id, payment_tx_id,
                       event_type, account_code, entry_side, amount,
                       settlement_month, recorded_at
                FROM settlement_ledger
                WHERE tenant_id = :tenant_id
                  AND settlement_month = :settlement_month
                ORDER BY id ASC
                """
            ),
            {"tenant_id": tenant_id, "settlement_month": target_month},
        )
    ).scalar_one()
    explain_summary = extract_explain_summary(explain_raw)

    settings = get_settings()
    storage = MinioObjectStorage(settings)
    session_factory = create_session_factory(db_engine)

    await storage.ensure_bucket()
    gc.collect()
    tracemalloc.start()
    started = time.perf_counter()
    try:
        resp = await MonthlyLedgerExporter.export_monthly_csv(
            session_factory,
            tenant_id=tenant_id,
            settlement_month=target_month,
            storage=storage,
            settings=settings,
        )
        elapsed_seconds = time.perf_counter() - started
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    peak_mib = peak_bytes / (1024 * 1024)
    csv_mib = (resp.file.size_bytes or 0) / (1024 * 1024)

    table = format_markdown_table(
        [
            "Rows",
            "CSV (MiB)",
            "Mode",
            "Parts",
            "Elapsed (s)",
            "Peak Memory (MiB)",
            "EXPLAIN Indexes",
            "EXPLAIN Nodes",
            "Total Blocks",
            "EXPLAIN (ms)",
        ],
        [
            [
                str(resp.file.row_count),
                f"{csv_mib:.2f}",
                resp.upload_mode,
                str(resp.part_count),
                f"{elapsed_seconds:.3f}",
                f"{peak_mib:.2f}",
                ", ".join(explain_summary.index_names) or "none",
                " -> ".join(explain_summary.node_types),
                str(explain_summary.total_blocks),
                f"{explain_summary.execution_time_ms:.3f}",
            ]
        ],
    )
    print("\n" + table + "\n")

    assert "idx_ledger_tenant_month_id" in explain_summary.index_names
    assert "Sort" not in explain_summary.node_types
    assert resp.upload_mode == "MULTIPART"
    assert resp.part_count >= 2
    assert resp.file.status == "READY"
    assert resp.file.row_count == expected_rows
    assert resp.debit_total == expected_side_total
    assert resp.credit_total == expected_side_total
    assert peak_mib < 32.0

    download_url = await storage.generate_presigned_get(
        resp.file.object_key,
        content_type="text/csv",
        download_filename=build_download_filename(target_month, resp.file.id),
        expires_in=300,
    )
    async with AsyncClient() as client:
        csv_resp = await client.get(download_url)
    assert csv_resp.status_code == 200
    assert len(csv_resp.content) == resp.file.size_bytes

    reader = csv.DictReader(io.StringIO(csv_resp.content.decode("utf-8")))
    actual_rows = 0
    actual_debit = 0
    actual_credit = 0
    for row in reader:
        actual_rows += 1
        amount = int(row["amount"])
        if row["entry_side"] == "DEBIT":
            actual_debit += amount
        else:
            actual_credit += amount

    assert actual_rows == expected_rows
    assert actual_debit == expected_side_total
    assert actual_credit == expected_side_total
