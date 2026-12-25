# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (Live deploy at `https://tomato-ai-gateway-1egm.onrender.com`, Redis + Neon Postgres verified), M5 (verified live), M3 (verified live), **M7 (live: `trace_backend: "redis_streams"`, `/` 200, `/dashboard` & `/api/metrics` 401 without password; 4 live test requests sent under `M7-Live-Check` — user should refresh `/dashboard` to confirm 4 traces saved)**, **M6 (Prompt Registry & Background Evals: versioned prompts w/ `{{variables}}`, promote live w/o redeploy, eval datasets, background v1 vs v2 across 2 models on accuracy/latency/cost)**, **M8 (local refund-resolution agent: gateway-backed tools, mock orders, web page, dashboard traces; 28/28 tests pass)**.
- **Blocked:** M4 is not started; M8 hardening is in progress after live `/api/agent/refunds` HTTP 500 responses.
- **Live verification (2026-12-24):** M6 created prompt versions 1 and 2, completed a 4-comparison eval on two models with 0 provider errors, and promoted v2. M8 page returned 200; two agent requests returned 500. Real-provider and direct two-turn tool tests passed locally with Groq and Gemini, including Gemini's thought signature fields.
- **Live test artifacts:** Three M8 eval teams and the temporary M6 prompt, dataset, and run were left intact. The TMT-1001 mock refund state is uncertain after its failed HTTP request.
- **Not Yet Built:** M4.

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
- M8: `GET /refund-agent`; `POST /api/agent/refunds` (team Bearer key), mock tools `lookup_order` and `issue_refund`; each model turn uses the existing gateway handler and emits its usual trace.
