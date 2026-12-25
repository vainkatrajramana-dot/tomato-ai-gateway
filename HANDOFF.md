# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (Live deploy at `https://tomato-ai-gateway-1egm.onrender.com`, Redis + Neon Postgres verified), M5 (verified live), M3 (verified live), **M7 (live: `trace_backend: "redis_streams"`, `/` 200, `/dashboard` & `/api/metrics` 401 without password; 4 live test requests sent under `M7-Live-Check` — user should refresh `/dashboard` to confirm 4 traces saved)**, **M6 (Prompt Registry & Background Evals: versioned prompts w/ `{{variables}}`, promote live w/o redeploy, eval datasets, background v1 vs v2 across 2 models on accuracy/latency/cost)**, **M8 (local refund-resolution agent: gateway-backed tools, mock orders, web page, dashboard traces; 28/28 tests pass)**.
- **Completed and verified live:** M4 semantic cache using Gemini embeddings, post-PII-redaction input, team/model/system/settings isolation, configurable similarity threshold and TTL, safe bypass rules, and M7 dashboard hit-rate traces. Identical live Gemini requests returned `MISS` then `HIT` (both HTTP 200); authenticated `/api/metrics` showed the cache-hit trace and updated rate.
- **Live verification (2026-12-24):** M6 created prompt versions 1 and 2, completed a 4-comparison eval on two models with 0 provider errors, and promoted v2. M8 `/api/agent/refunds` returned 200 for `TMT-1001` and `TMT-1002`; a repeated `TMT-1001` lookup made no second refund action.
- **Live test artifacts:** Live M8 and M6 test teams are left intact. TMT-1001 is refunded after the live success test.
- **Live test artifact:** M4 cold-miss/hit check used a dedicated `M4-Live-Check-20261225` eval team.

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
- M8: `GET /refund-agent`; `POST /api/agent/refunds` (team Bearer key), mock tools `lookup_order` and `issue_refund`; each model turn uses the existing gateway handler and emits its usual trace.
- M4: `X-Tomato-Cache: HIT|MISS|BYPASS`; Gemini `gemini-embedding-2`; `SEMANTIC_CACHE_THRESHOLD` (0.92 default), `SEMANTIC_CACHE_TTL_SECONDS` (300 default), `SEMANTIC_CACHE_ENABLED` (true default); dashboard hit rate is trace-backed.
