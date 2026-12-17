"""전액 쿠폰 0원 결제 허용 및 품목별 부분 취소 감사 테이블(payment_refund_items) 추가.

Revision ID: 0003_payments_zero_amount_and_refund_items
Revises: 0002_add_allocation_headers
Create Date: 2026-12-17 12:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_payments_zero_amount_and_refund_items"
down_revision: str | Sequence[str] | None = "0002_add_allocation_headers"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 100% 쿠폰 할인 주문(net_amount == 0)의 결제·환불 이력 수용을 위해 amount >= 0으로 완화한다.
    op.drop_constraint("chk_payment_tx_amount", "payment_transactions", type_="check")
    op.create_check_constraint(
        "chk_payment_tx_amount",
        "payment_transactions",
        "amount >= 0",
    )

    op.create_table(
        "payment_refund_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("payment_tx_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_item_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cancelled_qty", sa.Integer(), nullable=False),
        sa.Column("refunded_gross_amount", sa.BigInteger(), nullable=False),
        sa.Column("refunded_coupon_amount", sa.BigInteger(), nullable=False),
        sa.Column("refunded_cash_amount", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_payment_refund_items"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_refund_items_tenant"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "payment_tx_id"],
            ["payment_transactions.tenant_id", "payment_transactions.id"],
            name="fk_refund_items_payment_tx",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_item_id"],
            ["order_items.tenant_id", "order_items.id"],
            name="fk_refund_items_order_item",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "payment_tx_id",
            "order_item_id",
            name="uq_refund_items_tx_item",
        ),
        sa.CheckConstraint("cancelled_qty > 0", name="chk_refund_items_qty"),
        sa.CheckConstraint(
            "refunded_gross_amount >= 0 AND refunded_coupon_amount >= 0 "
            "AND refunded_cash_amount >= 0 "
            "AND refunded_gross_amount - refunded_coupon_amount = refunded_cash_amount",
            name="chk_refund_items_amounts",
        ),
    )
    op.create_index(
        "idx_refund_items_tenant_tx",
        "payment_refund_items",
        ["tenant_id", "payment_tx_id"],
    )
    op.create_index(
        "idx_refund_items_tenant_order_item",
        "payment_refund_items",
        ["tenant_id", "order_item_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_refund_items_tenant_order_item", table_name="payment_refund_items")
    op.drop_index("idx_refund_items_tenant_tx", table_name="payment_refund_items")
    op.drop_table("payment_refund_items")

    op.drop_constraint("chk_payment_tx_amount", "payment_transactions", type_="check")
    op.create_check_constraint(
        "chk_payment_tx_amount",
        "payment_transactions",
        "amount > 0",
    )
