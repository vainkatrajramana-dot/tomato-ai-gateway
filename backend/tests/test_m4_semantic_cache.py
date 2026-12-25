from __future__ import annotations

import asyncio
import importlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone

import httpx
import pytest_asyncio
from sqlalchemy import select, update

from app.config import get_settings
from app.models import SemanticCacheEntry
from app.providers.openai_compat import GeminiProvider, GroqProvider
from app.providers.registry import get_provider_registry, reset_provider_registry
from app.state_store import reset_state_store
from app.traces import get_trace_pipeline, reset_trace_pipeline


@pytest_asyncio.fixture()
async def m4_env(monkeypatch):
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_db.name}")
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("GROQ_API_KEY", "m4-test-groq")
    monkeypatch.setenv("GEMINI_API_KEY", "m4-test-gemini")
    monkeypatch.setenv("SEMANTIC_CACHE_ENABLED", "true")
    monkeypatch.setenv("SEMANTIC_CACHE_THRESHOLD", "0.99")
    monkeypatch.setenv("SEMANTIC_CACHE_TTL_SECONDS", "300")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "m4-dash-pass")

    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()
    reset_trace_pipeline()

    from app import db as app_db
    from app import main as app_main
    from app import models as app_models

    importlib.reload(app_db)
    importlib.reload(app_models)
    importlib.reload(app_main)
    await app_db.init_db()
    await get_trace_pipeline().init()

    provider_calls = []
    embedding_inputs = []
    fail_state = {"enabled": False}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][-1]["content"]
        provider_calls.append(prompt)
        if fail_state["enabled"]:
            return httpx.Response(400, json={"error": {"message": "test upstream failure"}})
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-m4-{len(provider_calls)}",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": f"answer-{len(provider_calls)}"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
            },
        )

    async def mock_embedding(text: str):
        embedding_inputs.append(text)
        lowered = text.lower()
        if "[redacted_phone]" in lowered:
            return [0.0, 0.0]
        if "volcano" in lowered:
            return [0.0, 1.0]
        if "9876543210" in text:
            return [0.0, 0.0]
        if "recommended method" in lowered or "recommended way" in lowered:
            return [0.995, 0.1]
        if "basil" in lowered:
            return [1.0, 0.0]
        return [0.0, 0.0]

    transport = httpx.MockTransport(handler)
    registry = get_provider_registry()
    registry.adapters["groq"] = GroqProvider(transport=transport)
    registry.adapters["gemini"] = GeminiProvider(transport=transport)
    app_main.embed_query = mock_embedding

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_main.app), base_url="http://test"
    ) as client:
        yield client, app_db.AsyncSessionLocal, provider_calls, embedding_inputs, fail_state

    await app_db.engine.dispose()
    try:
        os.remove(tmp_db.name)
    except OSError:
        pass
    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()
    reset_trace_pipeline()


async def _new_key(client, name):
    response = await client.post("/api/eval/team", json={"name": name})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['api_key']}"}


def _payload(text, system="Answer briefly.", **settings):
    return {
        "model": "openai/gpt-oss-20b",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ],
        **settings,
    }


