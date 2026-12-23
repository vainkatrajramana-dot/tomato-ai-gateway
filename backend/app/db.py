from __future__ import annotations

import logging
from typing import AsyncGenerator

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


_settings = get_settings()
_engine_kwargs = {"echo": False, "future": True}
if not _settings.is_postgres:
    _engine_kwargs["connect_args"] = {"check_same_thread": False}

engine = create_async_engine(_settings.database_url, **_engine_kwargs)
AsyncSessionLocal = async_sessionmaker(
    bind=engine, class_=AsyncSession, expire_on_commit=False
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session


def _add_missing_columns(sync_conn) -> None:
    """Safely add columns introduced in later steps to an existing local DB."""
    insp = inspect(sync_conn)
    table_names = set(insp.get_table_names())
    migrations = {
        "teams": {
            "routing_policy": "VARCHAR(32) DEFAULT 'cheapest'",
            "budget_inr": "FLOAT DEFAULT 500.0",
            "token_budget": "INTEGER DEFAULT 1000000",
            "blocked_topics": "JSON DEFAULT '[]'",
        },
        "api_keys": {
            "rpm_limit": "INTEGER DEFAULT 60",
        },
    }
    for table, cols in migrations.items():
        if table not in table_names:
            continue
        existing = {c["name"] for c in insp.get_columns(table)}
        for col, ddl in cols.items():
            if col not in existing:
                sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                logger.info("Added missing column %s.%s", table, col)


async def init_db() -> None:
    """Create database tables (and add new columns cleanly if upgrading from M1)."""
    from app import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
