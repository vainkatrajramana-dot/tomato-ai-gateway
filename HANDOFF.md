# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (Live deploy at `https://tomato-ai-gateway-1egm.onrender.com`, Redis + Neon Postgres verified), M5 (verified live), M3 (verified live), **M7 (live: `trace_backend: "redis_streams"`, `/` 200, `/dashboard` & `/api/metrics` 401 without password; 4 live test requests sent under `M7-Live-Check` — user should refresh `/dashboard` to confirm 4 traces saved)**, **M6 (Prompt Registry & Background Evals: versioned prompts w/ `{{variables}}`, promote live w/o redeploy, eval datasets, background v1 vs v2 across 2 models on accuracy/latency/cost)**, **M8 (local refund-resolution agent: gateway-backed tools, mock orders, web page, dashboard traces; 28/28 tests pass)**.
- **In Progress:** Ready for Step 8 (**M4: Semantic Cache** — embedding-based, configurable threshold & TTL, team isolation, hit-rate metric).
- **Not Yet Confirmed:** Exact trace count on live `/dashboard` (protected by user's `DASHBOARD_PASSWORD`). Live M6 test pending Render deploy of this push.
- **Not Yet Built:** M4.
- **Not Yet Confirmed:** M8 live deployment; local integration tests cover gateway tool calls and dashboard traces.

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
- M8: `GET /refund-agent`; `POST /api/agent/refunds` (team Bearer key), mock tools `lookup_order` and `issue_refund`; each model turn uses the existing gateway handler and emits its usual trace.
