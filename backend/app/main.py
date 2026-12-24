from __future__ import annotations

import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.budgets import check_limits, record_usage
from app.config import get_settings
from app.db import AsyncSessionLocal, get_db, init_db
from app.guardrails import (
    build_repair_messages,
    check_blocked_topics,
    redact_messages,
    validate_json_schema_output,
)
from app.models import ApiKey, Team
from app.providers.base import ProviderError
from app.providers.registry import get_provider_registry, normalize_policy
from app.router import open_routed_stream, route_chat_completion
from app.security import generate_api_key, hash_api_key
from app.state_store import get_state_store

logger = logging.getLogger("tomato.gateway")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    await get_state_store().init()
    yield


app = FastAPI(
    title="Tomato AI Platform — Gateway (M1 + M2 + M5 + M3)",
    description=(
        "OpenAI-compatible LLM gateway with per-team API keys, streaming SSE, tool calls, "
        "policy routing, retries/backoff, circuit breaker, chaos hook, guardrails, budgets, and eval hooks."
    ),
    version="0.4.0",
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
        "stage": "M3",
        "configured_providers": registry.configured_providers(),
        "models_available": len(registry.models),
        "state_backend": state.backend,
        "db_backend": "postgres" if get_settings().is_postgres else "sqlite",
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
    token_budget: Optional[int] = Field(default=1_000_000, ge=0)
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
        token_budget=req.token_budget if req.token_budget is not None else 1_000_000,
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


@app.get("/api/usage")
async def get_team_usage(
    auth: tuple[Team, ApiKey] = Depends(authenticate_api_key),
) -> Dict[str, Any]:
    """Return authenticated team's exact token/INR usage and configured limits."""
    team, api_key = auth
    return {
        "team": team.name,
        "routing_policy": team.routing_policy,
        "spent_tokens": team.spent_tokens,
        "token_budget": team.token_budget,
        "spent_inr": round(team.spent_inr, 6),
        "budget_inr": team.budget_inr,
        "rpm_limit": api_key.rpm_limit,
    }


@app.post("/v1/chat/completions")
async def chat_completions(
    payload: Dict[str, Any],
    auth: tuple[Team, ApiKey] = Depends(authenticate_api_key),
    db: AsyncSession = Depends(get_db),
    x_tomato_chaos: Optional[str] = Header(default=None, alias="X-Tomato-Chaos"),
):
    """OpenAI-compatible Chat Completions with M2 routing, M5 guardrails, and M3 limits."""
    team, api_key = auth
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

    # M3 Budgets & Rate Limits: enforce per-team budgets and per-key RPM before calling providers.
    decision = await check_limits(team, api_key)
    if not decision.allowed:
        return JSONResponse(
            status_code=decision.status_code,
            content={
                "error": {
                    "message": decision.message,
                    "type": decision.error_type,
                }
            },
            headers={"Retry-After": str(decision.retry_after_sec)},
        )

    # M5 Guardrail 1: Redact PII (phone, email, Aadhaar, PAN) BEFORE provider call and logging.
    sanitized_messages, pii_count, pii_categories = redact_messages(messages)
    sanitized_payload = dict(payload)
    sanitized_payload["messages"] = sanitized_messages

    # Log only the redacted preview (never raw PII or secrets)
    last_preview = str(sanitized_messages[-1].get("content", ""))[:120]
    logger.info(
        "gateway_request team=%s model=%s stream=%s pii_redacted=%d cats=%s preview=%r",
        team.slug,
        payload.get("model") or "auto",
        bool(payload.get("stream", False)),
        pii_count,
        ",".join(pii_categories),
        last_preview,
    )

    # M5 Guardrail 2: Enforce team's blocked_topics policy on both chat & streaming requests.
    matched_topic = check_blocked_topics(sanitized_messages, list(team.blocked_topics or []))
    if matched_topic is not None:
        logger.info("gateway_blocked team=%s topic=%r", team.slug, matched_topic)
        return JSONResponse(
            status_code=403,
            content={
                "error": {
                    "message": f"Request blocked by team policy (topic: '{matched_topic}').",
                    "type": "policy_violation",
                    "topic": matched_topic,
                }
            },
            headers={
                "X-Tomato-PII-Redacted": str(pii_count),
                "X-Tomato-Blocked-Topic": matched_topic,
            },
        )

    # Unknown model names (including "auto") route by the team's policy.
    requested_model = str(sanitized_payload.get("model") or "auto").strip()
    policy = normalize_policy(team.routing_policy)
    is_stream = bool(sanitized_payload.get("stream", False))
    response_format = sanitized_payload.get("response_format")
    needs_schema_check = (
        isinstance(response_format, dict)
        and response_format.get("type") == "json_schema"
        and bool((response_format.get("json_schema") or {}).get("schema"))
    )

    guardrail_headers = {
        "X-Tomato-PII-Redacted": str(pii_count),
        "X-Tomato-PII-Categories": ",".join(pii_categories),
    }

    if is_stream and not needs_schema_check:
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
                payload=sanitized_payload,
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
                headers=guardrail_headers,
            )

        async def sse_generator() -> AsyncIterator[str]:
            prompt_tokens = int(first_chunk.prompt_tokens or 0)
            completion_tokens = int(first_chunk.completion_tokens or 0)
            yield f"data: {json.dumps(first_chunk.data)}\n\n"
            try:
                async for chunk in it:
                    if chunk.prompt_tokens:
                        prompt_tokens = max(prompt_tokens, int(chunk.prompt_tokens))
                    if chunk.completion_tokens:
                        completion_tokens = max(completion_tokens, int(chunk.completion_tokens))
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
            finally:
                # Record exact provider-reported streaming usage using a fresh DB session.
                cost_inr = registry.calculate_cost_inr(
                    provider, model_name, prompt_tokens, completion_tokens
                )
                try:
                    async with AsyncSessionLocal() as usage_db:
                        await record_usage(
                            usage_db, team.id, prompt_tokens, completion_tokens, cost_inr
                        )
                except Exception as exc:
                    logger.warning("Failed to record streaming usage for team=%s: %s", team.slug, exc)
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
                "X-Tomato-Schema-Repaired": "false",
                **guardrail_headers,
            },
        )

    # Non-streaming OR streaming+json_schema (buffered so invalid JSON can be repaired before sending)
    t0 = time.perf_counter()
    call_payload = dict(sanitized_payload)
    call_payload["stream"] = False
    try:
        outcome = await route_chat_completion(
            payload=call_payload,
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
            headers=guardrail_headers,
        )

    # Accumulate exact provider token counts across initial call + optional repair retry.
    total_prompt_tokens = int(outcome.result.prompt_tokens or 0)
    total_completion_tokens = int(outcome.result.completion_tokens or 0)
    total_cost_inr = registry.calculate_cost_inr(
        outcome.result.provider,
        outcome.result.model,
        total_prompt_tokens,
        total_completion_tokens,
    )

    # M5 Guardrail 3: JSON-schema output validation with ONE automatic repair retry.
    schema_repaired = False
    if needs_schema_check:
        valid, err_reason = validate_json_schema_output(
            outcome.result.response_json, response_format
        )
        if not valid:
            schema_obj = (response_format.get("json_schema") or {}).get("schema") or {}
            bad_choices = outcome.result.response_json.get("choices") or []
            bad_output = (
                ((bad_choices[0].get("message") or {}).get("content") or "")
                if bad_choices
                else ""
            )
            repair_payload = dict(call_payload)
            repair_payload["messages"] = build_repair_messages(
                sanitized_messages, str(bad_output), schema_obj, err_reason or "Invalid JSON"
            )
            logger.info(
                "gateway_schema_repair team=%s reason=%r", team.slug, err_reason
            )
            try:
                outcome = await route_chat_completion(
                    payload=repair_payload,
                    requested_model=requested_model,
                    policy=policy,
                    chaos_header=x_tomato_chaos,
                )
            except ProviderError as exc:
                await record_usage(
                    db, team.id, total_prompt_tokens, total_completion_tokens, total_cost_inr
                )
                return JSONResponse(
                    status_code=exc.status_code,
                    content={
                        "error": {
                            "message": exc.message,
                            "type": exc.error_type,
                            "provider": exc.provider,
                        }
                    },
                    headers={**guardrail_headers, "X-Tomato-Schema-Repaired": "true"},
                )
            total_prompt_tokens += int(outcome.result.prompt_tokens or 0)
            total_completion_tokens += int(outcome.result.completion_tokens or 0)
            total_cost_inr += registry.calculate_cost_inr(
                outcome.result.provider,
                outcome.result.model,
                int(outcome.result.prompt_tokens or 0),
                int(outcome.result.completion_tokens or 0),
            )
            valid2, err2 = validate_json_schema_output(
                outcome.result.response_json, response_format
            )
            schema_repaired = True
            if not valid2:
                await record_usage(
                    db, team.id, total_prompt_tokens, total_completion_tokens, total_cost_inr
                )
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": {
                            "message": f"Model output failed JSON schema validation after 1 repair retry: {err2}",
                            "type": "schema_validation_error",
                        }
                    },
                    headers={**guardrail_headers, "X-Tomato-Schema-Repaired": "true"},
                )

    await record_usage(
        db, team.id, total_prompt_tokens, total_completion_tokens, total_cost_inr
    )

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    resp_headers = {
        "X-Tomato-Policy": policy,
        "X-Tomato-Provider": outcome.result.provider,
        "X-Tomato-Model": outcome.result.model,
        "X-Tomato-Fallback": str(outcome.fallback_used).lower(),
        "X-Tomato-Fallback-Chain": ",".join(outcome.fallback_chain),
        "X-Tomato-Chaos-Triggered": str(outcome.chaos_triggered).lower(),
        "X-Tomato-Latency-Ms": str(total_ms),
        "X-Tomato-Schema-Repaired": str(schema_repaired).lower(),
        "X-Tomato-Prompt-Tokens": str(total_prompt_tokens),
        "X-Tomato-Completion-Tokens": str(total_completion_tokens),
        "X-Tomato-Total-Tokens": str(total_prompt_tokens + total_completion_tokens),
        "X-Tomato-Cost-Inr": f"{total_cost_inr:.6f}",
        **guardrail_headers,
    }

    if is_stream:
        # Emit validated (and if needed repaired) JSON as OpenAI-compatible SSE chunks
        data = outcome.result.response_json
        cid = data.get("id", f"chatcmpl-{uuid.uuid4().hex[:12]}")
        content_text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""

        async def validated_sse() -> AsyncIterator[str]:
            chunk1 = {
                "id": cid,
                "object": "chat.completion.chunk",
                "model": outcome.result.model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": content_text}, "finish_reason": None}],
            }
            chunk2 = {
                "id": cid,
                "object": "chat.completion.chunk",
                "model": outcome.result.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": data.get("usage") or {},
            }
            yield f"data: {json.dumps(chunk1)}\n\n"
            yield f"data: {json.dumps(chunk2)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            validated_sse(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", **resp_headers},
        )

    return JSONResponse(
        status_code=200,
        content=outcome.result.response_json,
        headers=resp_headers,
    )
