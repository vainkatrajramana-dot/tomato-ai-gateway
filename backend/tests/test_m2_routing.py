"""Automated unit/integration tests for Step 2 (M2: Routing, Resilience, Chaos & Test Hooks).

Uses `httpx.MockTransport` inside pytest only to simulate 429, 500, timeout, and
healthy responses from Groq & Gemini deterministically.
"""

from __future__ import annotations

import importlib
import json
import os
import tempfile
import time
from typing import AsyncIterator, Callable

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


def _make_upstream(
    label: str,
    mode_fn: Callable[[], str] | None = None,
    call_counter: list[str] | None = None,
) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        if call_counter is not None:
            call_counter.append(label)
        mode = mode_fn() if mode_fn else "ok"
        if mode == "429":
            return httpx.Response(429, text="rate limit exceeded")
        if mode == "500":
            return httpx.Response(500, text="internal server error")
        if mode == "timeout":
            raise httpx.ReadTimeout("simulated timeout")

        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            events = [
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {"content": f"stream-from-{label}"}, "finish_reason": None}]})}\n\n',
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}})}\n\n',
                "data: [DONE]\n\n",
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream(events),
            )

        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{label}",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": f"ok-from-{label}"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
            },
        )

    return httpx.MockTransport(handler)


@pytest_asyncio.fixture()
async def m2_env(monkeypatch):
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_db.name}")
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("MAX_RETRIES_PER_PROVIDER", "1")
    monkeypatch.setenv("CIRCUIT_BREAKER_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_BREAKER_COOLDOWN_SEC", "1")
    monkeypatch.setenv("CIRCUIT_BREAKER_HALF_OPEN_PROBES", "1")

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

    state_flags = {"groq": "ok", "gemini": "ok"}
    calls: list[str] = []

    reg = get_provider_registry()
    reg.adapters["groq"] = GroqProvider(
        transport=_make_upstream("groq", lambda: state_flags["groq"], calls)
    )
    reg.adapters["gemini"] = GeminiProvider(
        transport=_make_upstream("gemini", lambda: state_flags["gemini"], calls)
    )

    transport = httpx.ASGITransport(app=app_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, state_flags, calls

    await app_db.engine.dispose()
    try:
        os.remove(tmp_db.name)
    except OSError:
        pass
    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()


async def test_eval_hooks_and_flag(m2_env, monkeypatch):
    client, _, _ = m2_env

    # GET /api/eval/providers
    rp = await client.get("/api/eval/providers")
    assert rp.status_code == 200
    assert set(rp.json()["providers"]) == {"groq", "gemini"}

    # POST /api/eval/team with optional body
    rt1 = await client.post("/api/eval/team", json={"rpm": 30, "budget_inr": 50, "blocked_topics": ["crypto"]})
    assert rt1.status_code == 200
    assert rt1.json()["api_key"].startswith("tmt_")

    # POST /api/eval/team with empty body
    rt2 = await client.post("/api/eval/team")
    assert rt2.status_code == 200
    assert rt2.json()["api_key"].startswith("tmt_")

    # Disabled via env flag -> 404
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "false")
    get_settings.cache_clear()
    assert (await client.get("/api/eval/providers")).status_code == 404
    assert (await client.post("/api/eval/team")).status_code == 404


