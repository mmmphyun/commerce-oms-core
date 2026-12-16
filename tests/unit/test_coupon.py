import pytest

from oms.core.exceptions import UnprocessableError
from oms.modules.orders.coupon import allocate_coupon_pro_rata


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
