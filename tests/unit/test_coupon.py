import pytest

from oms.core.exceptions import UnprocessableError
from oms.modules.orders.coupon import allocate_coupon_pro_rata, compute_item_cancel_amounts


def test_allocate_coupon_equal_items_distributes_remainder_by_largest_remainder() -> None:
    result = allocate_coupon_pro_rata([10_000, 10_000, 10_000], 5_000)
    assert result == [1_666, 1_667, 1_667]
    assert sum(result) == 5_000


def test_allocate_coupon_distinct_items_matches_exact_remainders() -> None:
    result = allocate_coupon_pro_rata([7_000, 11_000, 12_000], 1_000)
    assert result == [233, 367, 400]
    assert sum(result) == 1_000


def test_allocate_coupon_never_exceeds_small_tail_item_price() -> None:
    gross_amounts = [10_000, 10_000, 5]
    result = allocate_coupon_pro_rata(gross_amounts, 5_000)

    assert sum(result) == 5_000
    assert all(0 <= alloc <= gross for alloc, gross in zip(result, gross_amounts, strict=True))


def test_allocate_coupon_zero_and_full_discount_boundaries() -> None:
    assert allocate_coupon_pro_rata([15_000, 5_000], 0) == [0, 0]
    assert allocate_coupon_pro_rata([15_000, 5_000], 20_000) == [15_000, 5_000]


def test_allocate_coupon_rejects_excess_or_invalid_inputs() -> None:
    with pytest.raises(UnprocessableError):
        allocate_coupon_pro_rata([10_000, 20_000], 30_001)

    with pytest.raises(UnprocessableError):
        allocate_coupon_pro_rata([], 0)

    with pytest.raises(UnprocessableError):
        allocate_coupon_pro_rata([10_000], -1)


def test_compute_item_cancel_three_steps_residual_adjustment_zero_error() -> None:
    cancelled = 0
    refunded_cash = 0
    refunded_coupon = 0
    results: list[tuple[int, int, int]] = []

    for _ in range(3):
        gross, coupon, cash = compute_item_cancel_amounts(
            quantity=3,
            unit_price=10_000,
            allocated_coupon_amount=5_000,
            net_amount=25_000,
            cancelled_quantity=cancelled,
            refunded_amount=refunded_cash,
            refunded_coupon_amount=refunded_coupon,
            cancel_qty=1,
        )
        results.append((gross, coupon, cash))
        cancelled += 1
        refunded_coupon += coupon
        refunded_cash += cash

    assert results == [
        (10_000, 1_666, 8_334),
        (10_000, 1_666, 8_334),
        (10_000, 1_668, 8_332),
    ]
    assert refunded_coupon == 5_000
    assert refunded_cash == 25_000


def test_compute_item_cancel_full_coupon_zero_cash_and_rejects_excess() -> None:
    gross, coupon, cash = compute_item_cancel_amounts(
        quantity=2,
        unit_price=10_000,
        allocated_coupon_amount=20_000,
        net_amount=0,
        cancelled_quantity=0,
        refunded_amount=0,
        refunded_coupon_amount=0,
        cancel_qty=1,
    )
    assert (gross, coupon, cash) == (10_000, 10_000, 0)

    with pytest.raises(UnprocessableError):
        compute_item_cancel_amounts(
            quantity=2,
            unit_price=10_000,
            allocated_coupon_amount=0,
            net_amount=20_000,
            cancelled_quantity=1,
            refunded_amount=10_000,
            refunded_coupon_amount=0,
            cancel_qty=2,
        )