async def test_model_auto_and_unknown_route_by_policy(m2_env):
    client, _, _ = m2_env

    # cheapest -> groq openai/gpt-oss-20b
    k_cheap = (await client.post("/api/eval/team", json={"routing_policy": "cheapest"})).json()["api_key"]
    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {k_cheap}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-tomato-provider"] == "groq"
    assert r1.headers["x-tomato-model"] == "openai/gpt-oss-20b"

    # best_quality -> groq openai/gpt-oss-120b
    k_qual = (await client.post("/api/eval/team", json={"routing_policy": "best_quality"})).json()["api_key"]
    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {k_qual}"},
        json={"model": "some-unknown-model", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-tomato-model"] == "openai/gpt-oss-120b"

    # fastest uses live EWMA latency -> make gemini look faster
    st = get_state_store()
    await st.record_latency("gemini", 10.0)
    await st.record_latency("groq", 900.0)
    k_fast = (await client.post("/api/eval/team", json={"routing_policy": "fastest"})).json()["api_key"]
    r3 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {k_fast}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r3.status_code == 200
    assert r3.headers["x-tomato-provider"] == "gemini"


async def test_chaos_header_failover_chat_and_stream(m2_env):
    client, _, _ = m2_env
    key = (await client.post("/api/eval/team", json={"routing_policy": "cheapest"})).json()["api_key"]

    # Force groq down -> must succeed via gemini (chat)
    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "X-Tomato-Chaos": "fail-provider=groq"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-tomato-provider"] == "gemini"
    assert r1.headers["x-tomato-fallback"] == "true"
    assert r1.headers["x-tomato-chaos-triggered"] == "true"

    # Force gemini down -> must succeed via groq (chat)
    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "X-Tomato-Chaos": "fail-provider=gemini"},
        json={"model": "gemini-3.5-flash-lite", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-tomato-provider"] == "groq"
    assert r2.headers["x-tomato-fallback"] == "true"

    # Streaming chaos failover: groq -> gemini
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "X-Tomato-Chaos": "fail-provider=groq"},
        json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "stream"}]},
    ) as s1:
        body1 = (await s1.aread()).decode("utf-8")
        assert s1.status_code == 200
        assert s1.headers["x-tomato-provider"] == "gemini"
        assert "stream-from-gemini" in body1
        assert "data: [DONE]" in body1

    # Streaming chaos failover: gemini -> groq
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "X-Tomato-Chaos": "fail-provider=gemini"},
        json={"model": "gemini-3.5-flash-lite", "stream": True, "messages": [{"role": "user", "content": "stream"}]},
    ) as s2:
        body2 = (await s2.aread()).decode("utf-8")
        assert s2.status_code == 200
        assert s2.headers["x-tomato-provider"] == "groq"
        assert "stream-from-groq" in body2
        assert "data: [DONE]" in body2

    # Chaos MUST NOT open global circuit breaker
    cb = await get_state_store().cb_status("groq")
    assert cb["state"] == "CLOSED"


async def test_fallback_on_429_500_and_timeout(m2_env):
    client, flags, _ = m2_env
    key = (await client.post("/api/eval/team", json={"routing_policy": "cheapest"})).json()["api_key"]

    for failure_mode in ("429", "500", "timeout"):
        get_state_store().reset_all()
        flags["groq"] = failure_mode
        flags["gemini"] = "ok"
        r = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "auto", "messages": [{"role": "user", "content": "help"}]},
        )
        assert r.status_code == 200
        assert r.headers["x-tomato-provider"] == "gemini"
        assert r.headers["x-tomato-fallback"] == "true"


async def test_circuit_breaker_open_half_open_and_close(m2_env):
    client, flags, calls = m2_env
    st = get_state_store()
    key = (await client.post("/api/eval/team", json={"routing_policy": "cheapest"})).json()["api_key"]

    # 1. Fail groq -> threshold=2 opens breaker on first request (1 try + 1 retry)
    flags["groq"] = "500"
    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "first"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-tomato-provider"] == "gemini"
    assert (await st.cb_status("groq"))["state"] == "OPEN"

    # 2. While OPEN, gateway skips groq WITHOUT making any network call to groq!
    calls.clear()
    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "second"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-tomato-provider"] == "gemini"
    assert "groq" not in calls

    # 3. Wait for cooldown (1s) and recover groq -> HALF_OPEN probe succeeds -> CLOSED!
    time.sleep(1.1)
    flags["groq"] = "ok"
    r3 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "probe"}]},
    )
    assert r3.status_code == 200
    assert r3.headers["x-tomato-provider"] == "groq"
    assert (await st.cb_status("groq"))["state"] == "CLOSED"
