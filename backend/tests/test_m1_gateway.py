"""Automated unit/integration tests for M1 (Gateway).

IMPORTANT HONESTY NOTE:
These tests use `httpx.MockTransport` INSIDE pytest only to simulate the exact
HTTP JSON / SSE responses from Groq and Google Gemini. They prove our gateway's
auth, forwarding, SSE streaming, tool-call handling, and error mapping work.
They do NOT replace testing with real GROQ_API_KEY and GEMINI_API_KEY in `.env`.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import AsyncIterator

import httpx
import pytest
import pytest_asyncio

from app.config import get_settings
from app.providers.openai_compat import GeminiProvider, GroqProvider
from app.providers.registry import get_provider_registry, reset_provider_registry


class _SSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for c in self._chunks:
            yield c.encode("utf-8")


def _fake_upstream(provider_label: str) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert request.headers["authorization"].startswith("Bearer test-upstream-")

        # Streaming SSE response
        if body.get("stream"):
            events = [
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {"role": "assistant", "content": f"Hello from {provider_label}!"}, "finish_reason": None}]})}\n\n',
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}})}\n\n',
                "data: [DONE]\n\n",
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream(events),
            )

        # Tool call response
        if body.get("tools"):
            tool_name = body["tools"][0]["function"]["name"]
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-tool-1",
                    "object": "chat.completion",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_abc123",
                                        "type": "function",
                                        "function": {
                                            "name": tool_name,
                                            "arguments": json.dumps({"order_id": "ORD-42"}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 22, "completion_tokens": 11, "total_tokens": 33},
                },
            )

        # Normal chat completion
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": f"Reply from {provider_label}",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            },
        )

    return httpx.MockTransport(handler)


@pytest_asyncio.fixture()
async def gateway_client(monkeypatch):
    # Use a fresh temporary SQLite database per test run
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_db.name}")
    monkeypatch.setenv("GROQ_API_KEY", "test-upstream-groq-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-upstream-gemini-key")
    get_settings.cache_clear()
    reset_provider_registry()

    # Reload DB engine, models & app with temp database so Base metadata matches
    import importlib
    from app import db as app_db
    from app import models as app_models
    from app import main as app_main

    importlib.reload(app_db)
    importlib.reload(app_models)
    importlib.reload(app_main)

    await app_db.init_db()

    # Wire MockTransport directly into real GroqProvider & GeminiProvider classes
    reg = get_provider_registry()
    reg.adapters["groq"] = GroqProvider(transport=_fake_upstream("groq"))
    reg.adapters["gemini"] = GeminiProvider(transport=_fake_upstream("gemini"))

    # Create one test team + per-team API key
    from app.models import ApiKey, Team
    from app.security import generate_api_key

    raw_key, key_hash, prefix = generate_api_key()
    async with app_db.AsyncSessionLocal() as session:
        team = Team(name="Orders Team", slug="orders-team")
        session.add(team)
        await session.flush()
        session.add(ApiKey(team_id=team.id, name="orders-key", key_hash=key_hash, key_prefix=prefix))
        await session.commit()

    transport = httpx.ASGITransport(app=app_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, raw_key

    await app_db.engine.dispose()
    try:
        os.remove(tmp_db.name)
    except OSError:
        pass
    get_settings.cache_clear()
    reset_provider_registry()


async def test_health_hides_api_keys(gateway_client):
    client, _ = gateway_client
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert set(data["configured_providers"]) == {"groq", "gemini"}
    assert "test-upstream" not in resp.text


async def test_rejects_missing_or_invalid_bearer_key(gateway_client):
    client, _ = gateway_client
    r1 = await client.post("/v1/chat/completions", json={"model": "openai/gpt-oss-20b", "messages": [{"role": "user", "content": "hi"}]})
    assert r1.status_code == 401

    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer tmt_wrong_key"},
        json={"model": "openai/gpt-oss-20b", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r2.status_code == 401


async def test_lists_models_from_both_providers(gateway_client):
    client, api_key = gateway_client
    resp = await client.get("/v1/models", headers={"Authorization": f"Bearer {api_key}"})
    assert resp.status_code == 200
    data = resp.json()
    owners = {m["owned_by"] for m in data["data"]}
    assert owners == {"groq", "gemini"}


async def test_chat_completion_both_providers(gateway_client):
    client, api_key = gateway_client
    headers = {"Authorization": f"Bearer {api_key}"}

    r_groq = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "openai/gpt-oss-20b", "messages": [{"role": "user", "content": "ping"}]},
    )
    assert r_groq.status_code == 200
    assert r_groq.headers["x-tomato-provider"] == "groq"
    assert r_groq.json()["choices"][0]["message"]["content"] == "Reply from groq"

    r_gem = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "gemini-3.5-flash-lite", "messages": [{"role": "user", "content": "ping"}]},
    )
    assert r_gem.status_code == 200
    assert r_gem.headers["x-tomato-provider"] == "gemini"
    assert r_gem.json()["choices"][0]["message"]["content"] == "Reply from gemini"


async def test_streaming_sse(gateway_client):
    client, api_key = gateway_client
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "openai/gpt-oss-20b",
            "stream": True,
            "messages": [{"role": "user", "content": "stream please"}],
        },
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        body = (await resp.aread()).decode("utf-8")
        assert "Hello from groq!" in body
        assert "data: [DONE]" in body


async def test_tool_calling_forwarding(gateway_client):
    client, api_key = gateway_client
    resp = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "gemini-3.5-flash-lite",
            "messages": [{"role": "user", "content": "Check order ORD-42"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "lookup_order",
                        "parameters": {
                            "type": "object",
                            "properties": {"order_id": {"type": "string"}},
                            "required": ["order_id"],
                        },
                    },
                }
            ],
        },
    )
    assert resp.status_code == 200
    msg = resp.json()["choices"][0]["message"]
    assert msg["tool_calls"][0]["function"]["name"] == "lookup_order"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"order_id": "ORD-42"}
