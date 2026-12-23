from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db, init_db
from app.models import ApiKey, Team
from app.providers.base import ProviderError
from app.providers.registry import get_provider_registry, normalize_policy
from app.router import open_routed_stream, route_chat_completion
from app.security import generate_api_key, hash_api_key
from app.state_store import get_state_store


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    await get_state_store().init()
    yield


app = FastAPI(
    title="Tomato AI Platform — Gateway (M1 + M2)",
    description=(
        "OpenAI-compatible LLM gateway with per-team API keys, streaming SSE, tool calls, "
        "policy routing, retries/backoff, circuit breaker, chaos hook, and eval hooks."
    ),
    version="0.2.0",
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


def _require_eval_hooks() -> None:
    if not get_settings().enable_eval_hooks:
        raise HTTPException(
            status_code=404,
            detail={"error": {"message": "Eval hooks are disabled on this deployment."}},
        )


# ---------------------------------------------------------------------------
# Health & Diagnostics
# ---------------------------------------------------------------------------
@app.get("/health")
async def health() -> Dict[str, Any]:
    """Health check showing configured provider names (never leaks secrets)."""
    registry = get_provider_registry()
    state = get_state_store()
    return {
        "status": "ok",
        "stage": "M2",
        "configured_providers": registry.configured_providers(),
        "models_available": len(registry.models),
        "state_backend": state.backend,
    }


@app.get("/api/providers/status")
async def providers_status() -> Dict[str, Any]:
    """Show live circuit breaker state and EWMA latency per provider."""
    registry = get_provider_registry()
    state = get_state_store()
    statuses = [await state.cb_status(p) for p in registry.configured_providers()]
    return {"providers": statuses, "state_backend": state.backend}


# ---------------------------------------------------------------------------
# Required Automated Eval Test Hooks (gated by ENABLE_EVAL_HOOKS env flag)
# ---------------------------------------------------------------------------
class EvalTeamRequest(BaseModel):
    name: Optional[str] = None
    rpm: Optional[int] = Field(default=60, ge=1)
    budget_inr: Optional[float] = Field(default=500.0, ge=0.0)
    blocked_topics: Optional[List[str]] = None
    routing_policy: Optional[str] = "cheapest"


@app.post("/api/eval/team")
async def eval_create_team(
    body: Optional[EvalTeamRequest] = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Required test hook: create a team with one API key and return {"api_key": "..."}."""
    _require_eval_hooks()
    req = body or EvalTeamRequest()
    short_id = uuid.uuid4().hex[:8]
    name = (req.name or f"eval-team-{short_id}").strip()
    slug = f"eval-{short_id}"
    policy = normalize_policy(req.routing_policy)

    team = Team(
        name=name,
        slug=slug,
        routing_policy=policy,
        budget_inr=req.budget_inr if req.budget_inr is not None else 500.0,
        blocked_topics=list(req.blocked_topics or []),
    )
    db.add(team)
    await db.flush()

    raw_key, key_hash, prefix = generate_api_key()
    api_key = ApiKey(
        team_id=team.id,
        name="eval-key",
        key_hash=key_hash,
        key_prefix=prefix,
        rpm_limit=req.rpm if req.rpm is not None else 60,
    )
    db.add(api_key)
    await db.commit()

    return {"api_key": raw_key}


@app.get("/api/eval/providers")
async def eval_list_providers() -> Dict[str, List[str]]:
    """Required test hook: return exact provider names accepted by X-Tomato-Chaos."""
    _require_eval_hooks()
    return {"providers": get_provider_registry().configured_providers()}


# ---------------------------------------------------------------------------
# OpenAI-Compatible Data Plane (M1 + M2)
# ---------------------------------------------------------------------------
@app.get("/v1/models")
async def list_models(
    _auth: tuple[Team, ApiKey] = Depends(authenticate_api_key),
) -> Dict[str, Any]:
    return {"object": "list", "data": get_provider_registry().list_models_openai()}


@app.post("/v1/chat/completions")
async def chat_completions(
    payload: Dict[str, Any],
    auth: tuple[Team, ApiKey] = Depends(authenticate_api_key),
    x_tomato_chaos: Optional[str] = Header(default=None, alias="X-Tomato-Chaos"),
):
    """OpenAI-compatible Chat Completions with M2 policy routing, retries,
    circuit breaker, automatic cross-provider fallback, and X-Tomato-Chaos support.
    """
    team, _api_key = auth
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
                    "message": "No LLM providers configured. Set GROQ_API_KEY and/or GEMINI_API_KEY.",
                    "type": "configuration_error",
                }
            },
        )

    # Unknown model names (including "auto") route by the team's policy.
    requested_model = str(payload.get("model") or "auto").strip()
    policy = normalize_policy(team.routing_policy)
    is_stream = bool(payload.get("stream", False))

    if is_stream:
        try:
            (
                provider,
                model_name,
                it,
                first_chunk,
                fallback_used,
                chain,
                chaos_triggered,
            ) = await open_routed_stream(
                payload=payload,
                requested_model=requested_model,
                policy=policy,
                chaos_header=x_tomato_chaos,
            )
        except ProviderError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "error": {
                        "message": exc.message,
                        "type": exc.error_type,
                        "provider": exc.provider,
                    }
                },
            )

        async def sse_generator() -> AsyncIterator[str]:
            yield f"data: {json.dumps(first_chunk.data)}\n\n"
            try:
                async for chunk in it:
                    yield f"data: {json.dumps(chunk.data)}\n\n"
            except ProviderError as exc:
                await get_state_store().cb_record_failure(provider, exc.message)
                err_payload = {
                    "error": {
                        "message": exc.message,
                        "type": exc.error_type,
                        "provider": exc.provider,
                    }
                }
                yield f"data: {json.dumps(err_payload)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            sse_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Tomato-Policy": policy,
                "X-Tomato-Provider": provider,
                "X-Tomato-Model": model_name,
                "X-Tomato-Fallback": str(fallback_used).lower(),
                "X-Tomato-Fallback-Chain": ",".join(chain),
                "X-Tomato-Chaos-Triggered": str(chaos_triggered).lower(),
            },
        )

    t0 = time.perf_counter()
    try:
        outcome = await route_chat_completion(
            payload=payload,
            requested_model=requested_model,
            policy=policy,
            chaos_header=x_tomato_chaos,
        )
    except ProviderError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "message": exc.message,
                    "type": exc.error_type,
                    "provider": exc.provider,
                }
            },
        )

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return JSONResponse(
        status_code=200,
        content=outcome.result.response_json,
        headers={
            "X-Tomato-Policy": policy,
            "X-Tomato-Provider": outcome.result.provider,
            "X-Tomato-Model": outcome.result.model,
            "X-Tomato-Fallback": str(outcome.fallback_used).lower(),
            "X-Tomato-Fallback-Chain": ",".join(outcome.fallback_chain),
            "X-Tomato-Chaos-Triggered": str(outcome.chaos_triggered).lower(),
            "X-Tomato-Latency-Ms": str(total_ms),
        },
    )
