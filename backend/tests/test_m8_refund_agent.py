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
from app.refund_agent import ORDERS, reset_orders
from app.state_store import reset_state_store
from app.traces import get_trace_pipeline, reset_trace_pipeline


@pytest_asyncio.fixture()
async def m8_env(monkeypatch):
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_db.name}")
    monkeypatch.setenv("REDIS_URL", "memory://")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dash-pass")

    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()
    reset_trace_pipeline()
    reset_orders()

    from app import db as app_db
    from app import main as app_main
    from app import models as app_models

    importlib.reload(app_db)
    importlib.reload(app_models)
    importlib.reload(app_main)
    await app_db.init_db()
    await get_trace_pipeline().init()

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        messages = body["messages"]
        tool_messages = [message for message in messages if message["role"] == "tool"]
        order_line = next(message["content"] for message in messages if message["role"] == "user")
        order_id = order_line.splitlines()[0].replace("Order ID: ", "")
        if not tool_messages:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_lookup",
                        "type": "function",
                        "function": {
                            "name": "lookup_order",
                            "arguments": json.dumps({"order_id": order_id}),
                        },
                    }
                ],
            }
        elif len(tool_messages) == 1:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_refund",
                        "type": "function",
                        "function": {
                            "name": "issue_refund",
                            "arguments": json.dumps({"order_id": order_id, "reason": "customer issue"}),
                        },
                    }
                ],
            }
        else:
            outcome = json.loads(tool_messages[-1]["content"])
            content = (
                "Refund issued for this order."
                if outcome.get("refunded")
                else "This order is not eligible for a refund."
            )
            message = {"role": "assistant", "content": content}
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-m8",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
            },
        )

    transport = httpx.MockTransport(handler)
    registry = get_provider_registry()
    registry.adapters["groq"] = GroqProvider(transport=transport)
    registry.adapters["gemini"] = GeminiProvider(transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_main.app), base_url="http://test"
    ) as client:
        yield client, app_db.AsyncSessionLocal

    await app_db.engine.dispose()
    os.remove(tmp_db.name)
    get_settings.cache_clear()
    reset_provider_registry()
    reset_state_store()
    reset_trace_pipeline()
    reset_orders()


async def test_refund_agent_tools_gateway_traces_and_web_page(m8_env):
    client, session_factory = m8_env
    assert (await client.get("/refund-agent")).status_code == 200
    assert (await client.post("/api/agent/refunds", json={})).status_code == 401

    api_key = (
        await client.post("/api/eval/team", json={"name": "Refund Agent"})
    ).json()["api_key"]
    headers = {"Authorization": f"Bearer {api_key}"}

    eligible = await client.post(
        "/api/agent/refunds",
        headers=headers,
        json={"order_id": "TMT-1001", "reason": "My delivery was incomplete."},
    )
    assert eligible.status_code == 200
    assert eligible.json()["tool_results"][0]["tool"] == "lookup_order"
    assert eligible.json()["tool_results"][1]["result"]["refunded"] is True
    assert ORDERS["TMT-1001"]["refunded"] is True

    ineligible = await client.post(
        "/api/agent/refunds",
        headers=headers,
        json={"order_id": "TMT-1002", "reason": "I want a refund."},
    )
    assert ineligible.status_code == 200
    assert ineligible.json()["tool_results"][1]["result"]["error"]
    assert ORDERS["TMT-1002"]["refunded"] is False

    import asyncio

    await asyncio.sleep(0.05)
    assert await get_trace_pipeline().flush_once(session_factory) == 6
    metrics = await client.get("/api/metrics", auth=("admin", "dash-pass"))
    assert metrics.json()["total_requests"] == 6
    assert api_key not in metrics.text
    dashboard = await client.get("/dashboard", auth=("admin", "dash-pass"))
    assert dashboard.status_code == 200
    assert "Refund Agent" in dashboard.text
    assert "Recent Traces" in dashboard.text


async def test_refund_agent_never_returns_500_and_duplicate_refund_is_blocked(m8_env, monkeypatch):
    client, _ = m8_env
    reset_orders()
    api_key = (
        await client.post("/api/eval/team", json={"name": "Refund Agent Failure"})
    ).json()["api_key"]
    headers = {"Authorization": f"Bearer {api_key}"}

    from app import main as app_main
    from app.refund_agent import execute_tool

    async def broken_chat(*_args, **_kwargs):
        raise RuntimeError("simulated provider parsing failure")

    original_chat = app_main.chat_completions
    monkeypatch.setattr(app_main, "chat_completions", broken_chat)
    failure = await client.post(
        "/api/agent/refunds",
        headers=headers,
        json={"order_id": "TMT-1001", "reason": "Test clear failure"},
    )
    assert failure.status_code == 502
    detail = failure.json()["detail"]
    assert detail["stage"] == "gateway_turn"
    assert detail["error_type"] == "RuntimeError"

    reset_orders()
    app_main.chat_completions = original_chat
    first, second = await asyncio.gather(
        execute_tool("issue_refund", {"order_id": "TMT-1001", "reason": "first"}),
        execute_tool("issue_refund", {"order_id": "TMT-1001", "reason": "second"}),
    )
    outcomes = sorted([first, second], key=lambda item: item.get("refunded") is True)
    assert sum(1 for item in (first, second) if item.get("refunded") is True) == 1
    assert sum(1 for item in (first, second) if "already been refunded" in item.get("error", "")) == 1
