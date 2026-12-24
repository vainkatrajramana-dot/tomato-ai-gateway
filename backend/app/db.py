from __future__ import annotations

import logging
from typing import Any, AsyncGenerator, Dict, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def normalize_database_url(raw_url: str) -> Tuple[str, Dict[str, Any]]:
    """Convert Neon/Supabase postgres URLs cleanly for SQLAlchemy + asyncpg."""
    url = raw_url.strip()
    connect_args: Dict[str, Any] = {}

    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://") and "+asyncpg" not in url:
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    if url.startswith("postgresql+asyncpg://"):
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        sslmode = query.pop("sslmode", None)
        query.pop("channel_binding", None)
        if sslmode and sslmode != "disable":
            connect_args["ssl"] = True
        url = urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )
    elif url.startswith("sqlite"):
        connect_args["check_same_thread"] = False

    return url, connect_args


_settings = get_settings()
_db_url, _connect_args = normalize_database_url(_settings.database_url)
_engine_kwargs: Dict[str, Any] = {
    "echo": False,
    "future": True,
    "connect_args": _connect_args,
}
if _db_url.startswith("postgresql"):
    _engine_kwargs["pool_pre_ping"] = True

engine = create_async_engine(_db_url, **_engine_kwargs)
AsyncSessionLocal = async_sessionmaker(
    bind=engine, class_=AsyncSession, expire_on_commit=False
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session


def _add_missing_columns(sync_conn) -> None:
    """Safely add columns introduced in later steps to an existing DB."""
    insp = inspect(sync_conn)
    table_names = set(insp.get_table_names())
    migrations = {
        "teams": {
            "routing_policy": "VARCHAR(32) DEFAULT 'cheapest'",
            "budget_inr": "FLOAT DEFAULT 500.0",
            "token_budget": "INTEGER DEFAULT 1000000",
            "spent_inr": "FLOAT DEFAULT 0.0",
            "spent_tokens": "INTEGER DEFAULT 0",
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
    """Create database tables (and add new columns cleanly if upgrading)."""
    from app import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
