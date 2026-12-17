from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CHAR,
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from oms.core.db import Base


class IdempotencyKey(Base):
    """3상태(PROCESSING/COMPLETED/FAILED) 및 Lease TTL 멱등성 제어 테이블."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "endpoint",
            "idempotency_key",
            name="uq_idem_tenant_endpoint_key",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    locked_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class PaymentTransaction(Base):
    """결제 승인(CHARGE) 및 환불(PARTIAL_REFUND/FULL_REFUND) 트랜잭션 이력 테이블."""

    __tablename__ = "payment_transactions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_payment_tx_tenant_id_id"),
        UniqueConstraint(
            "tenant_id",
            "tx_type",
            "idempotency_key",
            name="uq_payment_tx_tenant_type_idem",
        ),
        # order_id 대상 교차 모듈 복합 FK는 모듈 경계 격리를 위해 Alembic DDL로만 강제한다.
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id"),
        nullable=False,
    )
    order_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    tx_type: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pg_transaction_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    refund_items: Mapped[list["PaymentRefundItem"]] = relationship(
        back_populates="payment_transaction",
        lazy="raise",
        order_by="PaymentRefundItem.id",
    )


class PaymentRefundItem(Base):
    """부분·전액 취소 트랜잭션별 품목 취소 상세 영구 감사 테이블."""

    __tablename__ = "payment_refund_items"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "payment_tx_id",
            "order_item_id",
            name="uq_refund_items_tx_item",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "payment_tx_id"],
            ["payment_transactions.tenant_id", "payment_transactions.id"],
            name="fk_refund_items_payment_tx",
        ),
        # order_item_id 대상 교차 모듈 복합 FK는 Alembic 0003 DDL로만 강제한다.
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    payment_tx_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    order_item_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    cancelled_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    refunded_gross_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    refunded_coupon_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    refunded_cash_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    payment_transaction: Mapped[PaymentTransaction] = relationship(
        back_populates="refund_items",
        lazy="raise",
    )
