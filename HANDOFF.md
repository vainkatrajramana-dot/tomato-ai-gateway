# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (Live deploy at `https://tomato-ai-gateway-1egm.onrender.com`, Redis verified), **M5 (verified live: PII redaction, `blocked_topics` 403 on chat/stream, JSON schema chat/stream; repair retry unit-tested)**, **M3 (Budgets & Rate Limits: per-team token & INR budgets, per-key RPM sliding window, clear 429s, exact provider token accounting on chat & stream, `GET /api/usage`, `db_backend` added to `/health`)**.
- **In Progress:** Ready for Step 6 (**M7: Observability** — async trace pipeline via Redis Streams + dashboard with p50/p95 latency, error rate, spend by team).
- **Not Yet Confirmed:** Live Render deployment not yet re-tested with M3 (`db_backend` + 429s + usage) until Render deploys this push.
- **Not Yet Built:** M7, M6, M4, M8, Admin UI.

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
