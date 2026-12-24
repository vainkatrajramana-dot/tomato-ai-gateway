"""Automated unit/integration tests for Step 4 (M5: Guardrails)."""

from __future__ import annotations

import importlib
import json
import logging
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
async def m5_env(monkeypatch):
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

    seen_bodies: list[dict] = []
    mode = {"schema": "ok"}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)

        if body.get("stream"):
            events = [
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {"content": "stream-ok"}, "finish_reason": None}]})}\n\n',
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})}\n\n',
                "data: [DONE]\n\n",
            ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSEStream(events))

        if mode["schema"] == "repair_once":
            is_repair = any("failed validation" in str(m.get("content", "")) for m in body["messages"])
            content = '{"decision":"refund","amount":199}' if is_repair else '{"wrong_key":true}'
        elif mode["schema"] == "always_bad":
            content = "not-json-at-all"
        else:
            content = "clean-reply"

        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-m5",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    transport_mock = httpx.MockTransport(handler)
    reg = get_provider_registry()
    reg.adapters["groq"] = GroqProvider(transport=transport_mock)
    reg.adapters["gemini"] = GeminiProvider(transport=transport_mock)

    transport = httpx.ASGITransport(app=app_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, seen_bodies, mode

    await app_db.engine.dispose()
    try:
        os.remove(tmp_db.name)
    except OSError:
        pass
    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()


async def test_pii_redacted_before_provider_and_logs(m5_env, caplog):
    client, seen_bodies, _ = m5_env
    key = (await client.post("/api/eval/team")).json()["api_key"]
    secret_msg = (
        "My phone is +91 98765 43210, email rahul.sharma@example.com, "
        "Aadhaar 2345 6789 0123, and PAN ABCDE1234F."
    )

    with caplog.at_level(logging.INFO, logger="tomato.gateway"):
        r = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "auto", "messages": [{"role": "user", "content": secret_msg}]},
        )

    assert r.status_code == 200
    assert int(r.headers["x-tomato-pii-redacted"]) == 4
    assert set(r.headers["x-tomato-pii-categories"].split(",")) == {"phone", "email", "aadhaar", "pan"}

    sent_text = json.dumps(seen_bodies[-1]["messages"])
    for raw_pii in ("98765", "43210", "rahul.sharma@example.com", "2345 6789 0123", "ABCDE1234F"):
        assert raw_pii not in sent_text
        assert raw_pii not in caplog.text
    for tag in ("[REDACTED_PHONE]", "[REDACTED_EMAIL]", "[REDACTED_AADHAAR]", "[REDACTED_PAN]"):
        assert tag in sent_text


async def test_pii_redacted_in_streaming(m5_env, caplog):
    client, seen_bodies, _ = m5_env
    key = (await client.post("/api/eval/team")).json()["api_key"]
    with caplog.at_level(logging.INFO, logger="tomato.gateway"):
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "Call 9876543210 or mail a@b.in"}]},
        ) as resp:
            body = (await resp.aread()).decode("utf-8")
            assert resp.status_code == 200
            assert "data: [DONE]" in body
            assert int(resp.headers["x-tomato-pii-redacted"]) == 2
    sent = json.dumps(seen_bodies[-1]["messages"])
    assert "9876543210" not in sent and "a@b.in" not in sent
    assert "9876543210" not in caplog.text and "a@b.in" not in caplog.text


async def test_blocked_topics_rejected_before_provider(m5_env):
    client, seen_bodies, _ = m5_env
    key = (await client.post("/api/eval/team", json={"blocked_topics": ["crypto", "gambling"]})).json()["api_key"]

    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "How to buy crypto?"}]},
    )
    assert r1.status_code == 403
    assert r1.json()["error"]["type"] == "policy_violation"
    assert len(seen_bodies) == 0

    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "Tell me about gambling"}]},
    )
    assert r2.status_code == 403
    assert len(seen_bodies) == 0


async def test_json_schema_repair_retry_chat_and_stream(m5_env):
    client, seen_bodies, mode = m5_env
    key = (await client.post("/api/eval/team")).json()["api_key"]
    schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "refund_decision",
            "schema": {
                "type": "object",
                "properties": {"decision": {"type": "string"}, "amount": {"type": "number"}},
                "required": ["decision", "amount"],
            },
        },
    }

    # 1. Non-streaming: invalid first -> repaired on 1 retry -> 200
    mode["schema"] = "repair_once"
    seen_bodies.clear()
    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Decide"}], "response_format": schema},
    )
    assert r1.status_code == 200
    assert r1.headers["x-tomato-schema-repaired"] == "true"
    assert json.loads(r1.json()["choices"][0]["message"]["content"]) == {"decision": "refund", "amount": 199}
    assert len(seen_bodies) == 2

    # 2. Streaming + json_schema: invalid first -> repaired -> valid SSE ending with [DONE]
    seen_bodies.clear()
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "Decide"}], "response_format": schema},
    ) as rs:
        body = (await rs.aread()).decode("utf-8")
        assert rs.status_code == 200
        assert rs.headers["x-tomato-schema-repaired"] == "true"
        assert "refund" in body and "data: [DONE]" in body
        assert len(seen_bodies) == 2

    # 3. Still invalid after 1 retry -> 502 (stops at 1 retry, no infinite loop)
    mode["schema"] = "always_bad"
    seen_bodies.clear()
    r3 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Decide"}], "response_format": schema},
    )
    assert r3.status_code == 502
    assert r3.json()["error"]["type"] == "schema_validation_error"
    assert len(seen_bodies) == 2
