"""이중 할당 물리 차단을 위한 inventory_allocation_headers 테이블 및 복합 FK 추가.

Revision ID: 0002_add_allocation_headers
Revises: 0001_initial_schema
Create Date: 2026-12-17 09:50:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_add_allocation_headers"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "inventory_allocation_headers",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_item_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sku", sa.String(length=64), nullable=False),
        sa.Column("requested_qty", sa.Integer(), nullable=False),
        sa.Column("lock_strategy", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_inventory_allocation_headers"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_alloc_headers_tenant"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_alloc_headers_tenant_id_id"),
        # 다중 로트 분할 할당(1:N) 구조에서도 주문 품목당 1회만 할당되도록 DDL 계층에서 차단한다.
        sa.UniqueConstraint(
            "tenant_id",
            "order_item_id",
            name="uq_alloc_headers_tenant_item",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_item_id"],
            ["order_items.tenant_id", "order_items.id"],
            name="fk_alloc_headers_order_item",
        ),
        sa.CheckConstraint("requested_qty > 0", name="chk_alloc_headers_qty"),
        sa.CheckConstraint(
            "lock_strategy IN ('PESSIMISTIC', 'OPTIMISTIC')",
            name="chk_alloc_headers_strategy",
        ),
    )

    op.add_column(
        "inventory_allocations",
        sa.Column("header_id", postgresql.UUID(as_uuid=True), nullable=False),
    )
    op.create_foreign_key(
        "fk_alloc_header",
        "inventory_allocations",
        "inventory_allocation_headers",
        ["tenant_id", "header_id"],
        ["tenant_id", "id"],
    )
    op.create_index(
        "idx_alloc_tenant_header",
        "inventory_allocations",
        ["tenant_id", "header_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_alloc_tenant_header", table_name="inventory_allocations")
    op.drop_constraint("fk_alloc_header", "inventory_allocations", type_="foreignkey")
    op.drop_column("inventory_allocations", "header_id")
    op.drop_table("inventory_allocation_headers")
