# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (live Render, Redis + Neon Postgres), M5, M3, M7 (Redis Streams traces; authenticated dashboard/metrics), M6 (versioned prompts, eval datasets and two-model runs), and M8 (gateway-backed refund agent, mock orders, web page, dashboard traces).
- **Completed and verified live:** M4 semantic cache using Gemini embeddings, post-PII-redaction input, team/model/system/settings isolation, configurable similarity threshold and TTL, safe bypass rules, and M7 dashboard hit-rate traces. Identical live Gemini requests returned `MISS` then `HIT` (both HTTP 200); authenticated `/api/metrics` showed the cache-hit trace and updated rate.
- **Live verification (2026-12-24):** M6 created prompt versions 1 and 2, completed a 4-comparison eval on two models with 0 provider errors, and promoted v2. M8 `/api/agent/refunds` returned 200 for `TMT-1001` and `TMT-1002`; a repeated `TMT-1001` lookup made no second refund action.
- **Live test artifacts:** Live M8 and M6 test teams are left intact. TMT-1001 is refunded after the live success test.
- **Live test artifact:** M4 cold-miss/hit check used a dedicated `M4-Live-Check-20261225` eval team.
- **G2 local benchmark:** `backend/benchmarks/g2_stream_load.py` completed 50/50 mocked SSE streams with zero external provider calls. Two final runs measured gateway-overhead p95 of 1,880.74 ms and 3,254.43 ms. Default SQLAlchemy pool trial completed 15/50 before pool-checkout timeouts; full runs use a benchmark-only pool size of 100. Target (<50 ms) is missed.
- **Live rerun (2026-12-25):** M6 completed 5 cases × 2 prompt versions × 2 models (20 provider calls; 0 provider errors); v2 promoted. Accuracy: v1 Groq 100%, Gemini 80%; v2 both 100%. M8 `TMT-1002` returned 200 with `lookup_order`; no refund was issued.
- **Dashboard access:** `DASHBOARD_PASSWORD` grants full control-plane access. Optional, distinct `DASHBOARD_VIEW_PASSWORD` is read-only and limited to `/dashboard` and `/api/metrics`; credentials are not committed.
- **Dashboard viewer verification (2026-12-25):** View-only Basic Auth is rejected with `403` on every other route, including prompt/eval operations and public eval hooks. The viewer password also works when no admin password is configured. Backend suite: 32 passed.
- **Dashboard viewer scope correction (2026-12-25):** Removed app-wide viewer credential blocking; `/`, `/health`, and `/refund-agent` remain public. Dashboard-protected prompt/eval writes still reject the viewer password with `403`; the otherwise-public team-creation test hook explicitly rejects viewer credentials.
- **Dashboard login recheck (2026-12-25):** Updated the ignored local `.env` setting; live `/dashboard` and `/api/metrics` both returned 200 using username `admin`. Password value remains uncommitted.

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
- M8: `GET /refund-agent`; `POST /api/agent/refunds` (team Bearer key), mock tools `lookup_order` and `issue_refund`; each model turn uses the existing gateway handler and emits its usual trace.
- M4: `X-Tomato-Cache: HIT|MISS|BYPASS`; Gemini `gemini-embedding-2`; `SEMANTIC_CACHE_THRESHOLD` (0.92 default), `SEMANTIC_CACHE_TTL_SECONDS` (300 default), `SEMANTIC_CACHE_ENABLED` (true default); dashboard hit rate is trace-backed.
- M3: `GET /api/usage`. M6: `/api/prompts` and `/api/evals/*`. M7: `GET /`, `/dashboard`, `/api/metrics`, and `/api/providers/status`.
- **2026-12-25 audit:** All 23 live OpenAPI path/method pairs are documented. Chat, SSE, chaos fallback, synthetic PII redaction, blocked-topic `403`, zero-budget `429`, and public/authenticated route probes passed. Pattern-based scan found no secret candidates in tracked files or reachable Git history; no `.env` path appears in history. `BRIEF.md` is ignored, not committed.
