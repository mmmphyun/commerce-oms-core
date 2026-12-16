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
