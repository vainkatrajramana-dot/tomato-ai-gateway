# Architecture — Tomato AI Platform

This document grows step-by-step as each requirement is built. It always reflects **what is actually implemented today**, not wishful plans.

---

## Current Architecture (Step 1 — M1 Only)

```mermaid
flowchart LR
  Client["Client / App"] -->|"Authorization: Bearer tmt_..."| GW["FastAPI Gateway\nPOST /v1/chat/completions"]
  GW -->|"SHA-256 key lookup"| DB[("SQLite (local)\nPostgres (prod)")]
  GW -->|"Exact model match"| Groq["Groq API\n(OpenAI-compatible)"]
  GW -->|"Exact model match"| Gemini["Google Gemini API\n(OpenAI-compatible)"]
```

### Planned Additions (Upcoming Steps)
- **Step 2 (M2):** Routing policies (`cheapest`, `fastest`, `best_quality`), retries/backoff, Redis circuit breaker, `X-Tomato-Chaos`, `/api/eval/*`.
- **Step 4 (M5):** PII redaction (phone, email, Aadhaar, PAN), blocked topics, JSON schema repair retry.
- **Step 5 (M3):** Per-key RPM + per-team token/₹ budget checks.
- **Step 6 (M7):** Async trace pipeline (`Gateway -> Redis Streams -> Trace Worker -> Postgres`).
- **Step 7 (M6):** Prompt registry + eval runner.
- **Step 8 (M4):** Semantic cache (`pgvector` + team isolation).
- **Step 9 (M8):** Tomato refund-resolution agent calling only the Gateway.

---

## Data Model (Current — M1)

| Table | Purpose | Key Columns |
| :--- | :--- | :--- |
| `teams` | Product teams calling LLMs via the gateway | `id`, `name`, `slug`, `created_at` |
| `api_keys` | Per-team Bearer keys (hashed, never plaintext) | `id`, `team_id`, `name`, `key_hash`, `key_prefix`, `is_active`, `created_at` |

---

## Design Decisions & Trade-offs (M1)

1. **One reusable OpenAI-compatible HTTP adapter (`OpenAICompatProvider`)**
   - Both Groq and Google Gemini expose OpenAI-compatible `/chat/completions` endpoints.
   - Using `httpx.AsyncClient` with connection pooling avoids heavy SDK bloat and keeps latency low.
   - *Trade-off:* If a provider adds a non-OpenAI feature later, we override it in its subclass (`GroqProvider` / `GeminiProvider`).

2. **Hashed API keys (`SHA-256`)**
   - Plaintext `tmt_...` keys are shown once at creation; only `key_hash` is stored in Postgres/SQLite.
   - If the database is leaked, raw keys cannot be recovered.

3. **Peek first SSE chunk before sending HTTP 200**
   - On `stream: true`, the gateway reads the **first chunk** from the upstream provider before starting `StreamingResponse`.
   - *Why:* If the upstream provider returns `429` or `500`, the client gets a real HTTP error code instead of a broken half-open `200 text/event-stream` — and in Step 2 (M2), this lets us fall back cleanly to another provider before sending any bytes to the client.

4. **SQLite locally, PostgreSQL in production**
   - Lets a non-coder run and test immediately on Windows without installing Docker/Postgres, while using Neon/Supabase Postgres in production by changing one env var (`DATABASE_URL`).
