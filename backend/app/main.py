from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.budgets import check_limits, record_usage
from app.config import get_settings
from app.dashboard_html import render_dashboard_html, render_home_html
from app.db import AsyncSessionLocal, get_db, init_db
from app.guardrails import (
    build_repair_messages,
    check_blocked_topics,
    redact_messages,
    validate_json_schema_output,
)
from app.models import ApiKey, EvalDataset, EvalRun, Prompt, PromptVersion, Team
from app.prompts_evals import (
    execute_eval_run,
    extract_variables,
    promote_prompt_version,
    render_template,
)
from app.providers.base import ProviderError
from app.providers.registry import get_provider_registry, normalize_policy
from app.refund_agent import TOOLS as REFUND_TOOLS
from app.refund_agent import execute_tool as execute_refund_tool
from app.router import open_routed_stream, route_chat_completion
from app.security import generate_api_key, hash_api_key
from app.semantic_cache import (
    cache_fingerprint,
    embed_query,
    extract_cache_query,
    find_cache_hit,
    store_cache_entry,
)
from app.state_store import get_state_store
from app.traces import compute_dashboard_metrics, get_trace_pipeline

logger = logging.getLogger("tomato.gateway")
_basic_auth = HTTPBasic(auto_error=False)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    await get_state_store().init()
    traces = get_trace_pipeline()
    await traces.init()
    traces.start_worker(AsyncSessionLocal)
    try:
        yield
    finally:
        await traces.stop_worker()


app = FastAPI(
    title="Tomato AI Platform — Gateway (M1 + M2 + M5 + M3 + M7)",
    description=(
        "OpenAI-compatible LLM gateway with per-team API keys, streaming SSE, tool calls, "
        "policy routing, retries/backoff, circuit breaker, chaos hook, guardrails, budgets, "
        "async Redis Streams tracing, and observability dashboard."
    ),
    version="0.5.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def restrict_view_password_scope(request: Request, call_next):
    credentials = await _basic_auth(request)
    settings = get_settings()
    is_admin = bool(
        credentials
        and settings.dashboard_password
        and secrets.compare_digest(
            credentials.password, settings.dashboard_password
        )
    )
    is_viewer = bool(
        credentials
        and settings.dashboard_view_password
        and secrets.compare_digest(
            credentials.password, settings.dashboard_view_password
        )
    )
    if (
        is_viewer
        and not is_admin
        and request.url.path not in {"/dashboard", "/api/metrics"}
    ):
        return JSONResponse(
            status_code=403,
            content={
                "detail": "View-only dashboard credentials are limited to dashboard viewing."
            },
        )
    return await call_next(request)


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


def require_dashboard_auth(
    credentials: Optional[HTTPBasicCredentials] = Depends(_basic_auth),
) -> str:
    """Require the full dashboard password for control-plane operations."""
    settings = get_settings()
    expected = settings.dashboard_password
    if credentials and expected and secrets.compare_digest(credentials.password, expected):
        return credentials.username
    if (
        credentials
        and settings.dashboard_view_password
        and secrets.compare_digest(
            credentials.password, settings.dashboard_view_password
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="View-only dashboard credentials cannot modify platform state.",
        )
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="DASHBOARD_PASSWORD is not configured on this server.",
        )
    raise HTTPException(
        status_code=401,
        detail="Authentication required",
        headers={"WWW-Authenticate": 'Basic realm="Tomato AI Dashboard"'},
    )


def require_dashboard_view_auth(
    credentials: Optional[HTTPBasicCredentials] = Depends(_basic_auth),
) -> str:
    """Allow dashboard viewing with either the full or view-only password."""
    settings = get_settings()
    if credentials:
        for expected in (
            settings.dashboard_password,
            settings.dashboard_view_password,
        ):
            if expected and secrets.compare_digest(credentials.password, expected):
                return credentials.username
    if not settings.dashboard_password and not settings.dashboard_view_password:
        raise HTTPException(
            status_code=503,
            detail="Dashboard passwords are not configured on this server.",
        )
    raise HTTPException(
        status_code=401,
        detail="Authentication required",
        headers={"WWW-Authenticate": 'Basic realm="Tomato AI Dashboard"'},
    )


def _require_eval_hooks() -> None:
    if not get_settings().enable_eval_hooks:
        raise HTTPException(
            status_code=404,
            detail={"error": {"message": "Eval hooks are disabled on this deployment."}},
        )


def _emit_trace(
    *,
    request_id: str,
    team: Team,
    route_policy: str,
    requested_model: str,
    resolved_provider: str = "",
    resolved_model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cost_inr: float = 0.0,
    latency_ms: float = 0.0,
    cache_hit: bool = False,
    fallback_used: bool = False,
    chaos_triggered: bool = False,
    schema_repaired: bool = False,
    pii_redacted_count: int = 0,
    blocked_topic: str = "",
    is_stream: bool = False,
    status_code: int = 200,
    error_type: str = "",
    sanitized_prompt_preview: str = "",
) -> None:
    """Publish a sanitized trace event asynchronously without blocking the request."""
    get_trace_pipeline().publish_background(
        {
            "request_id": request_id,
            "team_id": team.id,
            "team_name": team.name,
            "route_policy": route_policy,
            "requested_model": requested_model,
            "resolved_provider": resolved_provider,
            "resolved_model": resolved_model,
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "total_tokens": int(prompt_tokens) + int(completion_tokens),
            "cost_inr": float(cost_inr),
            "latency_ms": round(float(latency_ms), 2),
            "cache_hit": bool(cache_hit),
            "fallback_used": bool(fallback_used),
            "chaos_triggered": bool(chaos_triggered),
            "schema_repaired": bool(schema_repaired),
            "pii_redacted_count": int(pii_redacted_count),
            "blocked_topic": blocked_topic,
            "is_stream": bool(is_stream),
            "status_code": int(status_code),
            "error_type": error_type,
            "sanitized_prompt_preview": sanitized_prompt_preview[:200],
            "created_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(),
        }
    )


# ---------------------------------------------------------------------------
# Public Home Page, Health & Dashboard (M7)
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def home() -> str:
    registry = get_provider_registry()
    state = get_state_store()
    traces = get_trace_pipeline()
    return render_home_html(
        providers=registry.configured_providers(),
        state_backend=state.backend,
        db_backend="postgres" if get_settings().is_postgres else "sqlite",
        trace_backend=traces.backend,
    )


class RefundRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=40)
    reason: str = Field(min_length=1, max_length=1000)


