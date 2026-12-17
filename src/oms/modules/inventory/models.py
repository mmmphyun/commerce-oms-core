from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from oms.core.db import Base


class InventoryLot(Base):
    """SKU별 제조 로트 및 유통기한 가용 재고 테이블."""

    __tablename__ = "inventory_lots"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_inventory_lots_tenant_id_id"),
        UniqueConstraint(
            "tenant_id",
            "sku",
            "lot_number",
            name="uq_inventory_lots_tenant_sku_lot",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id"),
        nullable=False,
    )
    sku: Mapped[str] = mapped_column(String(64), nullable=False)
    lot_number: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[date] = mapped_column(Date, nullable=False)
    initial_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    available_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class InventoryAllocationHeader(Base):
    """주문 품목당 단일 할당을 강제하고 동시 부분 취소를 직렬화하는 할당 헤더 테이블."""

    __tablename__ = "inventory_allocation_headers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_alloc_headers_tenant_id_id"),
        UniqueConstraint(
            "tenant_id",
            "order_item_id",
            name="uq_alloc_headers_tenant_item",
        ),
        # order_items 대상 교차 모듈 복합 FK는 모듈 경계 격리를 위해 Alembic DDL로만 강제한다.
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id"),
        nullable=False,
    )
    order_item_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    sku: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    lock_strategy: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    allocations: Mapped[list["InventoryAllocation"]] = relationship(
        back_populates="header",
        lazy="raise",
        order_by="InventoryAllocation.id",
        overlaps="lot",
    )


class InventoryAllocation(Base):
    """주문 품목별 FEFO 로트 차감 및 원로트 복원 이력 테이블."""

    __tablename__ = "inventory_allocations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "order_item_id",
            "lot_id",
            name="uq_alloc_tenant_item_lot",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "header_id"],
            ["inventory_allocation_headers.tenant_id", "inventory_allocation_headers.id"],
            name="fk_alloc_header",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "lot_id"],
            ["inventory_lots.tenant_id", "inventory_lots.id"],
            name="fk_alloc_lot",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    header_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    order_item_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    lot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    allocated_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    released_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lock_strategy: Mapped[str] = mapped_column(String(16), nullable=False)

    header: Mapped[InventoryAllocationHeader] = relationship(
        back_populates="allocations",
        lazy="raise",
        overlaps="lot",
    )
    lot: Mapped[InventoryLot] = relationship(
        lazy="raise",
        overlaps="header,allocations",
    )
