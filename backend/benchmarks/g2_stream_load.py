from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import AsyncIterator, Dict, List

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

CONCURRENCY = 50
MOCK_PROVIDER_DELAY_SEC = 0.02
DATABASE_POOL_SIZE = 100


class MockSSEStream(httpx.AsyncByteStream):
    def __init__(self, request_id: str, provider_ms: Dict[str, float], model: str) -> None:
        self.request_id = request_id
        self.provider_ms = provider_ms
        self.model = model

    async def __aiter__(self) -> AsyncIterator[bytes]:
        started = time.perf_counter()
        await asyncio.sleep(MOCK_PROVIDER_DELAY_SEC)
        first = {
            "id": self.request_id,
            "object": "chat.completion.chunk",
            "model": self.model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "ok"},
                    "finish_reason": None,
                }
            ],
        }
        final = {
            "id": self.request_id,
            "object": "chat.completion.chunk",
            "model": self.model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 1, "total_tokens": 9},
        }
        yield f"data: {json.dumps(first)}\n\n".encode()
        yield f"data: {json.dumps(final)}\n\n".encode()
        self.provider_ms[self.request_id] = (time.perf_counter() - started) * 1000.0
        yield b"data: [DONE]\n\n"


async def run_benchmark() -> None:
    db_file = Path(tempfile.gettempdir()) / f"tomato-g2-{uuid.uuid4().hex}.sqlite3"
    os.environ.update(
        {
            "APP_ENV": "development",
            "DATABASE_URL": f"sqlite+aiosqlite:///{db_file}",
            "REDIS_URL": "memory://",
            "GROQ_API_KEY": "",
            "GEMINI_API_KEY": "",
            "SEMANTIC_CACHE_ENABLED": "false",
            "ENABLE_EVAL_HOOKS": "true",
        }
    )

    from app.config import get_settings

    get_settings.cache_clear()
    from app import db as app_db

    await app_db.engine.dispose()
    database_url, connect_args = app_db.normalize_database_url(
        get_settings().database_url
    )
    app_db.engine = create_async_engine(
        database_url,
        echo=False,
        future=True,
        connect_args=connect_args,
        pool_size=DATABASE_POOL_SIZE,
        max_overflow=0,
    )
    app_db.AsyncSessionLocal = async_sessionmaker(
        bind=app_db.engine, class_=AsyncSession, expire_on_commit=False
    )

    from app.main import app
    from app.models import ApiKey, Team
    from app.providers.openai_compat import GroqProvider
    from app.providers.base import ModelSpec
    from app.providers.registry import get_provider_registry, reset_provider_registry
    from app.security import generate_api_key
    from app.state_store import get_state_store
    from app.traces import get_trace_pipeline, percentile

    provider_ms: Dict[str, float] = {}

    class MockGroqProvider(GroqProvider):
        def is_configured(self) -> bool:
            return True

        def _headers(self) -> Dict[str, str]:
            return {"Content-Type": "application/json"}

    async def mock_upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        request_id = body["messages"][-1]["content"].split(":", 1)[1]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=MockSSEStream(request_id, provider_ms, body["model"]),
        )

    await app_db.init_db()
    await get_state_store().init()
    trace_pipeline = get_trace_pipeline()
    await trace_pipeline.init()
    trace_pipeline.start_worker(app_db.AsyncSessionLocal)

    reset_provider_registry()
    registry = get_provider_registry()
    registry.adapters.clear()
    registry.models.clear()
    registry.adapters["groq"] = MockGroqProvider(
        transport=httpx.MockTransport(mock_upstream)
    )
    registry.models.append(
        ModelSpec("groq", "openai/gpt-oss-20b", 0.075, 0.30, speed_rank=1, quality_rank=3)
    )

    raw_key, key_hash, prefix = generate_api_key()
    team_id = str(uuid.uuid4())
    async with app_db.AsyncSessionLocal() as db:
        team = Team(id=team_id, name="G2 Local Benchmark", slug=f"g2-{team_id[:8]}")
        db.add(team)
        await db.flush()
        db.add(
            ApiKey(
                team_id=team.id,
                name="benchmark-key",
                key_hash=key_hash,
                key_prefix=prefix,
                rpm_limit=60,
            )
        )
        await db.commit()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    headers = {"Authorization": f"Bearer {raw_key}"}

    async def request_stream(client: httpx.AsyncClient, index: int):
        request_id = f"g2-{index}"
        payload = {
            "model": "openai/gpt-oss-20b",
            "messages": [{"role": "user", "content": f"synthetic:{request_id}"}],
            "stream": True,
            "max_tokens": 8,
        }
        started = time.perf_counter()
        async with client.stream(
            "POST", "/v1/chat/completions", headers=headers, json=payload
        ) as response:
            body = "".join([part async for part in response.aiter_text()])
            total_ms = (time.perf_counter() - started) * 1000.0
            return request_id, response.status_code, total_ms, "[DONE]" in body

    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://benchmark", timeout=60.0
        ) as client:
            results = await asyncio.gather(
                *(request_stream(client, index) for index in range(CONCURRENCY)),
                return_exceptions=True,
            )

        errors: List[str] = []
        total_ms: List[float] = []
        overhead_ms: List[float] = []
        for result in results:
            if isinstance(result, BaseException):
                errors.append(type(result).__name__)
                continue
            request_id, status, elapsed, done = result
            if status != 200 or not done:
                errors.append(f"HTTP-{status}-or-incomplete-SSE")
                continue
            total_ms.append(elapsed)
            # Subtract measured mock upstream stream time; never use a real provider.
            if request_id not in provider_ms:
                errors.append("missing-mock-provider-timing")
                continue
            overhead_ms.append(elapsed - provider_ms[request_id])

        if errors or len(total_ms) != CONCURRENCY or len(overhead_ms) != CONCURRENCY:
            print(
                f"FAIL requests={CONCURRENCY} successful={len(overhead_ms)} "
                f"provider_timings={len(provider_ms)} error_count={len(errors)}"
            )
            for error in errors[:5]:
                print("error_type", error)
            raise SystemExit(1)

        provider_values = list(provider_ms.values())
        print(
            f"PASS concurrency={CONCURRENCY} successful_streams={len(overhead_ms)} "
            "external_provider_calls=0"
        )
        print(
            "end_to_end_ms "
            f"p50={percentile(total_ms, 50):.2f} p95={percentile(total_ms, 95):.2f}"
        )
        print(
            "mock_provider_ms "
            f"p50={percentile(provider_values, 50):.2f} "
            f"p95={percentile(provider_values, 95):.2f}"
        )
        print(
            "gateway_overhead_ms=end_to_end-minus-mock-provider "
            f"p50={percentile(overhead_ms, 50):.2f} "
            f"p95={percentile(overhead_ms, 95):.2f}"
        )
    finally:
        await asyncio.sleep(0.05)
        await trace_pipeline.stop_worker()
        provider_client = registry.adapters["groq"]._client
        if provider_client is not None:
            await provider_client.aclose()
        await app_db.engine.dispose()
        try:
            db_file.unlink()
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    asyncio.run(run_benchmark())
