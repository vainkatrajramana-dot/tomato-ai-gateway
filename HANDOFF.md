# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway), M2 (routing, retries, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/*`), Step 3 (Live deploy at `https://tomato-ai-gateway-1egm.onrender.com` with `state_backend: "redis"` verified), **M5 (Guardrails: PII redaction for phone/email/Aadhaar/PAN before provider & logs, `blocked_topics` 403 enforcement, JSON-schema validation with 1 automatic repair retry including `stream: true`)**.
- **In Progress:** Ready for Step 5 (**M3: Budgets & Rate Limits** — per-key RPM, per-team ₹/token budgets, 429s, exact provider token accounting).
- **Not Yet Confirmed:** Live Render deployment not yet re-tested with M5 until Render finishes deploying this push. `/health` does not yet report `db_backend`.
- **Not Yet Built:** M3, M7, M6, M4, M8, Admin UI.
- **Not Yet Enforced:** `rpm`, `budget_inr`, `token_budget` are saved by `/api/eval/team` and enforced in Step 5 (M3).

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
