from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import SemanticCacheEntry

logger = logging.getLogger("tomato.semantic_cache")

_PERSONAL_RE = re.compile(
    r"\b(i|me|my|mine|we|our|ours|myself|ourselves|personally|for me|for my|"
    r"should i|can i|do i|am i|my account|my health|my order)\b",
    re.IGNORECASE,
)
_TIME_SENSITIVE_RE = re.compile(
    r"\b(today|tonight|tomorrow|yesterday|now|right now|currently|current|latest|"
    r"recent|this week|this month|this year|weather|news|stock price|exchange rate|"
    r"time in|date in|live score)\b",
    re.IGNORECASE,
)
_MAX_QUERY_CHARS = 8000


class EmbeddingServiceError(Exception):
    """Raised when the configured Gemini embedding service is unavailable."""


def extract_cache_query(
    messages: List[Dict[str, Any]],
) -> Optional[Tuple[str, str]]:
    """Only cache a single user turn with an optional, exact system prompt."""
    if len(messages) not in (1, 2):
        return None
    system_prompt = ""
    user_text: Optional[str] = None
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if not isinstance(content, str):
            return None
        if role == "system" and not system_prompt:
            system_prompt = content
        elif role == "user" and user_text is None:
            user_text = content
        else:
            return None
    if user_text is None or len(user_text) > _MAX_QUERY_CHARS:
        return None
    if _PERSONAL_RE.search(user_text) or _TIME_SENSITIVE_RE.search(user_text):
        return None
    return user_text, system_prompt


def cache_fingerprint(
    requested_model: str,
    route_policy: str,
    system_prompt: str,
    payload: Dict[str, Any],
) -> str:
    settings = {
        key: value
        for key, value in payload.items()
        if key not in {"messages", "stream", "tools", "tool_choice"}
    }
    data = {
        "version": 1,
        "embedding_model": get_settings().gemini_embedding_model,
        "model": requested_model,
        "route_policy": route_policy,
        "system_prompt": system_prompt,
        "settings": settings,
    }
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def embed_query(text: str) -> List[float]:
    """Generate an embedding through the configured Gemini API, never an LLM provider."""
    settings = get_settings()
    if not settings.gemini_api_key:
        raise EmbeddingServiceError("Gemini embedding credentials are unavailable.")
    model = settings.gemini_embedding_model.strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent"
    body = {
        "model": f"models/{model}",
        "content": {
            "parts": [{"text": f"task: search result | query: {text}"}],
        },
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            response = await client.post(
                url,
                headers={"x-goog-api-key": settings.gemini_api_key},
                json=body,
            )
        if response.status_code >= 400:
            raise EmbeddingServiceError(
                f"Gemini embeddings returned HTTP {response.status_code}."
            )
        data = response.json()
    except httpx.HTTPError as exc:
        raise EmbeddingServiceError("Gemini embedding request failed.") from exc
    except ValueError as exc:
        raise EmbeddingServiceError("Gemini embedding response was invalid JSON.") from exc

    if not isinstance(data, dict):
        raise EmbeddingServiceError("Gemini embedding response had an invalid shape.")
    embedding = data.get("embedding") or {}
    if not isinstance(embedding, dict):
        raise EmbeddingServiceError("Gemini returned an invalid embedding object.")
    values = embedding.get("values")
    if not values:
        embeddings = data.get("embeddings") or []
        if not isinstance(embeddings, list):
            raise EmbeddingServiceError("Gemini returned an invalid embeddings list.")
        first_embedding = embeddings[0] if embeddings else {}
        if not isinstance(first_embedding, dict):
            raise EmbeddingServiceError("Gemini returned an invalid embedding item.")
        values = first_embedding.get("values")
    if not isinstance(values, list) or not values:
        raise EmbeddingServiceError("Gemini returned no embedding values.")
    try:
        result = [float(value) for value in values]
    except (TypeError, ValueError) as exc:
        raise EmbeddingServiceError("Gemini returned malformed embedding values.") from exc
    if not all(math.isfinite(value) for value in result):
        raise EmbeddingServiceError("Gemini returned non-finite embedding values.")
    return result


def cosine_similarity(left: List[float], right: List[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    try:
        pairs = [(float(a), float(b)) for a, b in zip(left, right)]
    except (TypeError, ValueError):
        return 0.0
    if not all(math.isfinite(a) and math.isfinite(b) for a, b in pairs):
        return 0.0
    dot = sum(a * b for a, b in pairs)
    left_norm = math.sqrt(sum(a * a for a, _ in pairs))
    right_norm = math.sqrt(sum(b * b for _, b in pairs))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


async def find_cache_hit(
    db: AsyncSession,
    *,
    team_id: str,
    fingerprint: str,
    embedding: List[float],
    candidates: List[Tuple[str, str]],
    threshold: float,
) -> Optional[SemanticCacheEntry]:
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    try:
        await db.execute(
            delete(SemanticCacheEntry).where(
                SemanticCacheEntry.team_id == team_id,
                SemanticCacheEntry.expires_at <= now,
            )
        )
        rows = (
            await db.execute(
                select(SemanticCacheEntry)
                .where(
                    SemanticCacheEntry.team_id == team_id,
                    SemanticCacheEntry.fingerprint == fingerprint,
                    SemanticCacheEntry.expires_at > now,
                )
                .order_by(SemanticCacheEntry.created_at.desc())
                .limit(100)
            )
        ).scalars().all()
        best: Optional[SemanticCacheEntry] = None
        best_score = threshold
        for row in rows:
            if (row.resolved_provider, row.resolved_model) not in candidates:
                continue
            score = cosine_similarity(embedding, row.embedding)
            if score >= best_score:
                best = row
                best_score = score
        await db.commit()
        return best
    except Exception as exc:
        try:
            await db.rollback()
        except SQLAlchemyError as rollback_exc:
            logger.warning(
                "semantic_cache_lookup_rollback_failed error_type=%s",
                type(rollback_exc).__name__,
            )
        logger.warning(
            "semantic_cache_lookup_failed error_type=%s", type(exc).__name__
        )
        return None


async def store_cache_entry(
    session_factory,
    *,
    team_id: str,
    fingerprint: str,
    embedding: List[float],
    response_json: Dict[str, Any],
    resolved_provider: str,
    resolved_model: str,
) -> None:
    settings = get_settings()
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    row = SemanticCacheEntry(
        team_id=team_id,
        fingerprint=fingerprint,
        embedding=[round(value, 7) for value in embedding],
        response_json=response_json,
        resolved_provider=resolved_provider,
        resolved_model=resolved_model,
        created_at=now,
        expires_at=now + dt.timedelta(seconds=settings.semantic_cache_ttl_seconds),
    )
    try:
        async with session_factory() as db:
            db.add(row)
            await db.commit()
    except Exception as exc:
        logger.warning(
            "semantic_cache_store_failed team_id=%s error_type=%s",
            team_id,
            type(exc).__name__,
        )
