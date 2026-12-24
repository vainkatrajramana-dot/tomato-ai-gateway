# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (Live deploy at `https://tomato-ai-gateway-1egm.onrender.com`, Redis + Neon Postgres verified), M5 (verified live), **M3 (verified live: RPM 429, INR budget 429, token budget 429, exact chat & streaming token matching = 117)**, **M7 (Async Redis Streams trace pipeline -> Postgres, no PII/keys in traces, public `/` home page, password-protected `/dashboard` and `/api/metrics` via `DASHBOARD_PASSWORD`)**.
- **In Progress:** User needs to add `DASHBOARD_PASSWORD` env var in Render before testing `/dashboard` live. Next build step: **M6 (Prompt Registry & Evals)**.
- **Not Yet Confirmed:** Live Render deployment not yet re-tested with M7 until Render deploys this push and `DASHBOARD_PASSWORD` is set.
- **Not Yet Built:** M6, M4, M8, Admin UI.

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
