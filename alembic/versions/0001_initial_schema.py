"""초기 9개 테이블, 복합 FK, FEFO 부분 인덱스 및 원장 무결성 트리거 생성.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-16 08:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tenants",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_tenants"),
        sa.UniqueConstraint("code", name="uq_tenants_code"),
    )

    op.create_table(
        "orders",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("external_order_id", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("gross_amount", sa.BigInteger(), nullable=False),
        sa.Column("coupon_discount_amount", sa.BigInteger(), nullable=False),
        sa.Column("net_amount", sa.BigInteger(), nullable=False),
        sa.Column(
            "refunded_amount",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("coupon_code", sa.String(length=64), nullable=True),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("ordered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_orders"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_orders_tenant"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_orders_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "channel",
            "external_order_id",
            name="uq_orders_tenant_channel_ext",
        ),
        sa.CheckConstraint(
            "channel IN ('COUPANG', 'SMARTSTORE', 'OWN_MALL')",
            name="chk_orders_channel",
        ),
        sa.CheckConstraint(
            "status IN ('CREATED', 'ALLOCATED', 'PAID', "
            "'PARTIALLY_CANCELLED', 'CANCELLED', 'FAILED')",
            name="chk_orders_status",
        ),
        sa.CheckConstraint(
            "gross_amount >= 0 AND coupon_discount_amount >= 0 "
            "AND net_amount >= 0 AND gross_amount - coupon_discount_amount = net_amount",
            name="chk_orders_amount_eq",
        ),
        sa.CheckConstraint(
            "refunded_amount >= 0 AND refunded_amount <= net_amount",
            name="chk_orders_refund_cap",
        ),
    )
    op.create_index(
        "idx_orders_tenant_status_ordered",
        "orders",
        ["tenant_id", "status", sa.text("ordered_at DESC")],
    )

    op.create_table(
        "order_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sku", sa.String(length=64), nullable=False),
        sa.Column("product_name", sa.String(length=200), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column(
            "cancelled_quantity",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("unit_price", sa.BigInteger(), nullable=False),
        sa.Column("gross_amount", sa.BigInteger(), nullable=False),
        sa.Column("allocated_coupon_amount", sa.BigInteger(), nullable=False),
        sa.Column("net_amount", sa.BigInteger(), nullable=False),
        sa.Column(
            "refunded_amount",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "refunded_coupon_amount",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_order_items"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_order_items_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            name="fk_order_items_order",
        ),
        sa.CheckConstraint(
            "quantity > 0 AND cancelled_quantity >= 0 AND cancelled_quantity <= quantity",
            name="chk_order_items_qty",
        ),
        sa.CheckConstraint(
            "unit_price >= 0 AND gross_amount = quantity * unit_price "
            "AND allocated_coupon_amount >= 0 "
            "AND net_amount = gross_amount - allocated_coupon_amount",
            name="chk_order_items_amounts",
        ),
        sa.CheckConstraint(
            "refunded_amount >= 0 AND refunded_amount <= net_amount "
            "AND refunded_coupon_amount >= 0 "
            "AND refunded_coupon_amount <= allocated_coupon_amount",
            name="chk_order_items_refund_caps",
        ),
    )
    op.create_index("idx_order_items_tenant_order", "order_items", ["tenant_id", "order_id"])
    op.create_index("idx_order_items_tenant_sku", "order_items", ["tenant_id", "sku"])

    op.create_table(
        "inventory_lots",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sku", sa.String(length=64), nullable=False),
        sa.Column("lot_number", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.Date(), nullable=False),
        sa.Column("initial_qty", sa.Integer(), nullable=False),
        sa.Column("available_qty", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_inventory_lots"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_inventory_lots_tenant"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_inventory_lots_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "sku",
            "lot_number",
            name="uq_inventory_lots_tenant_sku_lot",
        ),
        sa.CheckConstraint(
            "initial_qty >= 0 AND available_qty >= 0 AND available_qty <= initial_qty",
            name="chk_inventory_lots_qty",
        ),
        sa.CheckConstraint("version >= 1", name="chk_inventory_lots_version"),
    )
    # 소진된 과거 로트를 인덱스에서 제외하고, 동일 만료일 로트 간 락 순서를 id ASC로 고정한다.
    op.create_index(
        "idx_inventory_lots_fefo",
        "inventory_lots",
        ["tenant_id", "sku", sa.text("expires_at ASC"), sa.text("id ASC")],
        postgresql_where=sa.text("available_qty > 0"),
    )

    op.create_table(
        "inventory_allocations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_item_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("allocated_qty", sa.Integer(), nullable=False),
        sa.Column("released_qty", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("lock_strategy", sa.String(length=16), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_inventory_allocations"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_item_id"],
            ["order_items.tenant_id", "order_items.id"],
            name="fk_alloc_order_item",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "lot_id"],
            ["inventory_lots.tenant_id", "inventory_lots.id"],
            name="fk_alloc_lot",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "order_item_id",
            "lot_id",
            name="uq_alloc_tenant_item_lot",
        ),
        sa.CheckConstraint(
            "allocated_qty > 0 AND released_qty >= 0 AND released_qty <= allocated_qty",
            name="chk_alloc_qty",
        ),
        sa.CheckConstraint(
            "lock_strategy IN ('PESSIMISTIC', 'OPTIMISTIC')",
            name="chk_alloc_strategy",
        ),
    )
    op.create_index(
        "idx_alloc_tenant_order_item", "inventory_allocations", ["tenant_id", "order_item_id"]
    )
    op.create_index("idx_alloc_tenant_lot", "inventory_allocations", ["tenant_id", "lot_id"])

    op.create_table(
        "idempotency_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("endpoint", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_idempotency_keys"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_idempotency_keys_tenant"),
        sa.UniqueConstraint(
            "tenant_id",
            "endpoint",
            "idempotency_key",
            name="uq_idem_tenant_endpoint_key",
        ),
        sa.CheckConstraint(
            "status IN ('PROCESSING', 'COMPLETED', 'FAILED')",
            name="chk_idem_status",
        ),
        sa.CheckConstraint("attempt_count >= 1", name="chk_idem_attempt"),
    )
    op.create_index(
        "idx_idem_processing_lease",
        "idempotency_keys",
        ["locked_until"],
        postgresql_where=sa.text("status = 'PROCESSING'"),
    )

    op.create_table(
        "payment_transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("tx_type", sa.String(length=24), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("pg_transaction_id", sa.String(length=128), nullable=True),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_payment_transactions"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_payment_tx_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            name="fk_payment_tx_order",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "tx_type",
            "idempotency_key",
            name="uq_payment_tx_tenant_type_idem",
        ),
        sa.CheckConstraint(
            "tx_type IN ('CHARGE', 'PARTIAL_REFUND', 'FULL_REFUND')",
            name="chk_payment_tx_type",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'SUCCEEDED', 'FAILED')",
            name="chk_payment_tx_status",
        ),
        sa.CheckConstraint("amount > 0", name="chk_payment_tx_amount"),
    )
    op.create_index(
        "idx_payment_tx_tenant_order",
        "payment_transactions",
        ["tenant_id", "order_id", sa.text("created_at DESC")],
    )

    op.create_table(
        "settlement_ledger",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("journal_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("payment_tx_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("account_code", sa.String(length=32), nullable=False),
        sa.Column("entry_side", sa.String(length=8), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("settlement_month", sa.CHAR(length=7), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_settlement_ledger"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            name="fk_ledger_order",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "payment_tx_id"],
            ["payment_transactions.tenant_id", "payment_transactions.id"],
            name="fk_ledger_payment_tx",
        ),
        sa.CheckConstraint(
            "event_type IN ('PAYMENT_CAPTURED', 'PARTIAL_CANCEL', 'FULL_CANCEL')",
            name="chk_ledger_event",
        ),
        sa.CheckConstraint(
            "account_code IN ('PG_RECEIVABLE', 'SALES_REVENUE', "
            "'COUPON_EXPENSE', 'REFUND_PAYABLE')",
            name="chk_ledger_account",
        ),
        sa.CheckConstraint(
            "entry_side IN ('DEBIT', 'CREDIT')",
            name="chk_ledger_side",
        ),
        sa.CheckConstraint("amount > 0", name="chk_ledger_amount"),
        sa.CheckConstraint(
            "settlement_month ~ '^[0-9]{4}-[0-9]{2}$'",
            name="chk_ledger_month",
        ),
    )
    op.create_index(
        "idx_ledger_tenant_month_id",
        "settlement_ledger",
        ["tenant_id", "settlement_month", sa.text("id ASC")],
    )
    op.create_index(
        "idx_ledger_tenant_journal",
        "settlement_ledger",
        ["tenant_id", "journal_id"],
    )
    op.create_index(
        "idx_ledger_tenant_order",
        "settlement_ledger",
        ["tenant_id", "order_id"],
    )

    op.create_table(
        "settlement_files",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("direction", sa.String(length=24), nullable=False),
        sa.Column("settlement_month", sa.CHAR(length=7), nullable=False),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("content_type", sa.String(length=128), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("etag", sa.String(length=128), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_settlement_files"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_settlement_files_tenant"),
        sa.UniqueConstraint("object_key", name="uq_settlement_files_object_key"),
        sa.CheckConstraint(
            "direction IN ('UPLOAD_EXTERNAL', 'EXPORT_MONTHLY')",
            name="chk_settlement_files_dir",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'READY', 'FAILED')",
            name="chk_settlement_files_status",
        ),
        sa.CheckConstraint(
            "settlement_month ~ '^[0-9]{4}-[0-9]{2}$'",
            name="chk_settlement_files_month",
        ),
    )
    op.create_index(
        "idx_settlement_files_tenant_month",
        "settlement_files",
        ["tenant_id", "settlement_month", "direction", sa.text("created_at DESC")],
    )

    # 원장 행 수정/삭제를 DB 레벨에서 원천 차단해 Append-only 불변성을 보장한다.
    op.execute(
        """
        CREATE FUNCTION prevent_settlement_ledger_mutation()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'settlement_ledger is append-only; % is prohibited', TG_OP
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_settlement_ledger_no_mutate
        BEFORE UPDATE OR DELETE ON settlement_ledger
        FOR EACH ROW
        EXECUTE FUNCTION prevent_settlement_ledger_mutation();
        """
    )

    # 복식 분개 다건 INSERT 완료 후 COMMIT 직전에 차변=대변 합계를 검증한다.
    op.execute(
        """
        CREATE FUNCTION verify_settlement_journal_balanced()
        RETURNS TRIGGER AS $$
        DECLARE
            imbalance BIGINT;
        BEGIN
            SELECT COALESCE(
                SUM(CASE WHEN entry_side = 'DEBIT' THEN amount ELSE -amount END),
                0
            )
            INTO imbalance
            FROM settlement_ledger
            WHERE tenant_id = NEW.tenant_id
              AND journal_id = NEW.journal_id;

            IF imbalance <> 0 THEN
                RAISE EXCEPTION 'Unbalanced settlement journal % (diff=%)',
                    NEW.journal_id, imbalance
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_settlement_ledger_balanced
        AFTER INSERT ON settlement_ledger
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION verify_settlement_journal_balanced();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_settlement_ledger_balanced ON settlement_ledger;")
    op.execute("DROP FUNCTION IF EXISTS verify_settlement_journal_balanced();")
    op.execute("DROP TRIGGER IF EXISTS trg_settlement_ledger_no_mutate ON settlement_ledger;")
    op.execute("DROP FUNCTION IF EXISTS prevent_settlement_ledger_mutation();")

    op.drop_index("idx_settlement_files_tenant_month", table_name="settlement_files")
    op.drop_table("settlement_files")

    op.drop_index("idx_ledger_tenant_order", table_name="settlement_ledger")
    op.drop_index("idx_ledger_tenant_journal", table_name="settlement_ledger")
    op.drop_index("idx_ledger_tenant_month_id", table_name="settlement_ledger")
    op.drop_table("settlement_ledger")

    op.drop_index("idx_payment_tx_tenant_order", table_name="payment_transactions")
    op.drop_table("payment_transactions")

    op.drop_index("idx_idem_processing_lease", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")

    op.drop_index("idx_alloc_tenant_lot", table_name="inventory_allocations")
    op.drop_index("idx_alloc_tenant_order_item", table_name="inventory_allocations")
    op.drop_table("inventory_allocations")

    op.drop_index("idx_inventory_lots_fefo", table_name="inventory_lots")
    op.drop_table("inventory_lots")

    op.drop_index("idx_order_items_tenant_sku", table_name="order_items")
    op.drop_index("idx_order_items_tenant_order", table_name="order_items")
    op.drop_table("order_items")

    op.drop_index("idx_orders_tenant_status_ordered", table_name="orders")
    op.drop_table("orders")

    op.drop_table("tenants")
