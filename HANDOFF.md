# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (Live deploy at `https://tomato-ai-gateway-1egm.onrender.com` with `state_backend: "redis"` verified).
- **In Progress:** Ready for Step 4 (**M5: Guardrails** — PII redaction, blocked topics, JSON schema repair retry).
- **Not Yet Confirmed:** `/health` does not yet report `db_backend` (`postgres` vs `sqlite`) or restart persistence; will add `"db_backend"` to `/health` in Step 4.
- **Not Yet Built:** M5, M3, M7, M6, M4, M8, Admin UI.
- **Not Yet Enforced:** `rpm`, `budget_inr`, `blocked_topics` are saved by `/api/eval/team` but enforced in Steps 4 (M5) & 5 (M3).

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