async def test_semantic_cache_scoping_redaction_threshold_ttl_and_dashboard(m4_env):
    client, session_factory, provider_calls, embedding_inputs, _ = m4_env
    headers_a = await _new_key(client, "M4 Team A")
    headers_b = await _new_key(client, "M4 Team B")

    pii = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Basil storage with phone 9876543210"),
    )
    assert pii.status_code == 200
    assert pii.headers["X-Tomato-Cache"] == "MISS"
    assert "9876543210" not in embedding_inputs[-1]
    assert "[REDACTED_PHONE]" in embedding_inputs[-1]

    first = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Best way to store basil leaves"),
    )
    similar = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Recommended method for keeping basil fresh"),
    )
    assert first.headers["X-Tomato-Cache"] == "MISS"
    assert similar.headers["X-Tomato-Cache"] == "HIT"
    assert similar.json()["choices"][0]["message"]["content"] == first.json()["choices"][0]["message"]["content"]
    assert similar.json()["id"] != first.json()["id"]

    isolated = await client.post(
        "/v1/chat/completions",
        headers=headers_b,
        json=_payload("Recommended method for keeping basil fresh"),
    )
    assert isolated.headers["X-Tomato-Cache"] == "MISS"

    changed_system = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Recommended method for keeping basil fresh", system="Answer in one sentence."),
    )
    changed_setting = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Recommended method for keeping basil fresh", temperature=0.1),
    )
    changed_model = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload(
            "Recommended method for keeping basil fresh",
            model="gemini-3.5-flash-lite",
        ),
    )
    assert changed_system.headers["X-Tomato-Cache"] == "MISS"
    assert changed_setting.headers["X-Tomato-Cache"] == "MISS"
    assert changed_model.headers["X-Tomato-Cache"] == "MISS"

    unrelated = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Facts about volcano formation"),
    )
    assert unrelated.headers["X-Tomato-Cache"] == "MISS"

    settings = get_settings()
    settings.semantic_cache_threshold = 1.0
    above_threshold = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Recommended method for keeping basil fresh"),
    )
    assert above_threshold.headers["X-Tomato-Cache"] == "MISS"
    settings.semantic_cache_threshold = 0.99

    team_id = await _team_id(headers_a)
    async with session_factory() as db:
        await db.execute(
            update(SemanticCacheEntry)
            .where(SemanticCacheEntry.team_id == team_id)
            .values(expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1))
        )
        await db.commit()
    expired = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload("Best way to store basil leaves"),
    )
    assert expired.headers["X-Tomato-Cache"] == "MISS"

    initial_calls = len(provider_calls)
    embedding_count = len(embedding_inputs)
    for text in ("How should I store basil?", "Basil weather today"):
        bypass = await client.post(
            "/v1/chat/completions", headers=headers_a, json=_payload(text)
        )
        assert bypass.headers["X-Tomato-Cache"] == "BYPASS"
    tool_bypass = await client.post(
        "/v1/chat/completions",
        headers=headers_a,
        json=_payload(
            "Best way to store basil leaves",
            tools=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
        ),
    )
    assert tool_bypass.headers["X-Tomato-Cache"] == "BYPASS"
    assert len(embedding_inputs) == embedding_count
    assert len(provider_calls) == initial_calls + 3

    import asyncio

    await asyncio.sleep(0.05)
    await get_trace_pipeline().flush_once(session_factory)
    metrics = await client.get("/api/metrics", auth=("admin", "m4-dash-pass"))
    assert metrics.status_code == 200
    assert metrics.json()["cache_hit_rate"] > 0
    dashboard = await client.get("/dashboard", auth=("admin", "m4-dash-pass"))
    assert dashboard.status_code == 200
    assert "Cache Hit Rate" in dashboard.text


async def test_semantic_cache_skips_errors_and_bypasses_when_embeddings_fail(m4_env, monkeypatch):
    client, _, provider_calls, embedding_inputs, fail_state = m4_env
    headers = await _new_key(client, "M4 Failure Handling")
    payload = _payload("A general guide to basil storage")

    fail_state["enabled"] = True
    failed = await client.post("/v1/chat/completions", headers=headers, json=payload)
    assert failed.status_code >= 400
    fail_state["enabled"] = False

    recovered = await client.post("/v1/chat/completions", headers=headers, json=payload)
    assert recovered.status_code == 200
    assert recovered.headers["X-Tomato-Cache"] == "MISS"
    assert len(provider_calls) > 1

    from app import main as app_main
    from app.semantic_cache import EmbeddingServiceError

    async def unavailable(_text):
        raise EmbeddingServiceError("synthetic embedding failure")

    monkeypatch.setattr(app_main, "embed_query", unavailable)
    bypass = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json=_payload("A general guide to basil storage with another prompt"),
    )
    assert bypass.status_code == 200
    assert bypass.headers["X-Tomato-Cache"] == "BYPASS"


async def _team_id(headers):
    from app.security import hash_api_key
    from app.models import ApiKey
    from sqlalchemy import select

    key = headers["Authorization"].split(" ", 1)[1]
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(ApiKey.team_id).where(ApiKey.key_hash == hash_api_key(key)))
        ).scalar_one()
