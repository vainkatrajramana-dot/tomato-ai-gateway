# Architecture — Tomato AI Platform

This document grows step-by-step as each requirement is built. It always reflects **what is actually implemented today**.

---

## Current Architecture (M1–M8 implemented; M4 live verified; G2 measured)

**Live verification:** M6 five-case, two-model eval completed with zero provider errors and v2 promotion; M8 ineligible-order check returned 200 and did not issue a refund. M4 identical Gemini requests returned `MISS` then `HIT`; authenticated dashboard and metrics logins returned 200.

```mermaid
flowchart LR
  Client["Client / Grader"] -->|"Authorization: Bearer tmt_...\nOptional X-Tomato-Chaos"| GW["FastAPI Gateway\nPOST /v1/chat/completions"]
  Eval["Eval Harness"] -->|"POST /api/eval/team\nGET /api/eval/providers"| GW
  GW -->|"SHA-256 key + policy + budget"| DB[("SQLite (local)\nNeon Postgres (prod)")]
  GW --> Limits["M3 Limits & Budgets\nRPM (Redis) + INR/Token Caps"]
  Limits --> Guard["M5 Guardrails\nPII Redact + Blocked Topics"]
  Guard --> Cache["M4 Semantic Cache\nGemini Embedding + Threshold/TTL"]
  Cache --> Router["Router\n(cheapest / fastest / best_quality)"]
  Cache -->|"Team-scoped HIT"| Reply["OpenAI-compatible response"]
  Cache <--> CacheDB[("semantic_cache_entries\nteam + fingerprint + embedding + expiry")]
  Embed["Gemini embedContent"] --> Cache
  Router <--> CB["Circuit Breaker + EWMA Latency\n(in-memory local / Redis prod)"]
  Router -->|"Primary or Fallback"| Groq["Groq API"]
  Router -->|"Primary or Fallback"| Gemini["Google Gemini API"]
  Router --> Schema["JSON Schema Check\n+ 1 Auto-Repair Retry"]
  GW -.->|"Non-blocking XADD"| Stream[("Redis Streams\ntomato:traces")]
  Stream --> Worker["Async Trace Worker\nXREADGROUP + Batch Insert"]
  Worker --> DB
  Admin["Admin Browser"] -->|"HTTP Basic Auth"| Dash["/dashboard & /api/metrics"]
  Dash --> DB
  Admin -->|"M6 prompt/eval API"| Prompts["/api/prompts/*\n/api/evals/*"]
  GW -->|"M3 authenticated usage"| Usage["GET /api/usage"]
  Browser["Refund Agent Page"] -->|"Team Bearer key"| Agent["/api/agent/refunds"]
  Agent -->|"lookup_order / issue_refund"| Orders[("In-memory mock orders")]
  Agent -->|"Each model turn via existing chat handler"| GW
```

## Exact M1–M8 Endpoint Contract

- **M1:** `GET /health`, `GET /v1/models`, `POST /v1/chat/completions` (Bearer key; SSE and tools).
- **M2:** `POST /api/eval/team`, `GET /api/eval/providers`, `X-Tomato-Chaos: fail-provider=<name>`.
- **M3:** `GET /api/usage`; limits are enforced on `POST /v1/chat/completions`.
- **M4:** `X-Tomato-Cache: HIT|MISS|BYPASS`; cache-hit rate is exposed by `GET /api/metrics`.
- **M5:** guardrails apply on `POST /v1/chat/completions`.
- **M6:** `GET, POST /api/prompts`; `POST /api/prompts/{name}/versions`; `GET /api/prompts/{name}/active`; `POST /api/prompts/{name}/render`; `POST /api/prompts/{name}/promote`; `GET, POST /api/evals/datasets`; `GET, POST /api/evals/runs`; `GET /api/evals/runs/{run_id}`.
- **M7:** `GET /`, `GET /dashboard`, `GET /api/metrics`, `GET /api/providers/status`.
- **M8:** `GET /refund-agent`, `POST /api/agent/refunds`; tool names `lookup_order` and `issue_refund`.

### Remaining Planned Addition
- G1: Admin UI and G3: shadow traffic remain unimplemented. G2's local mock run measured 1.88–3.25 s gateway-overhead p95, missing the 50 ms target; setup and limitations are in README.md.

---

## Data Model (Current — M4)

| Table | Purpose | Key Columns |
| :--- | :--- | :--- |
| `teams` | Product teams, routing policy, stored limits | `id`, `name`, `slug`, `routing_policy`, `budget_inr`, `token_budget`, `blocked_topics`, `created_at` |
| `api_keys` | Per-team Bearer keys (SHA-256 hash only) | `id`, `team_id`, `name`, `key_hash`, `key_prefix`, `rpm_limit`, `is_active`, `created_at` |
| `traces` | Sanitized per-request observability traces | `request_id`, `team_id`, `route_policy`, `resolved_provider`, `total_tokens`, `cost_inr`, `latency_ms`, `cache_hit`, `fallback_used`, `status_code`, `created_at` |
| `semantic_cache_entries` | M4 team-isolated successful completions; stores vectors, not raw prompt text | `team_id`, `fingerprint`, `embedding`, `response_json`, `resolved_provider`, `resolved_model`, `expires_at` |
| `prompts` & `prompt_versions` | Versioned prompts with `{{variables}}` & active flag | `name`, `active_version`, `version`, `system_template`, `user_template`, `variables`, `is_active` |
| `eval_datasets` & `eval_runs` | Eval test cases & background v1-vs-v2 comparison results | `prompt_name`, `dataset_name`, `versions`, `models`, `status`, `summary`, `details` |

