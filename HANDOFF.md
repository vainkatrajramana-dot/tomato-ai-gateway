# HANDOFF.md

## Current State
- **Completed:** M1 (Gateway: `/v1/chat/completions`, SSE, tool calls, Groq + Gemini), M2 (routing policies, retries/backoff, circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/team`, `/api/eval/providers`), and Step 3 deployment files (`backend/Dockerfile`, `render.yaml`, Neon `DATABASE_URL` SSL normalization).
- **In Progress:** Step 3 — waiting for user to create free Neon Postgres, Upstash Redis, and Render web service, paste env vars, and share live URL for testing.
- **Not Yet Built:** M5, M3, M7, M6, M4, M8, Admin UI.
- **Not Yet Enforced:** `rpm`, `budget_inr`, `blocked_topics` are saved by `/api/eval/team` but enforced in Steps 4 (M5) & 5 (M3).

## Exact Contracts Kept
- `POST /v1/chat/completions` (`Authorization: Bearer`, `stream: true`, `tools`, `"model": "auto"`)
- `X-Tomato-Chaos: fail-provider=<name>`
- `POST /api/eval/team`, `GET /api/eval/providers` (`ENABLE_EVAL_HOOKS=true`)
- Models: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash`
