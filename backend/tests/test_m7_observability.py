"""Automated unit/integration tests for Step 6 (M7: Async Trace Pipeline & Dashboard)."""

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
from app.traces import get_trace_pipeline, percentile, reset_trace_pipeline


class _SSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for c in self._chunks:
            yield c.encode("utf-8")


@pytest_asyncio.fixture()
async def m7_env(monkeypatch):
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_db.name}")
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-secret")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-dash-pass-123")
    monkeypatch.setenv("DASHBOARD_VIEW_PASSWORD", "test-view-pass-123")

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
    await get_state_store().init()
    traces = get_trace_pipeline()
    await traces.init()

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            events = [
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]})}\n\n',
                f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body["model"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})}\n\n',
                "data: [DONE]\n\n",
            ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSEStream(events))

        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-m7",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    mock = httpx.MockTransport(handler)
    reg = get_provider_registry()
    reg.adapters["groq"] = GroqProvider(transport=mock)
    reg.adapters["gemini"] = GeminiProvider(transport=mock)

    transport = httpx.ASGITransport(app=app_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, app_db.AsyncSessionLocal

    await app_db.engine.dispose()
    try:
        os.remove(tmp_db.name)
    except OSError:
        pass
    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()
    reset_trace_pipeline()


def test_percentile_math():
    assert percentile([], 95) == 0.0
    assert percentile([10, 20, 30, 40, 50], 50) == 30.0
    assert percentile([10, 20, 30, 40, 50], 95) == 48.0


async def test_home_and_dashboard_password_protection(m7_env, monkeypatch):
    client, _ = m7_env

    # Public home page
    rh = await client.get("/")
    assert rh.status_code == 200
    assert "Tomato AI Gateway" in rh.text
    assert "/dashboard" in rh.text

    # Missing / wrong password -> 401
    assert (await client.get("/dashboard")).status_code == 401
    assert (await client.get("/api/metrics")).status_code == 401
    assert (await client.get("/api/metrics", auth=("admin", "wrong"))).status_code == 401

    # Correct password -> 200
    assert (await client.get("/dashboard", auth=("admin", "test-dash-pass-123"))).status_code == 200
    assert (await client.get("/api/metrics", auth=("admin", "test-dash-pass-123"))).status_code == 200

    # No dashboard credentials configured -> 503 (never falls back to hardcoded secret)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    monkeypatch.setenv("DASHBOARD_VIEW_PASSWORD", "")
    get_settings.cache_clear()
    assert (await client.get("/api/metrics")).status_code == 503


async def test_view_password_is_limited_to_dashboard_and_metrics(m7_env, monkeypatch):
    client, _ = m7_env
    viewer = ("judge", "test-view-pass-123")
    admin = ("admin", "test-dash-pass-123")

    assert (await client.get("/dashboard", auth=viewer)).status_code == 200
    assert (await client.get("/api/metrics", auth=viewer)).status_code == 200
    assert (await client.get("/", auth=viewer)).status_code == 200
    assert (await client.get("/health", auth=viewer)).status_code == 200
    assert (await client.get("/refund-agent", auth=viewer)).status_code == 200

    denied_requests = [
        ("GET", "/api/prompts", None),
        ("GET", "/api/evals/datasets", None),
        ("POST", "/api/prompts", {"name": "viewer-prompt", "system_template": "system"}),
        ("POST", "/api/prompts/example/versions", {"system_template": "system"}),
        ("POST", "/api/prompts/example/promote", {"version": 1}),
        ("POST", "/api/evals/datasets", {"name": "viewer-set", "cases": []}),
        ("POST", "/api/evals/runs", {"prompt_name": "p", "dataset_name": "d", "versions": [1], "models": ["m"]}),
        ("POST", "/api/eval/team", {"name": "viewer-team"}),
    ]
    for method, path, body in denied_requests:
        response = await client.request(method, path, auth=viewer, json=body)
        assert response.status_code == 403, (method, path, response.text)

    admin_create = await client.post(
        "/api/prompts",
        auth=admin,
        json={"name": "admin-prompt", "system_template": "system"},
    )
    assert admin_create.status_code == 201
    admin_team = await client.post("/api/eval/team", auth=admin, json={"name": "admin-team"})
    assert admin_team.status_code == 200

    # These are intentionally public/read-only or test-hook routes; Basic Auth
    # viewer credentials must not turn them into blanket 403 responses.
    assert (await client.get("/api/prompts/example/active", auth=viewer)).status_code == 404
    assert (await client.post("/api/prompts/example/render", auth=viewer, json={})).status_code == 404
    assert (await client.get("/api/eval/providers", auth=viewer)).status_code == 200

    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    get_settings.cache_clear()
    assert (await client.get("/dashboard", auth=viewer)).status_code == 200
    assert (await client.post("/api/prompts", auth=viewer, json={})).status_code == 403


async def test_async_traces_pipeline_no_pii_or_keys(m7_env):
    client, session_factory = m7_env
    import asyncio

    # Team A: chat with fake PII, streaming, chaos fallback, blocked topic
    ka = (await client.post("/api/eval/team", json={"name": "Alpha Team", "rpm": 60, "budget_inr": 100, "blocked_topics": ["crypto"]})).json()["api_key"]
    ha = {"Authorization": f"Bearer {ka}"}

    await client.post(
        "/v1/chat/completions",
        headers=ha,
        json={"model": "auto", "messages": [{"role": "user", "content": "Phone 9876543210 email fake@example.com PAN ABCDE1234F"}]},
    )
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=ha,
        json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "stream test"}]},
    ) as rs:
        await rs.aread()
    await client.post(
        "/v1/chat/completions",
        headers={**ha, "X-Tomato-Chaos": "fail-provider=groq"},
        json={"model": "auto", "messages": [{"role": "user", "content": "chaos test"}]},
    )
    await client.post(
        "/v1/chat/completions",
        headers=ha,
        json={"model": "auto", "messages": [{"role": "user", "content": "buy crypto"}]},
    )

    # Team B: budget 0 -> 429 trace
    kb = (await client.post("/api/eval/team", json={"name": "Beta Team", "budget_inr": 0.0})).json()["api_key"]
    await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {kb}"}, json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})

    # Let background publish tasks enqueue, then flush queue -> DB
    await asyncio.sleep(0.05)
    inserted = await get_trace_pipeline().flush_once(session_factory)
    assert inserted == 5

    # Inspect metrics JSON
    rm = await client.get("/api/metrics", auth=("admin", "test-dash-pass-123"))
    assert rm.status_code == 200
    raw = rm.text
    # Guarantee NO raw PII and NO API keys leaked into traces/metrics
    for secret in ("9876543210", "fake@example.com", "ABCDE1234F", ka, kb, "test-groq-secret", "test-gemini-secret"):
        assert secret not in raw

    data = rm.json()
    assert data["total_requests"] == 5
    assert data["error_count"] == 2  # 403 + 429
    assert data["error_rate"] == 40.0
    assert data["p50_latency_ms"] >= 0
    assert data["p95_latency_ms"] >= data["p50_latency_ms"]
    assert data["fallback_rate"] > 0
    teams = {t["team"]: t for t in data["spend_by_team"]}
    assert set(teams.keys()) == {"Alpha Team", "Beta Team"}
    assert teams["Alpha Team"]["tokens"] == 30 + 15 + 30
    assert teams["Beta Team"]["errors"] == 1
