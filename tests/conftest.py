from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from oms.core.config import get_settings
from oms.core.db import create_engine_from_settings, create_session_factory

TRUNCATE_SQL = """
TRUNCATE TABLE
    settlement_ledger,
    settlement_files,
    payment_refund_items,
    payment_transactions,
    idempotency_keys,
    inventory_allocations,
    inventory_allocation_headers,
    inventory_lots,
    order_items,
    orders,
    tenants
RESTART IDENTITY CASCADE;
"""


@pytest.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    """테스트 함수별 비동기 PostgreSQL 엔진을 생성하고 종료 시 정리한다."""
    engine = create_engine_from_settings(get_settings())
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """settlement_ledger DELETE 금지 트리거를 우회해 TRUNCATE로 격리된 세션을 제공한다."""
    session_factory: async_sessionmaker[AsyncSession] = create_session_factory(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(text(TRUNCATE_SQL))
    async with session_factory() as session:
        try:
            yield session
        finally:
            await session.rollback()
    async with db_engine.begin() as conn:
        await conn.execute(text(TRUNCATE_SQL))
