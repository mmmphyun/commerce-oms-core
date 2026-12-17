import asyncio
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID, uuid4


@dataclass(frozen=True, slots=True)
class PgResult:
    """외부 PG 승인·환불 응답 결과."""

    succeeded: bool
    pg_transaction_id: str | None
    failure_code: str | None = None


class PaymentGatewayClient(Protocol):
    """비동기 외부 결제 대행사(PG) 클라이언트 인터페이스."""

    async def charge(
        self,
        *,
        idempotency_key: str,
        order_id: UUID,
        amount: int,
    ) -> PgResult:
        """실결제 금액 승인을 요청한다."""
        ...

    async def refund(
        self,
        *,
        idempotency_key: str,
        order_id: UUID,
        pg_transaction_id: str | None,
        amount: int,
    ) -> PgResult:
        """부분·전액 환불을 요청한다."""
        ...


class AsyncMockPgClient:
    """동일 Idempotency-Key 멱등성 보장과 지연·타임아웃·500 장애 주입을 지원하는 Mock PG."""

    def __init__(
        self,
        *,
        latency_seconds: float = 0.0,
        fail_next_timeouts: int = 0,
        timeout_after_capture: bool = False,
        fail_next_errors: int = 0,
    ) -> None:
        self.latency_seconds = latency_seconds
        self.fail_next_timeouts = fail_next_timeouts
        self.timeout_after_capture = timeout_after_capture
        self.fail_next_errors = fail_next_errors
        self.charge_call_count = 0
        self.refund_call_count = 0
        self._lock = asyncio.Lock()
        self._results: dict[tuple[str, str], PgResult] = {}

    async def _execute_idempotent(
        self,
        operation: str,
        idempotency_key: str,
    ) -> PgResult:
        if self.latency_seconds > 0:
            await asyncio.sleep(self.latency_seconds)

        async with self._lock:
            if operation == "CHARGE":
                self.charge_call_count += 1
            else:
                self.refund_call_count += 1

            cache_key = (operation, idempotency_key)
            if self.fail_next_timeouts > 0:
                self.fail_next_timeouts -= 1
                if self.timeout_after_capture and cache_key not in self._results:
                    # PG 내부 승인은 성공했으나 응답 패킷만 타임아웃된 좀비 결제 상황을 재현한다.
                    self._results[cache_key] = PgResult(
                        succeeded=True,
                        pg_transaction_id=f"pg-{operation.lower()}-{uuid4().hex[:12]}",
                    )
                raise TimeoutError("Simulated PG response timeout")

            cached = self._results.get(cache_key)
            if cached is not None:
                return cached

            if self.fail_next_errors > 0:
                self.fail_next_errors -= 1
                result = PgResult(
                    succeeded=False,
                    pg_transaction_id=None,
                    failure_code="PG_INTERNAL_500",
                )
            else:
                result = PgResult(
                    succeeded=True,
                    pg_transaction_id=f"pg-{operation.lower()}-{uuid4().hex[:12]}",
                )
            self._results[cache_key] = result
            return result

    async def charge(
        self,
        *,
        idempotency_key: str,
        order_id: UUID,
        amount: int,
    ) -> PgResult:
        del order_id, amount
        return await self._execute_idempotent("CHARGE", idempotency_key)

    async def refund(
        self,
        *,
        idempotency_key: str,
        order_id: UUID,
        pg_transaction_id: str | None,
        amount: int,
    ) -> PgResult:
        del order_id, pg_transaction_id, amount
        return await self._execute_idempotent("REFUND", idempotency_key)
