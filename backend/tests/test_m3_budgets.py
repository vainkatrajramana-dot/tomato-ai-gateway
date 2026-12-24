"""Automated unit/integration tests for Step 5 (M3: Budgets, Rate Limits & Usage Accounting)."""

from __future__ import annotations

import importlib
import json
import os
import tempfile
from typing import AsyncIterator

import httpx
import pytest_asyncio

from app.config import get_settings
from app.providers.openai_compat import GeminiProvider, GroqProvider
from app.providers.registry import get_provider_registry, reset_provider_registry
from app.state_store import get_state_store, reset_state_store


class _SSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for c in self._chunks:
            yield c.encode("utf-8")


@pytest_asyncio.fixture()
async def m3_env(monkeypatch):
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_db.name}")
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")

    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()

    from app import db as app_db
    from app import main as app_main
    from app import models as app_models

    importlib.reload(app_db)
    importlib.reload(app_models)
    importlib.reload(app_main)

    await app_db.init_db()
    await get_state_store().init()

    calls = {"count": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            events = [
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]})}\n\n',
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "x_groq": {"usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}})}\n\n',
                "data: [DONE]\n\n",
            ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSEStream(events))

        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-m3",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24},
            },
        )

    mock = httpx.MockTransport(handler)
    reg = get_provider_registry()
    reg.adapters["groq"] = GroqProvider(transport=mock)
    reg.adapters["gemini"] = GeminiProvider(transport=mock)

    transport = httpx.ASGITransport(app=app_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, calls

    await app_db.engine.dispose()
    try:
        os.remove(tmp_db.name)
    except OSError:
        pass
    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()


async def test_rpm_limit_returns_429(m3_env):
    client, calls = m3_env
    key = (await client.post("/api/eval/team", json={"rpm": 2, "budget_inr": 100})).json()["api_key"]
    hdrs = {"Authorization": f"Bearer {key}"}

    r1 = await client.post("/v1/chat/completions", headers=hdrs, json={"model": "auto", "messages": [{"role": "user", "content": "1"}]})
    r2 = await client.post("/v1/chat/completions", headers=hdrs, json={"model": "auto", "messages": [{"role": "user", "content": "2"}]})
    r3 = await client.post("/v1/chat/completions", headers=hdrs, json={"model": "auto", "messages": [{"role": "user", "content": "3"}]})

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert r3.json()["error"]["type"] == "rate_limit_exceeded"
    assert int(r3.headers["retry-after"]) >= 1
    assert calls["count"] == 2


async def test_inr_budget_exhausted_returns_429(m3_env):
    client, calls = m3_env
    # Zero INR budget blocks immediately without calling provider
    key = (await client.post("/api/eval/team", json={"rpm": 60, "budget_inr": 0.0})).json()["api_key"]
    r = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "budget_exceeded"
    assert calls["count"] == 0


async def test_token_budget_and_exact_usage_accounting(m3_env):
    client, _ = m3_env
    key = (await client.post("/api/eval/team", json={"rpm": 60, "budget_inr": 100.0, "token_budget": 40})).json()["api_key"]
    hdrs = {"Authorization": f"Bearer {key}"}

    # 1. Non-streaming: provider reports 15 + 9 = 24 tokens
    r1 = await client.post("/v1/chat/completions", headers=hdrs, json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r1.status_code == 200
    assert int(r1.headers["x-tomato-total-tokens"]) == 24
    assert float(r1.headers["x-tomato-cost-inr"]) > 0

    # 2. Streaming: provider reports 11 + 7 = 18 tokens via x_groq.usage
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=hdrs,
        json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "stream"}]},
    ) as r2:
        body = (await r2.aread()).decode("utf-8")
        assert r2.status_code == 200
        assert "data: [DONE]" in body

    # 3. Verify exact total matches 24 + 18 = 42 tokens
    u = await client.get("/api/usage", headers=hdrs)
    assert u.status_code == 200
    data = u.json()
    assert data["spent_tokens"] == 42
    assert data["spent_inr"] > 0

    # 4. Next request hits token_budget (42 >= 40) -> 429
    r3 = await client.post("/v1/chat/completions", headers=hdrs, json={"model": "auto", "messages": [{"role": "user", "content": "over"}]})
    assert r3.status_code == 429
    assert r3.json()["error"]["type"] == "token_budget_exceeded"
