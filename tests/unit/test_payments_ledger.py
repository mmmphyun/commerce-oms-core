from datetime import UTC, datetime
from uuid import uuid4

import pytest

from oms.core.exceptions import IdempotencyKeyMissingError, UnprocessableError
from oms.modules.payments.idempotency import compute_request_hash, validate_idempotency_key
from oms.modules.payments.pg_client import AsyncMockPgClient
from oms.modules.settlements.ledger_service import (
    build_cancel_journal_lines,
    build_payment_journal_lines,
    resolve_settlement_month_kst,
)


def test_validate_idempotency_key_boundaries() -> None:
    assert validate_idempotency_key("  idem-key-1  ") == "idem-key-1"

    for invalid in (None, "", "   ", "k" * 129):
        with pytest.raises(IdempotencyKeyMissingError) as exc_info:
            validate_idempotency_key(invalid)
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "IDEMPOTENCY_KEY_MISSING"


def test_compute_request_hash_is_order_independent_and_change_sensitive() -> None:
    hash_a = compute_request_hash(
        "POST:/charge",
        {"order_id": "o1", "lock_strategy": "PESSIMISTIC"},
    )
    hash_b = compute_request_hash(
        "POST:/charge",
        {"lock_strategy": "PESSIMISTIC", "order_id": "o1"},
    )
    hash_diff = compute_request_hash(
        "POST:/charge",
        {"order_id": "o1", "lock_strategy": "OPTIMISTIC"},
    )

    assert len(hash_a) == 64
    assert hash_a == hash_b
    assert hash_a != hash_diff


def test_resolve_settlement_month_kst_boundary() -> None:
    # 2026-12-31 14:59:59 UTC == 2026-12-31 23:59:59 KST -> 2026-12
    before_midnight_kst = datetime(2026, 12, 31, 14, 59, 59, tzinfo=UTC)
    # 2026-12-31 15:00:00 UTC == 2027-01-01 00:00:00 KST -> 2027-01
    at_midnight_kst = datetime(2026, 12, 31, 15, 0, 0, tzinfo=UTC)

    assert resolve_settlement_month_kst(before_midnight_kst) == "2026-12"
    assert resolve_settlement_month_kst(at_midnight_kst) == "2027-01"


def test_build_payment_and_cancel_journal_lines_balance_and_skip_zero_accounts() -> None:
    pay_lines = build_payment_journal_lines(
        gross_amount=30_000,
        coupon_discount_amount=5_000,
        net_amount=25_000,
    )
    assert [(line.account_code, line.entry_side, line.amount) for line in pay_lines] == [
        ("PG_RECEIVABLE", "DEBIT", 25_000),
        ("COUPON_EXPENSE", "DEBIT", 5_000),
        ("SALES_REVENUE", "CREDIT", 30_000),
    ]

    # 100% 쿠폰 전액 할인(실결제 0원) 시 PG_RECEIVABLE 0원 행 생략
    zero_pay_lines = build_payment_journal_lines(
        gross_amount=10_000,
        coupon_discount_amount=10_000,
        net_amount=0,
    )
    assert [(line.account_code, line.entry_side, line.amount) for line in zero_pay_lines] == [
        ("COUPON_EXPENSE", "DEBIT", 10_000),
        ("SALES_REVENUE", "CREDIT", 10_000),
    ]

    cancel_lines = build_cancel_journal_lines(
        cancel_gross=10_000,
        cancel_coupon=1_668,
        cancel_cash=8_332,
    )
    assert [(line.account_code, line.entry_side, line.amount) for line in cancel_lines] == [
        ("SALES_REVENUE", "DEBIT", 10_000),
        ("COUPON_EXPENSE", "CREDIT", 1_668),
        ("REFUND_PAYABLE", "CREDIT", 8_332),
    ]

    with pytest.raises(UnprocessableError):
        build_payment_journal_lines(gross_amount=0, coupon_discount_amount=0, net_amount=0)


async def test_async_mock_pg_timeout_after_capture_preserves_idempotency() -> None:
    pg = AsyncMockPgClient(fail_next_timeouts=1, timeout_after_capture=True)
    order_id = uuid4()

    with pytest.raises(TimeoutError):
        await pg.charge(idempotency_key="idem-zombie-1", order_id=order_id, amount=25_000)

    # 동일 키 재호출 시 좀비 과금 없이 기존 승인 pg_transaction_id를 그대로 반환한다.
    res_retry_1 = await pg.charge(idempotency_key="idem-zombie-1", order_id=order_id, amount=25_000)
    res_retry_2 = await pg.charge(idempotency_key="idem-zombie-1", order_id=order_id, amount=25_000)
    assert res_retry_1.succeeded is True
    assert res_retry_1.pg_transaction_id is not None
    assert res_retry_1.pg_transaction_id == res_retry_2.pg_transaction_id
    assert pg.charge_call_count == 3


async def test_async_mock_pg_error_injection() -> None:
    pg = AsyncMockPgClient(fail_next_errors=1)
    order_id = uuid4()

    fail_res = await pg.charge(idempotency_key="idem-err-1", order_id=order_id, amount=10_000)
    assert fail_res.succeeded is False
    assert fail_res.failure_code == "PG_INTERNAL_500"

    ok_res = await pg.charge(idempotency_key="idem-ok-1", order_id=order_id, amount=10_000)
    assert ok_res.succeeded is True