@app.get("/refund-agent", response_class=HTMLResponse)
async def refund_agent_page() -> str:
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tomato Refund Resolution</title><style>
body{font:16px system-ui;background:#0f1117;color:#e8ecf1;max-width:680px;margin:40px auto;padding:20px}
main{background:#171a23;border:1px solid #262b3b;border-radius:12px;padding:24px}
h1{color:#ff5b4a}label{display:block;margin:14px 0 5px}input,textarea,button{box-sizing:border-box;width:100%;padding:10px;border-radius:6px;border:1px solid #394154;background:#11141c;color:#e8ecf1}
button{margin-top:18px;background:#ff5b4a;border:0;font-weight:700;cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere}
a{color:#7dd3fc}
</style></head><body><main>
<h1>Tomato Refund Resolution</h1>
<p>Resolve a mock order using the gateway-backed agent. Try TMT-1001, TMT-1002, or TMT-1003.</p>
<form id="refund-form">
<label for="key">Tomato gateway API key</label><input id="key" type="password" autocomplete="off" required>
<label for="order">Order ID</label><input id="order" value="TMT-1001" required>
<label for="reason">Customer issue</label><textarea id="reason" required>My delivered order was incomplete.</textarea>
<button>Resolve refund</button></form><pre id="result" aria-live="polite"></pre>
<a href="/">Home</a> · <a href="/dashboard">Dashboard</a>
</main><script>
document.getElementById("refund-form").addEventListener("submit",async e=>{
 e.preventDefault();const result=document.getElementById("result");result.textContent="Working…";
 try{const response=await fetch("/api/agent/refunds",{method:"POST",headers:{"Content-Type":"application/json","Authorization":"Bearer "+document.getElementById("key").value},body:JSON.stringify({order_id:document.getElementById("order").value,reason:document.getElementById("reason").value})});
 const data=await response.json();result.textContent=JSON.stringify(data,null,2);if(!response.ok)result.textContent="Request failed ("+response.status+"): "+result.textContent;
 }catch(error){result.textContent="Request failed: "+error.message}
});
</script></body></html>"""


@app.post("/api/agent/refunds")
async def resolve_refund(
    req: RefundRequest,
    auth: tuple[Team, ApiKey] = Depends(authenticate_api_key),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Run a bounded refund-agent tool loop, with each model turn through this gateway."""
    try:
        stage = "initializing"
        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are Tomato's refund-resolution agent. Use lookup_order before deciding. "
                    "A refund can be issued only by issue_refund and only for a delivered, "
                    "not-yet-refunded order. Do not claim a refund succeeded unless the tool confirms it. "
                    "Explain the outcome briefly."
                ),
            },
            {
                "role": "user",
                "content": f"Order ID: {req.order_id}\nCustomer issue: {req.reason}",
            },
        ]
        tool_results: List[Dict[str, Any]] = []
        team, _api_key = auth
        target_order_id = req.order_id.strip().upper()
        order_was_looked_up = False

        for _ in range(4):
            stage = "gateway_turn"
            async with AsyncSessionLocal() as gateway_db:
                fresh_auth = (
                    await gateway_db.execute(
                        select(ApiKey, Team)
                        .join(Team, Team.id == ApiKey.team_id)
                        .where(ApiKey.id == auth[1].id, ApiKey.is_active.is_(True))
                    )
                ).first()
                if fresh_auth is None:
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "error": "Refund agent team credentials became unavailable.",
                            "stage": "gateway_turn",
                        },
                    )
                fresh_api_key, fresh_team = fresh_auth
                team_snapshot = SimpleNamespace(
                    id=fresh_team.id,
                    name=fresh_team.name,
                    slug=fresh_team.slug,
                    routing_policy=fresh_team.routing_policy,
                    blocked_topics=list(fresh_team.blocked_topics or []),
                    budget_inr=fresh_team.budget_inr,
                    spent_inr=fresh_team.spent_inr,
                    token_budget=fresh_team.token_budget,
                    spent_tokens=fresh_team.spent_tokens,
                )
                api_key_snapshot = SimpleNamespace(
                    id=fresh_api_key.id,
                    key_prefix=fresh_api_key.key_prefix,
                    rpm_limit=fresh_api_key.rpm_limit,
                )
                response = await chat_completions(
                    {
                        "model": "auto",
                        "messages": messages,
                        "tools": REFUND_TOOLS,
                        "tool_choice": "auto",
                    },
                    auth=(team_snapshot, api_key_snapshot),
                    db=gateway_db,
                    x_tomato_chaos=None,
                )
            if not isinstance(response, JSONResponse):
                raise HTTPException(
                    status_code=502,
                    detail={
                        "error": "Gateway returned an unexpected refund-agent response.",
                        "stage": "gateway_response_parse",
                    },
                )
            stage = "gateway_response_parse"
            data = json.loads(response.body)
            if response.status_code >= 400:
                raise HTTPException(
                    status_code=response.status_code,
                    detail={
                        "error": "Refund agent could not reach the gateway.",
                        "gateway_status": response.status_code,
                        "stage": "gateway_turn",
                    },
                )
            choices = data.get("choices") or []
            if not choices or not isinstance(choices[0].get("message"), dict):
                raise HTTPException(
                    status_code=502,
                    detail={
                        "error": "Refund agent received no assistant message from the gateway.",
                        "stage": "gateway_response_parse",
                    },
                )
            assistant = choices[0]["message"]
            calls = assistant.get("tool_calls") or []
            if not calls:
                return {
                    "order_id": req.order_id,
                    "resolution": assistant.get("content") or "",
                    "tool_results": tool_results,
                    "team": team.name,
                }

            messages.append(assistant)
            for call in calls:
                if not isinstance(call, dict):
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "error": "Refund agent received an invalid tool call.",
                            "stage": "tool_response_parse",
                        },
                    )
                function = call.get("function") or {}
                name = function.get("name", "") if isinstance(function, dict) else ""
                stage = f"tool_{name or 'unknown'}"
                raw_arguments = function.get("arguments") if isinstance(function, dict) else None
                if isinstance(raw_arguments, dict):
                    arguments = raw_arguments
                elif isinstance(raw_arguments, str):
                    try:
                        arguments = json.loads(raw_arguments)
                    except json.JSONDecodeError:
                        arguments = {}
                else:
                    arguments = {}
                if not isinstance(arguments, dict):
                    result = {"error": "Tool arguments must be a JSON object."}
                elif str(arguments.get("order_id", "")).strip().upper() != target_order_id:
                    result = {"error": "This request can access only its submitted order ID."}
                elif name == "issue_refund" and not order_was_looked_up:
                    result = {"error": "Look up the order before requesting a refund."}
                else:
                    result = await execute_refund_tool(name, arguments)
                    if name == "lookup_order" and result.get("order"):
                        order_was_looked_up = True
                tool_results.append({"tool": name, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(call.get("id") or ""),
                        "content": json.dumps(result),
                    }
                )

        raise HTTPException(
            status_code=502,
            detail={
                "error": "Refund agent exceeded the tool-call limit without a final resolution.",
                "stage": "tool_loop_limit",
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("refund_agent_failed order_id=%s stage=%s", req.order_id, stage)
        raise HTTPException(
            status_code=502,
            detail={
                "error": "Refund agent encountered an unexpected gateway or tool error.",
                "stage": stage,
                "error_type": exc.__class__.__name__,
            },
        ) from exc


@app.get("/health")
async def health() -> Dict[str, Any]:
    """Health check showing configured provider names & backends (never leaks secrets)."""
    registry = get_provider_registry()
    state = get_state_store()
    traces = get_trace_pipeline()
    return {
        "status": "ok",
        "stage": "M6",
        "configured_providers": registry.configured_providers(),
        "models_available": len(registry.models),
        "state_backend": state.backend,
        "db_backend": "postgres" if get_settings().is_postgres else "sqlite",
        "trace_backend": traces.backend,
    }


@app.get("/api/providers/status")
async def providers_status() -> Dict[str, Any]:
    """Show live circuit breaker state and EWMA latency per provider."""
    registry = get_provider_registry()
    state = get_state_store()
    statuses = [await state.cb_status(p) for p in registry.configured_providers()]
    return {"providers": statuses, "state_backend": state.backend}


@app.get("/api/metrics")
async def api_metrics(
    _user: str = Depends(require_dashboard_view_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Password-protected JSON metrics: p50/p95 latency, error rate, spend by team."""
    metrics = await compute_dashboard_metrics(db)
    registry = get_provider_registry()
    state = get_state_store()
    providers = [await state.cb_status(p) for p in registry.configured_providers()]
    return {
        **metrics,
        "providers": providers,
        "trace_backend": get_trace_pipeline().backend,
    }


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(
    _user: str = Depends(require_dashboard_view_auth),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Password-protected observability dashboard."""
    metrics = await compute_dashboard_metrics(db)
    registry = get_provider_registry()
    state = get_state_store()
    providers = [await state.cb_status(p) for p in registry.configured_providers()]
    return render_dashboard_html(metrics, providers, get_trace_pipeline().backend)


# ---------------------------------------------------------------------------
# M6 Prompt Registry & Background Evals (password-protected)
# ---------------------------------------------------------------------------
class PromptCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    system_template: str = Field(min_length=1)
    user_template: str = "{{input}}"
    changelog: str = "Initial version"


class PromptVersionRequest(BaseModel):
    system_template: str = Field(min_length=1)
    user_template: str = "{{input}}"
    changelog: str = ""


class PromoteRequest(BaseModel):
    version: int = Field(ge=1)


class EvalDatasetRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    cases: List[Dict[str, Any]] = Field(min_length=1)


class EvalRunRequest(BaseModel):
    prompt_name: str
    dataset_name: str
    versions: List[int] = Field(min_length=1)
    models: List[str] = Field(min_length=1)


def _serialize_prompt(p: Prompt) -> Dict[str, Any]:
    return {
        "name": p.name,
        "description": p.description,
        "active_version": p.active_version,
        "versions": [
            {
                "version": v.version,
                "system_template": v.system_template,
                "user_template": v.user_template,
                "variables": v.variables,
                "changelog": v.changelog,
                "is_active": v.is_active,
                "created_at": v.created_at.isoformat() if v.created_at else "",
            }
            for v in p.versions
        ],
    }


@app.post("/api/prompts", status_code=201)
async def create_prompt(
    req: PromptCreateRequest,
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    existing = (
        await db.execute(select(Prompt).where(Prompt.name == req.name))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"Prompt '{req.name}' already exists.")
    vars_list = extract_variables(req.system_template, req.user_template)
    prompt = Prompt(name=req.name, description=req.description, active_version=1)
    db.add(prompt)
    await db.flush()
    db.add(
        PromptVersion(
            prompt_id=prompt.id,
            version=1,
            system_template=req.system_template,
            user_template=req.user_template,
            variables=vars_list,
            changelog=req.changelog,
            is_active=True,
        )
    )
    await db.commit()
    loaded = (
        await db.execute(
            select(Prompt).options(selectinload(Prompt.versions)).where(Prompt.id == prompt.id)
        )
    ).scalar_one()
    return _serialize_prompt(loaded)


@app.post("/api/prompts/{name}/versions", status_code=201)
async def add_prompt_version(
    name: str,
    req: PromptVersionRequest,
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    prompt = (
        await db.execute(
            select(Prompt).options(selectinload(Prompt.versions)).where(Prompt.name == name)
        )
    ).scalar_one_or_none()
    if prompt is None:
        raise HTTPException(status_code=404, detail=f"Prompt '{name}' not found.")
    next_ver = max((v.version for v in prompt.versions), default=0) + 1
    vars_list = extract_variables(req.system_template, req.user_template)
    db.add(
        PromptVersion(
            prompt_id=prompt.id,
            version=next_ver,
            system_template=req.system_template,
            user_template=req.user_template,
            variables=vars_list,
            changelog=req.changelog,
            is_active=False,
        )
    )
    prompt_id = prompt.id
    await db.commit()
    db.expire_all()
    loaded = (
        await db.execute(
            select(Prompt).options(selectinload(Prompt.versions)).where(Prompt.id == prompt_id)
        )
    ).scalar_one()
    return _serialize_prompt(loaded)


@app.get("/api/prompts")
async def list_prompts(
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    prompts = (
        await db.execute(select(Prompt).options(selectinload(Prompt.versions)))
    ).scalars().all()
    return {"prompts": [_serialize_prompt(p) for p in prompts]}


@app.get("/api/prompts/{name}/active")
async def get_active_prompt(
    name: str,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Fetch the currently live promoted version (zero redeploy)."""
    prompt = (
        await db.execute(
            select(Prompt).options(selectinload(Prompt.versions)).where(Prompt.name == name)
        )
    ).scalar_one_or_none()
    if prompt is None:
        raise HTTPException(status_code=404, detail=f"Prompt '{name}' not found.")
    ver = next((v for v in prompt.versions if v.is_active), None)
    if ver is None:
        raise HTTPException(status_code=404, detail=f"No active version for '{name}'.")
    return {
        "name": prompt.name,
        "version": ver.version,
        "system_template": ver.system_template,
        "user_template": ver.user_template,
        "variables": ver.variables,
    }


@app.post("/api/prompts/{name}/render")
async def render_active_prompt(
    name: str,
    variables: Dict[str, Any] = Body(default_factory=dict),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Render the live active prompt version with supplied {{variables}}."""
    prompt = (
        await db.execute(
            select(Prompt).options(selectinload(Prompt.versions)).where(Prompt.name == name)
        )
    ).scalar_one_or_none()
    if prompt is None:
        raise HTTPException(status_code=404, detail=f"Prompt '{name}' not found.")
    ver = next((v for v in prompt.versions if v.is_active), None)
    if ver is None:
        raise HTTPException(status_code=404, detail=f"No active version for '{name}'.")
    return {
        "name": prompt.name,
        "version": ver.version,
        "system": render_template(ver.system_template, variables),
        "user": render_template(ver.user_template, variables),
    }


@app.post("/api/prompts/{name}/promote")
async def promote_prompt(
    name: str,
    req: PromoteRequest,
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    try:
        promoted = await promote_prompt_version(db, name, req.version)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if promoted is None:
        raise HTTPException(status_code=404, detail=f"Prompt '{name}' not found.")
    return _serialize_prompt(promoted)


@app.post("/api/evals/datasets", status_code=201)
async def upsert_eval_dataset(
    req: EvalDatasetRequest,
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    ds = (
        await db.execute(select(EvalDataset).where(EvalDataset.name == req.name))
    ).scalar_one_or_none()
    if ds is None:
        ds = EvalDataset(name=req.name, description=req.description, cases=req.cases)
        db.add(ds)
    else:
        ds.description = req.description
        ds.cases = req.cases
    await db.commit()
    return {"name": ds.name, "description": ds.description, "case_count": len(ds.cases)}


@app.get("/api/evals/datasets")
async def list_eval_datasets(
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    rows = (await db.execute(select(EvalDataset))).scalars().all()
    return {
        "datasets": [
            {"name": d.name, "description": d.description, "case_count": len(d.cases or [])}
            for d in rows
        ]
    }


@app.post("/api/evals/runs", status_code=202)
async def start_eval_run(
    req: EvalRunRequest,
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Queue a background eval run comparing prompt versions across models."""
    run = EvalRun(
        prompt_name=req.prompt_name,
        dataset_name=req.dataset_name,
        versions=req.versions,
        models=req.models,
        status="pending",
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    asyncio.create_task(execute_eval_run(run.id, AsyncSessionLocal))
    return {"run_id": run.id, "status": run.status}


@app.get("/api/evals/runs")
async def list_eval_runs(
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    rows = (
        await db.execute(select(EvalRun).order_by(desc(EvalRun.created_at)).limit(25))
    ).scalars().all()
    return {
        "runs": [
            {
                "run_id": r.id,
                "prompt_name": r.prompt_name,
                "dataset_name": r.dataset_name,
                "versions": r.versions,
                "models": r.models,
                "status": r.status,
                "summary": r.summary,
                "created_at": r.created_at.isoformat() if r.created_at else "",
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            }
            for r in rows
        ]
    }


@app.get("/api/evals/runs/{run_id}")
async def get_eval_run(
    run_id: str,
    _user: str = Depends(require_dashboard_auth),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    r = (await db.execute(select(EvalRun).where(EvalRun.id == run_id))).scalar_one_or_none()
    if r is None:
        raise HTTPException(status_code=404, detail="Eval run not found.")
    return {
        "run_id": r.id,
        "prompt_name": r.prompt_name,
        "dataset_name": r.dataset_name,
        "versions": r.versions,
        "models": r.models,
        "status": r.status,
        "summary": r.summary,
        "details": r.details,
        "error_message": r.error_message,
        "created_at": r.created_at.isoformat() if r.created_at else "",
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
    }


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
# OpenAI-Compatible Data Plane (M1 + M2 + M5 + M3 + M7)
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
    """OpenAI-compatible Chat Completions with routing, guardrails, limits & async tracing."""
    t_start = time.perf_counter()
    request_id = f"req_{uuid.uuid4().hex[:12]}"
    team, api_key = auth
    registry = get_provider_registry()
    policy = normalize_policy(team.routing_policy)
    requested_model = str(payload.get("model") or "auto").strip()
    is_stream = bool(payload.get("stream", False))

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

    # M3 Budgets & Rate Limits
    decision = await check_limits(team, api_key)
    if not decision.allowed:
        _emit_trace(
            request_id=request_id,
            team=team,
            route_policy=policy,
            requested_model=requested_model,
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            is_stream=is_stream,
            status_code=decision.status_code,
            error_type=decision.error_type,
        )
        return JSONResponse(
            status_code=decision.status_code,
            content={"error": {"message": decision.message, "type": decision.error_type}},
            headers={"Retry-After": str(decision.retry_after_sec), "X-Tomato-Request-Id": request_id},
        )

    # M5 Guardrail 1: Redact PII BEFORE provider call, logging, and tracing.
    sanitized_messages, pii_count, pii_categories = redact_messages(messages)
    sanitized_payload = dict(payload)
    sanitized_payload["messages"] = sanitized_messages
    last_preview = str(sanitized_messages[-1].get("content", ""))[:120]

    logger.info(
        "gateway_request id=%s team=%s model=%s stream=%s pii_redacted=%d cats=%s preview=%r",
        request_id,
        team.slug,
        requested_model,
        is_stream,
        pii_count,
        ",".join(pii_categories),
        last_preview,
    )

    # M5 Guardrail 2: Enforce blocked_topics policy
    matched_topic = check_blocked_topics(sanitized_messages, list(team.blocked_topics or []))
    if matched_topic is not None:
        logger.info("gateway_blocked id=%s team=%s topic=%r", request_id, team.slug, matched_topic)
        _emit_trace(
            request_id=request_id,
            team=team,
            route_policy=policy,
            requested_model=requested_model,
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            pii_redacted_count=pii_count,
            blocked_topic=matched_topic,
            is_stream=is_stream,
            status_code=403,
            error_type="policy_violation",
            sanitized_prompt_preview=last_preview,
        )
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
                "X-Tomato-Request-Id": request_id,
                "X-Tomato-PII-Redacted": str(pii_count),
                "X-Tomato-Blocked-Topic": matched_topic,
            },
        )

    response_format = sanitized_payload.get("response_format")
    needs_schema_check = (
        isinstance(response_format, dict)
        and response_format.get("type") == "json_schema"
        and bool((response_format.get("json_schema") or {}).get("schema"))
    )

    guardrail_headers = {
        "X-Tomato-Request-Id": request_id,
        "X-Tomato-PII-Redacted": str(pii_count),
        "X-Tomato-PII-Categories": ",".join(pii_categories),
    }

    semantic_settings = get_settings()
    cache_embedding: Optional[List[float]] = None
    cache_key = ""
    cache_status = "BYPASS"
    cache_query = (
        extract_cache_query(sanitized_messages)
        if semantic_settings.semantic_cache_enabled
        and not is_stream
        and not sanitized_payload.get("tools")
        and sanitized_payload.get("tool_choice") in (None, "none")
        else None
    )
    if cache_query is not None:
        user_text, system_prompt = cache_query
        cache_key = cache_fingerprint(
            requested_model, policy, system_prompt, sanitized_payload
        )
        try:
            cache_embedding = await embed_query(user_text)
            ewma = {
                provider: await get_state_store().get_latency(provider)
                for provider in registry.configured_providers()
            }
            candidates = [
                (spec.provider, spec.model)
                for spec in registry.rank_candidates(requested_model, policy, ewma)
            ]
            cached = await find_cache_hit(
                db,
                team_id=team.id,
                fingerprint=cache_key,
                embedding=cache_embedding,
                candidates=candidates,
                threshold=semantic_settings.semantic_cache_threshold,
            )
            cache_status = "MISS"
            if cached is not None:
                cached_response = json.loads(json.dumps(cached.response_json))
                cached_response["id"] = f"chatcmpl-cache-{uuid.uuid4().hex}"
                total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                _emit_trace(
                    request_id=request_id,
                    team=team,
                    route_policy=policy,
                    requested_model=requested_model,
                    resolved_provider=cached.resolved_provider,
                    resolved_model=cached.resolved_model,
                    latency_ms=total_ms,
                    cache_hit=True,
                    pii_redacted_count=pii_count,
                    status_code=200,
                    sanitized_prompt_preview=last_preview,
                )
                return JSONResponse(
                    status_code=200,
                    content=cached_response,
                    headers={
                        **guardrail_headers,
                        "X-Tomato-Cache": "HIT",
                        "X-Tomato-Cache-Similarity-Threshold": str(
                            semantic_settings.semantic_cache_threshold
                        ),
                    },
                )
        except Exception as exc:
            cache_embedding = None
            cache_status = "BYPASS"
            logger.warning(
                "semantic_cache_unavailable error_type=%s; bypassing cache",
                type(exc).__name__,
            )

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
            _emit_trace(
                request_id=request_id,
                team=team,
                route_policy=policy,
                requested_model=requested_model,
                resolved_provider=exc.provider,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                pii_redacted_count=pii_count,
                is_stream=True,
                status_code=exc.status_code,
                error_type=exc.error_type,
                sanitized_prompt_preview=last_preview,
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
                headers=guardrail_headers,
            )

        async def sse_generator() -> AsyncIterator[str]:
            prompt_tokens = int(first_chunk.prompt_tokens or 0)
            completion_tokens = int(first_chunk.completion_tokens or 0)
            status_code = 200
            err_type = ""
            yield f"data: {json.dumps(first_chunk.data)}\n\n"
            try:
                async for chunk in it:
                    if chunk.prompt_tokens:
                        prompt_tokens = max(prompt_tokens, int(chunk.prompt_tokens))
                    if chunk.completion_tokens:
                        completion_tokens = max(completion_tokens, int(chunk.completion_tokens))
                    yield f"data: {json.dumps(chunk.data)}\n\n"
            except ProviderError as exc:
                status_code = exc.status_code
                err_type = exc.error_type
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
                _emit_trace(
                    request_id=request_id,
                    team=team,
                    route_policy=policy,
                    requested_model=requested_model,
                    resolved_provider=provider,
                    resolved_model=model_name,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_inr=cost_inr,
                    latency_ms=(time.perf_counter() - t_start) * 1000.0,
                    fallback_used=fallback_used,
                    chaos_triggered=chaos_triggered,
                    pii_redacted_count=pii_count,
                    is_stream=True,
                    status_code=status_code,
                    error_type=err_type,
                    sanitized_prompt_preview=last_preview,
                )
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
                "X-Tomato-Cache": "BYPASS",
                **guardrail_headers,
            },
        )

    # Non-streaming OR streaming+json_schema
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
        _emit_trace(
            request_id=request_id,
            team=team,
            route_policy=policy,
            requested_model=requested_model,
            resolved_provider=exc.provider,
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            pii_redacted_count=pii_count,
            is_stream=is_stream,
            status_code=exc.status_code,
            error_type=exc.error_type,
            sanitized_prompt_preview=last_preview,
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
            headers=guardrail_headers,
        )

    total_prompt_tokens = int(outcome.result.prompt_tokens or 0)
    total_completion_tokens = int(outcome.result.completion_tokens or 0)
    total_cost_inr = registry.calculate_cost_inr(
        outcome.result.provider,
        outcome.result.model,
        total_prompt_tokens,
        total_completion_tokens,
    )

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
            logger.info("gateway_schema_repair id=%s team=%s reason=%r", request_id, team.slug, err_reason)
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
                _emit_trace(
                    request_id=request_id,
                    team=team,
                    route_policy=policy,
                    requested_model=requested_model,
                    resolved_provider=exc.provider,
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                    cost_inr=total_cost_inr,
                    latency_ms=(time.perf_counter() - t_start) * 1000.0,
                    schema_repaired=True,
                    pii_redacted_count=pii_count,
                    is_stream=is_stream,
                    status_code=exc.status_code,
                    error_type=exc.error_type,
                    sanitized_prompt_preview=last_preview,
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
                _emit_trace(
                    request_id=request_id,
                    team=team,
                    route_policy=policy,
                    requested_model=requested_model,
                    resolved_provider=outcome.result.provider,
                    resolved_model=outcome.result.model,
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                    cost_inr=total_cost_inr,
                    latency_ms=(time.perf_counter() - t_start) * 1000.0,
                    fallback_used=outcome.fallback_used,
                    chaos_triggered=outcome.chaos_triggered,
                    schema_repaired=True,
                    pii_redacted_count=pii_count,
                    is_stream=is_stream,
                    status_code=502,
                    error_type="schema_validation_error",
                    sanitized_prompt_preview=last_preview,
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

    choices = outcome.result.response_json.get("choices") or []
    has_tool_calls = any(
        bool((choice.get("message") or {}).get("tool_calls"))
        for choice in choices
    )
    if cache_embedding is not None and not has_tool_calls:
        await store_cache_entry(
            AsyncSessionLocal,
            team_id=team.id,
            fingerprint=cache_key,
            embedding=cache_embedding,
            response_json=outcome.result.response_json,
            resolved_provider=outcome.result.provider,
            resolved_model=outcome.result.model,
        )

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    _emit_trace(
        request_id=request_id,
        team=team,
        route_policy=policy,
        requested_model=requested_model,
        resolved_provider=outcome.result.provider,
        resolved_model=outcome.result.model,
        prompt_tokens=total_prompt_tokens,
        completion_tokens=total_completion_tokens,
        cost_inr=total_cost_inr,
        latency_ms=total_ms,
        fallback_used=outcome.fallback_used,
        chaos_triggered=outcome.chaos_triggered,
        schema_repaired=schema_repaired,
        pii_redacted_count=pii_count,
        is_stream=is_stream,
        status_code=200,
        sanitized_prompt_preview=last_preview,
    )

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
        "X-Tomato-Cache": cache_status,
        **guardrail_headers,
    }

    if is_stream:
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
