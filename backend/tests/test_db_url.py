"""Tests for production Postgres/Neon URL normalization."""

from app.db import normalize_database_url


def test_normalize_neon_postgres_url():
    raw = "postgresql://user:pass@ep-cool.neon.tech/neondb?sslmode=require&channel_binding=require"
    url, kwargs = normalize_database_url(raw)
    assert url == "postgresql+asyncpg://user:pass@ep-cool.neon.tech/neondb"
    assert kwargs == {"ssl": True}


def test_normalize_postgres_scheme():
    url, kwargs = normalize_database_url("postgres://u:p@host/db?sslmode=require")
    assert url == "postgresql+asyncpg://u:p@host/db"
    assert kwargs == {"ssl": True}


def test_normalize_sqlite_url():
    url, kwargs = normalize_database_url("sqlite+aiosqlite:///./tomato.db")
    assert url == "sqlite+aiosqlite:///./tomato.db"
    assert kwargs == {"check_same_thread": False}
