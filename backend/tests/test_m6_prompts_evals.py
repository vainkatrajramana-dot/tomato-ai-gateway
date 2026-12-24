"""Automated unit/integration tests for Step 7 (M6: Prompt Registry & Background Evals)."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import tempfile

import httpx
import pytest_asyncio

from app.config import get_settings
from app.providers.openai_compat import GeminiProvider, GroqProvider
from app.providers.registry import get_provider_registry, reset_provider_registry
from app.state_store import get_state_store, reset_state_store
from app.traces import get_trace_pipeline, reset_trace_pipeline


@pytest_asyncio.fixture()
async def m6_env(monkeypatch):
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_db.name}")
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dash-pass")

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
    await get_trace_pipeline().init()

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body["messages"][0]["content"]
        usr_text = body["messages"][1]["content"].lower()
        # Simulate v2 prompt outperforming v1 on refund tickets
        if "V2_STRICT" in sys_text:
            decision = "refund" if ("missing" in usr_text or "cold" in usr_text) else "deny"
        else:
            decision = "escalate"
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-m6",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps({"decision": decision})}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
            },
        )

    mock = httpx.MockTransport(handler)
    reg = get_provider_registry()
    reg.adapters["groq"] = GroqProvider(transport=mock)
    reg.adapters["gemini"] = GeminiProvider(transport=mock)

    transport = httpx.ASGITransport(app=app_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    await app_db.engine.dispose()
    try:
        os.remove(tmp_db.name)
    except OSError:
        pass
    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()
    reset_trace_pipeline()


async def test_prompt_auth_required(m6_env):
    client = m6_env
    assert (await client.get("/api/prompts")).status_code == 401
    assert (await client.post("/api/prompts", json={"name": "p", "system_template": "hi"})).status_code == 401
    assert (await client.get("/api/evals/datasets")).status_code == 401
    assert (await client.get("/api/evals/runs")).status_code == 401


async def test_prompt_versioning_variables_and_live_promote(m6_env):
    client = m6_env
    auth = ("admin", "dash-pass")

    r1 = await client.post(
        "/api/prompts",
        auth=auth,
        json={
            "name": "refund-classifier",
            "system_template": "V1_BASIC for {{brand}}.",
            "user_template": "Ticket: {{input}}",
            "changelog": "v1",
        },
    )
    assert r1.status_code == 201
    assert r1.json()["active_version"] == 1
    assert r1.json()["versions"][0]["variables"] == ["brand", "input"]

    r2 = await client.post(
        "/api/prompts/refund-classifier/versions",
        auth=auth,
        json={
            "system_template": "V2_STRICT for {{brand}}.",
            "user_template": "Ticket: {{input}}",
            "changelog": "v2 stricter rules",
        },
    )
    assert r2.status_code == 201
    assert len(r2.json()["versions"]) == 2
    assert r2.json()["active_version"] == 1  # v2 not live yet

    # Render active (still v1)
    ren1 = await client.post(
        "/api/prompts/refund-classifier/render",
        json={"brand": "Tomato", "input": "missing fries"},
    )
    assert ren1.status_code == 200
    assert ren1.json()["version"] == 1
    assert ren1.json()["system"] == "V1_BASIC for Tomato."

    # Promote v2 without redeploy -> active immediately becomes v2
    pr = await client.post("/api/prompts/refund-classifier/promote", auth=auth, json={"version": 2})
    assert pr.status_code == 200
    assert pr.json()["active_version"] == 2

    act = await client.get("/api/prompts/refund-classifier/active")
    assert act.status_code == 200
    assert act.json()["version"] == 2
    assert "V2_STRICT" in act.json()["system_template"]


async def test_background_eval_run_v1_vs_v2_two_models(m6_env):
    client = m6_env
    auth = ("admin", "dash-pass")

    await client.post(
        "/api/prompts",
        auth=auth,
        json={"name": "refund-eval", "system_template": "V1_BASIC", "user_template": "{{input}}"},
    )
    await client.post(
        "/api/prompts/refund-eval/versions",
        auth=auth,
        json={"system_template": "V2_STRICT", "user_template": "{{input}}"},
    )
    ds = await client.post(
        "/api/evals/datasets",
        auth=auth,
        json={
            "name": "refund-cases",
            "cases": [
                {"input": "Food arrived cold", "expected": {"decision": "refund"}},
                {"input": "Missing biryani item", "expected": {"decision": "refund"}},
                {"input": "Changed my mind after eating", "expected": {"decision": "deny"}},
            ],
        },
    )
    assert ds.status_code == 201
    assert ds.json()["case_count"] == 3

    start = await client.post(
        "/api/evals/runs",
        auth=auth,
        json={
            "prompt_name": "refund-eval",
            "dataset_name": "refund-cases",
            "versions": [1, 2],
            "models": ["openai/gpt-oss-20b", "gemini-3.5-flash-lite"],
        },
    )
    assert start.status_code == 202
    run_id = start.json()["run_id"]

    # Poll background task until completed
    final = None
    for _ in range(30):
        gr = await client.get(f"/api/evals/runs/{run_id}", auth=auth)
        assert gr.status_code == 200
        if gr.json()["status"] in ("completed", "failed"):
            final = gr.json()
            break
        await asyncio.sleep(0.05)

    assert final is not None
    assert final["status"] == "completed"
    comps = final["summary"]["comparisons"]
    assert len(comps) == 4  # 2 versions x 2 models
    v1_scores = [c["accuracy_pct"] for c in comps if c["version"] == 1]
    v2_scores = [c["accuracy_pct"] for c in comps if c["version"] == 2]
    assert v1_scores == [0.0, 0.0]
    assert v2_scores == [100.0, 100.0]
    assert final["summary"]["winner"]["version"] == 2
    assert all(c["total_cost_inr"] > 0 for c in comps)
    assert len(final["details"]) == 12
