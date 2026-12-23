from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db, init_db
from app.models import ApiKey, Team
from app.providers.base import ProviderError
from app.providers.registry import get_provider_registry
from app.security import hash_api_key


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    yield


app = FastAPI(
    title="Tomato AI Platform — Gateway (M1)",
    description="OpenAI-compatible LLM gateway with per-team API keys, streaming SSE, and tool calls.",
    version="0.1.0",
    lifespan=lifespan,
)


async def authenticate_api_key(
    authorization: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> tuple[Team, ApiKey]:
    """Validate `Authorization: Bearer <api_key>` against SHA-256 hashes in DB."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": "Missing or invalid Authorization header. Expected 'Bearer <api_key>'.",
                    "type": "authentication_error",
                }
            },
        )
    raw_key = authorization[7:].strip()
    if not raw_key:
        raise HTTPException(
            status_code=401,
            detail={"error": {"message": "Empty API key.", "type": "authentication_error"}},
        )

    key_hash = hash_api_key(raw_key)
    stmt = (
        select(ApiKey, Team)
        .join(Team, Team.id == ApiKey.team_id)
        .where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True))
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        raise HTTPException(
            status_code=401,
            detail={"error": {"message": "Invalid or revoked API key.", "type": "authentication_error"}},
        )
    api_key, team = row
    return team, api_key


@app.get("/health")
async def health() -> Dict[str, Any]:
    """Health check showing configured real provider names (never leaks secrets)."""
    registry = get_provider_registry()
    return {
        "status": "ok",
        "stage": "M1",
        "configured_providers": registry.configured_providers(),
        "models_available": len(registry.models),
    }


@app.get("/v1/models")
async def list_models(
    _auth: tuple[Team, ApiKey] = Depends(authenticate_api_key),
) -> Dict[str, Any]:
    """OpenAI-compatible list of models available behind this gateway."""
    registry = get_provider_registry()
    return {"object": "list", "data": registry.list_models_openai()}


@app.post("/v1/chat/completions")
async def chat_completions(
    payload: Dict[str, Any],
    auth: tuple[Team, ApiKey] = Depends(authenticate_api_key),
):
    """M1 OpenAI-compatible Chat Completions endpoint.

    Supports:
    - Non-streaming JSON responses
    - Streaming SSE (`stream: true`) ending with `data: [DONE]`
    - Tool calling (`tools` / `tool_choice`)
    - Multiple real providers (`groq`, `gemini`) behind one API
    """
    _team, _api_key = auth
    settings = get_settings()
    registry = get_provider_registry()

    messages = payload.get("messages")
    if not isinstance(messages, list) or len(messages) == 0:
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "message": "'messages' must be a non-empty list.",
                    "type": "invalid_request_error",
                }
            },
        )

    if not registry.configured_providers():
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "No LLM providers configured. Set GROQ_API_KEY and/or GEMINI_API_KEY in environment variables.",
                    "type": "configuration_error",
                }
            },
        )

    requested_model = str(payload.get("model") or "").strip()
    resolved = registry.resolve(requested_model)
    if resolved is None:
        available = [m["id"] for m in registry.list_models_openai()]
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "message": f"Unknown model '{requested_model}'. Available models: {available}. (Policy routing for 'auto' comes in Step 2 / M2.)",
                    "type": "invalid_request_error",
                }
            },
        )

    adapter, model_name = resolved
    is_stream = bool(payload.get("stream", False))

    if is_stream:
        try:
            it = adapter.stream_chat_completion(
                payload, model_name, timeout_sec=settings.request_timeout_sec
            ).__aiter__()
            # Read the first chunk before returning HTTP 200 so upstream auth/5xx errors
            # return a real HTTP error code instead of a broken SSE stream.
            first_chunk = await it.__anext__()
        except StopAsyncIteration:
            return JSONResponse(
                status_code=502,
                content={"error": {"message": "Provider returned an empty stream.", "type": "provider_error"}},
            )
        except ProviderError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": {"message": exc.message, "type": exc.error_type, "provider": exc.provider}},
            )

        async def sse_generator() -> AsyncIterator[str]:
            yield f"data: {json.dumps(first_chunk.data)}\n\n"
            try:
                async for chunk in it:
                    yield f"data: {json.dumps(chunk.data)}\n\n"
            except ProviderError as exc:
                err_payload = {"error": {"message": exc.message, "type": exc.error_type, "provider": exc.provider}}
                yield f"data: {json.dumps(err_payload)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            sse_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Tomato-Provider": adapter.name,
                "X-Tomato-Model": model_name,
            },
        )

    t0 = time.perf_counter()
    try:
        result = await adapter.chat_completion(
            payload, model_name, timeout_sec=settings.request_timeout_sec
        )
    except ProviderError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": exc.message, "type": exc.error_type, "provider": exc.provider}},
        )

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return JSONResponse(
        status_code=200,
        content=result.response_json,
        headers={
            "X-Tomato-Provider": result.provider,
            "X-Tomato-Model": result.model,
            "X-Tomato-Latency-Ms": str(total_ms),
        },
    )