*(Note: `budget_inr`, `token_budget`, `spent_inr`, `spent_tokens`, `blocked_topics`, and `rpm_limit` are all enforced on `/v1/chat/completions` as of Step 5.)*

---

## How the Circuit Breaker Works

Each provider (`groq`, `gemini`) has its own 3-state circuit breaker stored in Redis (or in-memory when `REDIS_URL=memory://`):

```mermaid
stateDiagram-v2
  [*] --> CLOSED
  CLOSED --> OPEN: >= 4 real failures in 30s
  OPEN --> HALF_OPEN: after 30s cooldown
  HALF_OPEN --> CLOSED: 2 probe requests succeed
  HALF_OPEN --> OPEN: any probe fails
```

- **CLOSED (normal):** Requests flow normally. Real `429`/`5xx`/timeout failures are recorded in a 30-second sliding window.
- **OPEN (protect users):** After too many failures, the gateway **skips the broken provider immediately** (zero timeout wait!) and goes straight to the backup provider.
- **HALF_OPEN (careful retry):** After the cooldown timer ends, the gateway sends 1–2 test ("probe") requests. If they succeed, the breaker returns to `CLOSED`. If one fails, it snaps right back to `OPEN`.
- **Chaos isolation:** `X-Tomato-Chaos: fail-provider=<name>` skips that provider for *that single request only* and does **not** increment the breaker's failure count, so automated chaos tests never hurt normal traffic.

---

## Design Decisions & Trade-offs (M2 + Step 3 Deploy)

1. **Cross-provider failover first:** `rank_candidates()` places the best model from each *distinct* provider ahead of backup models on the same provider so an entire provider outage fails over immediately.
2. **Streaming fallback before first byte:** On `stream: true`, `open_routed_stream()` reads the first chunk before returning HTTP `200`. If the primary returns `429`/`5xx`/timeout/chaos, it switches providers seamlessly before the client sees any partial stream.
3. **Indicative pricing table:** USD-per-1M-token rates in `registry.py` are approximate defaults for `cheapest` ranking; usage and INR budget accounting are implemented separately in M3.
4. **Redis with in-memory fallback:** Uses Redis when `REDIS_URL` is configured (so multiple Render workers share circuit-breaker state) and falls back cleanly to in-memory for zero-setup local dev.
5. **Neon Postgres URL normalization:** `normalize_database_url()` converts `postgres://`/`postgresql://` with `sslmode=require` into `postgresql+asyncpg://` with `connect_args={"ssl": True}` so Render + Neon free-tier persists data across restarts.
6. **M5 Guardrails before provider & logs:** PII (phone, email, Aadhaar via Verhoeff/context, PAN) is scrubbed into `[REDACTED_*]` placeholders before logging or forwarding upstream. `blocked_topics` returns HTTP `403` before any LLM call.
7. **Streaming + `json_schema` buffering:** Normal streams pass chunks through live. When `response_format.type == "json_schema"` is sent with `stream: true`, the gateway buffers the JSON response so invalid JSON can be repaired (1 retry max) before emitting valid SSE chunks. For Groq, `json_schema` is downgraded to `json_object` upstream while the gateway enforces full JSON-schema validation.
8. **M3 Budgets & Streaming Usage:** Budgets are checked before consuming an RPM slot (`429` with `Retry-After`). Token counts come strictly from provider responses (including Groq's `x_groq.usage` on streams and both calls during a schema repair retry), written atomically via SQL `UPDATE`. Streaming writes usage with a fresh `AsyncSessionLocal()` in `finally:` so the closed request session is never reused.
9. **M7 Hot Path Boundary & Trace Privacy:** The hot path ends immediately after returning the response/SSE and firing `publish_background()` (`XADD` onto Redis Streams `tomato:traces`). A background consumer group batch-inserts into Postgres/SQLite so trace writes never block requests. Only PII-redacted previews are stored — never raw PII or API keys. `DASHBOARD_PASSWORD` grants full control-plane access; optional, distinct `DASHBOARD_VIEW_PASSWORD` can view `/dashboard` and `/api/metrics` and is rejected on dashboard-protected control-plane writes. Public pages remain unaffected. Dashboard fails closed (`503`) when neither is configured.
10. **M4 Semantic Cache:** M5 redacts PII before Gemini embedding. Cache scope fingerprints requested model, routing policy, exact system prompt, generation settings, and embedding model; team ID is independently enforced in the DB query. Only single-turn, non-tool, non-streaming, non-personal, non-time-sensitive successful completions are cached. Gemini/API or cache-store errors bypass cache without blocking the normal gateway path. `Trace.cache_hit` feeds the existing dashboard hit-rate KPI.
