from collections.abc import Sequence

from oms.core.exceptions import UnprocessableError


def allocate_coupon_pro_rata(item_gross_amounts: Sequence[int], total_coupon: int) -> list[int]:
    """최대 잔여법(Largest Remainder)으로 주문 쿠폰 할인액을 품목별 정수 원화에 비례 배분한다.

    Constraints:
    - Float 이진 부동소수점 오차를 차단하기 위해 정수 divmod 연산만 사용한다.
    - 모든 품목 i에 대해 0 <= allocated[i] <= item_gross_amounts[i] 및
      sum(allocated) == total_coupon을 보장한다.
    """
    if not item_gross_amounts:
        raise UnprocessableError("Order must contain at least one item")
    if total_coupon < 0:
        raise UnprocessableError("Coupon discount amount must be non-negative")
    if any(amount < 0 for amount in item_gross_amounts):
        raise UnprocessableError("Order item gross amount must be non-negative")

    total_gross = sum(item_gross_amounts)
    if total_coupon > total_gross:
        raise UnprocessableError("Coupon discount exceeds total gross order amount")

    if total_coupon == 0 or total_gross == 0:
        return [0] * len(item_gross_amounts)

    quotients: list[int] = []
    remainders: list[tuple[int, int]] = []
    for idx, gross in enumerate(item_gross_amounts):
        quotient, remainder = divmod(total_coupon * gross, total_gross)
        quotients.append(quotient)
        remainders.append((remainder, idx))

    residual = total_coupon - sum(quotients)
    # 소수부(정수 나머지)가 가장 큰 품목 순으로 1원씩 배분해 단가 초과 없이 끝수를 정산한다.
    remainders.sort(key=lambda pair: (-pair[0], -pair[1]))
    for _, idx in remainders[:residual]:
        quotients[idx] += 1

    return quotients


def compute_item_cancel_amounts(
    *,
    quantity: int,
    unit_price: int,
    allocated_coupon_amount: int,
    net_amount: int,
    cancelled_quantity: int,
    refunded_amount: int,
    refunded_coupon_amount: int,
    cancel_qty: int,
) -> tuple[int, int, int]:
    """품목 부분 취소 시 (취소 총액, 취소 쿠폰, 실환불액)을 잔여 보정으로 산출한다.

    Constraints:
    - 마지막 잔여 수량 취소 시 남은 쿠폰과 실결제액을 그대로 정산해 끝수 오차를 0원으로 맞춘다.
    - 모든 취소에서 cancel_coupon + cancel_cash == cancel_gross 불변식을 보장한다.
    """
    if cancel_qty <= 0:
        raise UnprocessableError("Cancel quantity must be positive")
    if cancelled_quantity + cancel_qty > quantity:
        raise UnprocessableError("Cancel quantity exceeds remaining order item quantity")

    cancel_gross = unit_price * cancel_qty
    remaining_coupon = allocated_coupon_amount - refunded_coupon_amount
    remaining_cash = net_amount - refunded_amount

    if cancelled_quantity + cancel_qty == quantity:
        cancel_coupon = remaining_coupon
        cancel_cash = remaining_cash
    else:
        cancel_coupon = (allocated_coupon_amount * cancel_qty) // quantity
        cancel_cash = cancel_gross - cancel_coupon

    if (
        cancel_coupon < 0
        or cancel_cash < 0
        or cancel_coupon > remaining_coupon
        or cancel_cash > remaining_cash
        or cancel_coupon + cancel_cash != cancel_gross
    ):
        raise UnprocessableError("Computed refund exceeds order item remaining amounts")

    return cancel_gross, cancel_coupon, cancel_cash
