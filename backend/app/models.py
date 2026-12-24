from __future__ import annotations

import datetime as dt
import uuid
from typing import List

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _uuid() -> str:
    return str(uuid.uuid4())


class Team(Base):
    """A product team at Tomato that calls LLMs through this gateway."""

    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    routing_policy: Mapped[str] = mapped_column(
        String(32), default="cheapest"
    )  # cheapest | fastest | best_quality
    # M3 budgets & usage accounting (enforced in /v1/chat/completions)
    budget_inr: Mapped[float] = mapped_column(Float, default=500.0)
    token_budget: Mapped[int] = mapped_column(Integer, default=1_000_000)
    spent_inr: Mapped[float] = mapped_column(Float, default=0.0)
    spent_tokens: Mapped[int] = mapped_column(Integer, default=0)
    blocked_topics: Mapped[List[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow)

    api_keys: Mapped[List["ApiKey"]] = relationship(
        back_populates="team", cascade="all, delete-orphan"
    )


class ApiKey(Base):
    """Per-team Bearer API key. Only the SHA-256 hash is stored in the database."""

    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    team_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("teams.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120), default="default-key")
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    key_prefix: Mapped[str] = mapped_column(String(20), nullable=False)
    rpm_limit: Mapped[int] = mapped_column(Integer, default=60)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow)

    team: Mapped["Team"] = relationship(back_populates="api_keys")


class Trace(Base):
    """Per-request observability trace written asynchronously (never stores PII or keys)."""

    __tablename__ = "traces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    team_id: Mapped[str] = mapped_column(String(36), index=True)
    team_name: Mapped[str] = mapped_column(String(120), default="unknown")
    route_policy: Mapped[str] = mapped_column(String(32), default="cheapest")
    requested_model: Mapped[str] = mapped_column(String(100), default="auto")
    resolved_provider: Mapped[str] = mapped_column(String(32), default="")
    resolved_model: Mapped[str] = mapped_column(String(100), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False)
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    chaos_triggered: Mapped[bool] = mapped_column(Boolean, default=False)
    schema_repaired: Mapped[bool] = mapped_column(Boolean, default=False)
    pii_redacted_count: Mapped[int] = mapped_column(Integer, default=0)
    blocked_topic: Mapped[str] = mapped_column(String(120), default="")
    is_stream: Mapped[bool] = mapped_column(Boolean, default=False)
    status_code: Mapped[int] = mapped_column(Integer, default=200)
    error_type: Mapped[str] = mapped_column(String(64), default="")
    sanitized_prompt_preview: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow, index=True)
