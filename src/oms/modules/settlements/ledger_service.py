from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.core.exceptions import UnprocessableError
from oms.modules.settlements.models import SettlementLedger
from oms.modules.settlements.schemas import (
    JournalLineSpec,
    LedgerEntryResponse,
    LedgerEventType,
)


def _kst_tz() -> tzinfo:
    try:
        return ZoneInfo("Asia/Seoul")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=9))


def resolve_settlement_month_kst(at: datetime | None = None) -> str:
    """UTC 타임스탬프를 KST(Asia/Seoul) 기준으로 변환해 YYYY-MM 정산월을 산출한다."""
    base = at if at is not None else datetime.now(UTC)
    if base.tzinfo is None:
        base = base.replace(tzinfo=UTC)
    return base.astimezone(_kst_tz()).strftime("%Y-%m")


def _assert_balanced_lines(lines: Sequence[JournalLineSpec]) -> None:
    if not lines:
        raise UnprocessableError("Journal must contain at least one entry line")
    debit_total = sum(line.amount for line in lines if line.entry_side == "DEBIT")
    credit_total = sum(line.amount for line in lines if line.entry_side == "CREDIT")
    if debit_total <= 0 or debit_total != credit_total:
        raise UnprocessableError("Double-entry journal lines are not balanced")


def build_payment_journal_lines(
    *,
    gross_amount: int,
    coupon_discount_amount: int,
    net_amount: int,
) -> list[JournalLineSpec]:
    """결제 확정 시 복식 부기 분개 행을 생성한다(0원 계정은 CHECK > 0 제약에 따라 생략)."""
    if gross_amount <= 0 or coupon_discount_amount < 0 or net_amount < 0:
        raise UnprocessableError("Invalid payment journal amounts")
    if gross_amount - coupon_discount_amount != net_amount:
        raise UnprocessableError("Payment journal amounts do not reconcile")

    lines: list[JournalLineSpec] = []
    if net_amount > 0:
        lines.append(
            JournalLineSpec(
                account_code="PG_RECEIVABLE",
                entry_side="DEBIT",
                amount=net_amount,
            )
        )
    if coupon_discount_amount > 0:
        lines.append(
            JournalLineSpec(
                account_code="COUPON_EXPENSE",
                entry_side="DEBIT",
                amount=coupon_discount_amount,
            )
        )
    lines.append(
        JournalLineSpec(
            account_code="SALES_REVENUE",
            entry_side="CREDIT",
            amount=gross_amount,
        )
    )
    _assert_balanced_lines(lines)
    return lines


def build_cancel_journal_lines(
    *,
    cancel_gross: int,
    cancel_coupon: int,
    cancel_cash: int,
) -> list[JournalLineSpec]:
    """부분·전액 취소 시 복식 부기 분개 행을 생성한다(0원 계정은 생략)."""
    if cancel_gross <= 0 or cancel_coupon < 0 or cancel_cash < 0:
        raise UnprocessableError("Invalid cancel journal amounts")
    if cancel_coupon + cancel_cash != cancel_gross:
        raise UnprocessableError("Cancel journal amounts do not reconcile")

    lines: list[JournalLineSpec] = [
        JournalLineSpec(
            account_code="SALES_REVENUE",
            entry_side="DEBIT",
            amount=cancel_gross,
        )
    ]
    if cancel_coupon > 0:
        lines.append(
            JournalLineSpec(
                account_code="COUPON_EXPENSE",
                entry_side="CREDIT",
                amount=cancel_coupon,
            )
        )
    if cancel_cash > 0:
        lines.append(
            JournalLineSpec(
                account_code="REFUND_PAYABLE",
                entry_side="CREDIT",
                amount=cancel_cash,
            )
        )
    _assert_balanced_lines(lines)
    return lines


class LedgerService:
    """Append-only 복식 정산 원장 분개 기록 및 조회 서비스(flush 전용)."""

    @staticmethod
    async def _append_journal(
        session: AsyncSession,
        *,
        tenant_id: UUID,
        order_id: UUID,
        payment_tx_id: UUID,
        event_type: LedgerEventType,
        lines: Sequence[JournalLineSpec],
        recorded_at: datetime | None = None,
    ) -> UUID:
        _assert_balanced_lines(lines)
        journal_id = uuid4()
        settlement_month = resolve_settlement_month_kst(recorded_at)
        entries = [
            SettlementLedger(
                tenant_id=tenant_id,
                journal_id=journal_id,
                order_id=order_id,
                payment_tx_id=payment_tx_id,
                event_type=event_type,
                account_code=line.account_code,
                entry_side=line.entry_side,
                amount=line.amount,
                settlement_month=settlement_month,
            )
            for line in lines
        ]
        session.add_all(entries)
        await session.flush()
        return journal_id

    @staticmethod
    async def record_payment_journal(
        session: AsyncSession,
        *,
        tenant_id: UUID,
        order_id: UUID,
        payment_tx_id: UUID,
        gross_amount: int,
        coupon_discount_amount: int,
        net_amount: int,
        recorded_at: datetime | None = None,
    ) -> UUID:
        """결제 승인 매출·쿠폰·PG 미수금 분개를 원장에 기록(flush)한다."""
        lines = build_payment_journal_lines(
            gross_amount=gross_amount,
            coupon_discount_amount=coupon_discount_amount,
            net_amount=net_amount,
        )
        return await LedgerService._append_journal(
            session,
            tenant_id=tenant_id,
            order_id=order_id,
            payment_tx_id=payment_tx_id,
            event_type="PAYMENT_CAPTURED",
            lines=lines,
            recorded_at=recorded_at,
        )

    @staticmethod
    async def record_cancel_journal(
        session: AsyncSession,
        *,
        tenant_id: UUID,
        order_id: UUID,
        payment_tx_id: UUID,
        is_full_cancel: bool,
        cancel_gross: int,
        cancel_coupon: int,
        cancel_cash: int,
        recorded_at: datetime | None = None,
    ) -> UUID:
        """부분·전액 취소 시 매출 차감·쿠폰 환입·환불 미지급금 분개를 원장에 기록(flush)한다."""
        lines = build_cancel_journal_lines(
            cancel_gross=cancel_gross,
            cancel_coupon=cancel_coupon,
            cancel_cash=cancel_cash,
        )
        event_type: LedgerEventType = "FULL_CANCEL" if is_full_cancel else "PARTIAL_CANCEL"
        return await LedgerService._append_journal(
            session,
            tenant_id=tenant_id,
            order_id=order_id,
            payment_tx_id=payment_tx_id,
            event_type=event_type,
            lines=lines,
            recorded_at=recorded_at,
        )

    @staticmethod
    async def list_order_entries(
        session: AsyncSession,
        tenant_id: UUID,
        order_id: UUID,
    ) -> list[LedgerEntryResponse]:
        """테넌트 소속 주문의 정산 원장 분개 내역을 기록 순으로 조회한다."""
        stmt = (
            select(SettlementLedger)
            .where(
                SettlementLedger.tenant_id == tenant_id,
                SettlementLedger.order_id == order_id,
            )
            .order_by(SettlementLedger.id.asc())
        )
        rows = list(await session.scalars(stmt))
        return [LedgerEntryResponse.model_validate(row) for row in rows]
