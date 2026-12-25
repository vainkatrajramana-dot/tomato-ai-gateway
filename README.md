# tomato-ai-gateway

AI gateway for Tomato with routing, fallback, budgets and tracing.

OpenAI-compatible internal LLM gateway built step-by-step for **AI Engineer · Scale (Round 2)**.

> **Live Link:** https://tomato-ai-gateway-1egm.onrender.com
> **Test logins — dashboard:** Open `/dashboard`; full access uses username `admin` and the configured `DASHBOARD_PASSWORD`. The view-only login uses username `admin` and the configured `DASHBOARD_VIEW_PASSWORD`; it can view the dashboard and metrics and is rejected on dashboard-protected write routes. Public pages such as `/`, `/health`, and `/refund-agent` remain accessible. **Judge test login (public demo, view only):** username `admin`, password `DemoView@1616`. If neither variable is set, dashboard pages return `503`.

---

## Feature Status (Honest Tracker)

| ID | Requirement | Status | Notes |
| :--- | :--- | :--- | :--- |
| **M1** | Gateway: `/v1/chat/completions`, SSE streaming, tool calls, 2+ real providers, per-team API keys | Verified live | Groq (`openai/gpt-oss-20b`, `openai/gpt-oss-120b`) and Gemini (`gemini-3.5-flash-lite`) passed live chat, SSE streaming, and tool calls. `gemini-3.8-flash` returned upstream 504/503 during an earlier test; M2 fallback is implemented and verified. |
| **M2** | Routing policies (`cheapest`, `fastest`, `best_quality`), fallback, retries, circuit breaker, chaos header, test hooks | Verified live | Automatic fallback covers 429, 5xx, timeout, and chaos failures, with retries/backoff and circuit-breaker state. Unit and live Groq/Gemini chaos failover passed for chat and SSE. |
| **Deploy** | Live free-tier deployment (Render + Neon Postgres + Upstash Redis) | Verified live | Live at `https://tomato-ai-gateway-1egm.onrender.com`; `/health` confirms Groq/Gemini, Redis state, Postgres database, and Redis Streams tracing. |
| **M5** | Guardrails (PII redaction, blocked topics, JSON schema repair retry) | Verified live | Phone, email, Aadhaar, and PAN patterns are redacted before providers/logging. Live tests passed for redaction, blocked-topic 403s, and JSON-schema chat/stream; repair retry is unit-tested. |
| **M3** | Budgets & rate limits (per-team ₹/tokens, per-key RPM, 429s) | Verified live | Live Render tests passed: `db_backend: "postgres"`, `state_backend: "redis"`, INR `429`, token `429`, RPM `429` (`Retry-After`), exact token match (`117`) on chat & streaming. |
| **M7** | Observability (async trace pipeline + dashboard) | Verified live | Async traces record route, provider, tokens, INR cost, latency, cache hit, and fallback. Dashboard reports p50/p95 latency, error rate, spend by team, and cache-hit rate. `trace_backend: "redis_streams"`; dashboard and metrics require Basic Auth. |
| **M6** | Prompt registry & evals (v1 vs v2 across 2 models, promote live) | Verified live | Five-case live re-run: 4 comparisons across Groq/Gemini, 0 provider errors; v2 promoted. Accuracy was v1 100%/80% and v2 100%/100% (Groq/Gemini). |
| **M4** | Semantic cache (embeddings, threshold, TTL, team isolation) | Verified live | Gemini `gemini-embedding-2` embeddings run only after M5 PII redaction. Matching is scoped by team, requested/resolved model, exact system prompt, routing policy, and generation settings. Default cosine threshold `0.92`; default TTL `300s`. Tool calls, multi-turn, personal/time-sensitive prompts, streams, and failed completions bypass storage. Live identical Gemini requests returned `MISS` then `HIT`; authenticated dashboard metrics showed the hit trace and updated cache-hit rate. |
| **M8** | Refund-resolution reference agent through gateway | Live verified | Real-provider local tool rounds passed for Groq and Gemini, including Gemini thought signatures. Live `/api/agent/refunds` returned 200 for `TMT-1001` and `TMT-1002`; the latest `TMT-1002` audit used `lookup_order` and issued no refund. |
| **G1** | Admin UI for teams, keys, budgets, and policies | ⏳ Pending | Not implemented. |
| **G2** | 50 concurrent streams; gateway overhead p95 under 50 ms | Measured locally; target missed | Mock-provider runs completed 50/50; gateway-overhead p95 was 1,881 ms and 3,254 ms across two runs. See the reproducible setup and limits below. |
| **G3** | Shadow traffic and comparison report | ⏳ Pending | Not implemented. |
| **Bonus** | MCP server, Hindi PII, A/B routing | ⏳ Pending | Optional brief items; not implemented. |

---

## Exact M1–M8 Endpoint Contract

- **M1:** `GET /health`; `GET /v1/models`; `POST /v1/chat/completions` — OpenAI-compatible API with `Authorization: Bearer <key>`, SSE (`stream: true`), and tools.
- **M2:** `POST /api/eval/team`; `GET /api/eval/providers` (both gated by `ENABLE_EVAL_HOOKS=true`); `X-Tomato-Chaos: fail-provider=<name>`; unknown `"model": "auto"` routes by team policy.
- **M3:** `GET /api/usage` — authenticated team usage and configured limits; budget and RPM rejections are returned on `POST /v1/chat/completions`.
- **M4:** `X-Tomato-Cache: HIT|MISS|BYPASS` on successful chat completions; hit rate is in `/api/metrics`.
- **M5:** PII redaction, blocked topics, and JSON-schema repair apply on `POST /v1/chat/completions`.
- **M6:** `GET, POST /api/prompts`; `POST /api/prompts/{name}/versions`; `GET /api/prompts/{name}/active`; `POST /api/prompts/{name}/render`; `POST /api/prompts/{name}/promote`; `GET, POST /api/evals/datasets`; `GET, POST /api/evals/runs`; `GET /api/evals/runs/{run_id}`.
- **M7:** `GET /`; `GET /dashboard`; `GET /api/metrics`; `GET /api/providers/status`. Dashboard and metrics use HTTP Basic Auth. `DASHBOARD_PASSWORD` grants full dashboard/control-plane access; optional `DASHBOARD_VIEW_PASSWORD` is restricted to dashboard and metrics viewing.
- **M8:** `GET /refund-agent`; `POST /api/agent/refunds` with `Authorization: Bearer <key>`; tools are exactly `lookup_order` and `issue_refund`.

### Latest Live M6 Results (5 Cases)

| Version | Model | Accuracy | Average latency | Total cost (INR) | Provider errors |
| :--- | :--- | ---: | ---: | ---: | ---: |
| v1 | `openai/gpt-oss-20b` | 100% | 462.57 ms | 0.017993 | 0 |
| v1 | `gemini-3.5-flash-lite` | 80% | 1,624.39 ms | 0.002747 | 0 |
| v2 | `openai/gpt-oss-20b` | 100% | 438.90 ms | 0.016965 | 0 |
| v2 | `gemini-3.5-flash-lite` | 100% | 1,769.69 ms | 0.005477 | 0 |

The demo orders are `TMT-1001` (delivered/refundable), `TMT-1002` (still preparing), and `TMT-1003` (already refunded). Refund execution checks the order state in the mock database; every model turn runs through `/v1/chat/completions`, so gateway limits and dashboard tracing apply.

M4 uses the existing `GEMINI_API_KEY` for the Gemini `embedContent` API. Optional environment settings: `SEMANTIC_CACHE_ENABLED` (default `true`), `SEMANTIC_CACHE_THRESHOLD` (default `0.92`), `SEMANTIC_CACHE_TTL_SECONDS` (default `300`), and `GEMINI_EMBEDDING_MODEL` (default `gemini-embedding-2`). Embedding outages bypass caching and continue through the existing gateway; unsuccessful model responses are never cached.

---

## Local Setup

1. **Copy environment template** (never commit `.env`):
   ```powershell
   Copy-Item .env.example .env
   ```
   Fill in your real `GROQ_API_KEY` (console.groq.com) and `GEMINI_API_KEY` (aistudio.google.com).

2. **Install dependencies:**
   ```powershell
   cd backend
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt greenlet
   ```

3. **Create a team & API key:**
   ```powershell
   .\.venv\Scripts\python.exe create_key.py "Support Team"
   ```
   Save the printed `tmt_...` key — only its SHA-256 hash is stored in the database.

4. **Run the gateway:**
   ```powershell
   .\.venv\Scripts\uvicorn.exe app.main:app --reload --port 8000
   ```
   Open `http://localhost:8000/refund-agent` and enter a team API key from step 3.

5. **Run automated tests:**
   ```powershell
   .\.venv\Scripts\pytest.exe -v
   ```

## G2: Local 50-Stream Mock Benchmark

Run from `backend`:

```powershell
.\.venv\Scripts\python.exe -m benchmarks.g2_stream_load
```

The harness sends one burst of 50 concurrent `stream: true` requests through the real FastAPI app using `httpx.ASGITransport`. It routes to the Groq adapter wired to `httpx.MockTransport`; the mock emits SSE after a configured 20 ms delay. Provider credentials are empty, Gemini is disabled, and no outbound LLM request or quota is used. It uses one local SQLite team (RPM 60), in-memory state/tracing, and a test-only SQLite connection pool of 100.

Gateway overhead is calculated per request as local request-to-`[DONE]` wall time minus the mock upstream stream duration measured inside its async byte stream. It includes app/auth/routing, SQLite usage writes, and local ASGI harness overhead; process startup is excluded.

| Run | Successful streams | End-to-end p95 | Mock stream p95 | Gateway overhead p95 |
| :--- | ---: | ---: | ---: | ---: |
| 1 | 50/50 | 1,922.41 ms | 41.93 ms | 1,880.74 ms |
| 2 | 50/50 | 3,293.24 ms | 40.57 ms | 3,254.43 ms |

Both runs miss the brief's 50 ms target; the large run-to-run spread is material. An initial run with the default SQLAlchemy pool (5 connections + 10 overflow) completed only 15/50 before pool-checkout timeouts. The reported full-burst runs raise the test-only SQLite pool to 100, so they do not measure that default pool bottleneck. This in-process SQLite result is not a Render/Postgres/Redis capacity test and does not include TLS, proxy, or real-provider behavior; repeat on the deployment before treating it as production latency.

 ## How to Try the Refund Agent (Judge Steps)
 1. Create a test key in PowerShell:

```powershell
(Invoke-RestMethod -Method Post -Uri "https://tomato-ai-gateway-1egm.onrender.com/api/eval/team" -ContentType "application/json" -Body "{}").api_key
```

2. Open https://tomato-ai-gateway-1egm.onrender.com/refund-agent
3. Paste the key, enter order `TMT-1001`, and type: My delivered order was incomplete.
4. Click **Resolve refund**. If this order was already refunded, the agent may say so.
   
## How to Try M4 (Judge Steps)

Use the live gateway with a new eval team so its first request is a cold miss. The API key remains in the current PowerShell session and is not printed:

```powershell
$base = "https://tomato-ai-gateway-1egm.onrender.com"
$team = Invoke-RestMethod -Method Post -Uri "$base/api/eval/team" -ContentType "application/json" -Body '{"name":"M4-Judge-Check"}'
$key = $team.api_key
$headers = @{ Authorization = "Bearer $key" }
$body = @{
  model = "gemini-3.5-flash-lite"
  messages = @(
    @{ role = "system"; content = "Answer briefly." }
    @{ role = "user"; content = "Best way to store fresh basil leaves" }
  )
  temperature = 0.2
} | ConvertTo-Json -Depth 10 -Compress
$first = Invoke-WebRequest -Method Post -Uri "$base/v1/chat/completions" -Headers $headers -ContentType "application/json" -Body $body
$second = Invoke-WebRequest -Method Post -Uri "$base/v1/chat/completions" -Headers $headers -ContentType "application/json" -Body $body
$first.Headers["X-Tomato-Cache"]
$second.Headers["X-Tomato-Cache"]
```

Expected: `MISS`, then `HIT`. Repeat with a different system prompt, model, or generation setting to verify it misses. Open `/dashboard` and check **Cache Hit Rate**; it is protected by the configured `DASHBOARD_PASSWORD`. Cache hits are team-isolated and expire after the configured TTL.

---

## AI Usage Log

| Date | Tool / Assistant | What it was used for | Verification |
| :--- | :--- | :--- | :--- |
| 2026-12-23 | Antigravity (Gemini) | Planned simple free-tier architecture and built Step 1 (M1 Gateway: FastAPI app, Groq & Gemini adapters, per-team API key auth, SSE streaming, tool calls, unit tests, docs) | `pytest -v` (6/6 passed with `httpx.MockTransport`). |
| 2026-12-23 | Antigravity (Gemini) | Updated models to `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash` and ran live Groq & Gemini tests | Live tests passed for chat, SSE stream, and tool calls on Groq + `gemini-3.5-flash-lite`; `gemini-3.8-flash` returned upstream 504/503 high demand. |
| 2026-12-23 | Antigravity (Gemini) | Built Step 2 (M2: routing policies, retries w/ backoff, Redis/in-memory circuit breaker, `X-Tomato-Chaos`, `"model": "auto"`, `/api/eval/team`, `/api/eval/providers`) | `pytest -v` (11/11 passed) + live chaos tests passed for both `fail-provider=groq` and `fail-provider=gemini` across normal chat and SSE streaming. |
| 2026-12-23 | Antigravity (Gemini) | Step 3 deploy prep: fixed `backend/Dockerfile`, added `render.yaml`, added Neon `postgres://`/`sslmode=require` URL normalization, created `HANDOFF.md` | `pytest -v` (14/14 passed). Live Render URL check pending user deployment. |
| 2026-12-23 | Antigravity (Gemini) | Set Render Blueprint region to `singapore` to match user's Neon region | `pytest -v` (14/14 passed), pushed to GitHub. |
| 2026-12-24 | Antigravity (Gemini) | Tested live Render URL end-to-end (health, eval hooks, chat, SSE, tools, chaos) and re-verified Upstash Redis | All live tests passed; `/health` confirmed `state_backend: "redis"` with `groq` + `gemini`. |
| 2026-12-24 | Antigravity (Gemini) | Re-tested live Render URL and built Step 4 (M5: `guardrails.py` PII redaction, `blocked_topics` 403, JSON-schema validation + 1 auto-repair retry for chat & stream, Groq `json_object` compat) | Live retest passed (`redis`, chat, chaos, stream); `pytest -v` (18/18 passed). Live M5 test pending Render deploy. |
| 2026-12-24 | Antigravity (Gemini) | Verified M5 live on Render (fake data only) and built Step 5 (M3: `budgets.py`, Redis/memory RPM sliding window, INR & token budgets, exact provider usage incl. streaming `x_groq.usage`, `GET /api/usage`, `db_backend` on `/health`) | Live M5 passed; `pytest -v` (21/21 passed). Live M3 test pending Render deploy. |
| 2026-12-24 | Antigravity (Gemini) | Verified M3 live on Render (`postgres` + `redis`, 429s, exact 117 tokens on chat & stream) and built Step 6 (M7: `traces.py` Redis Streams worker, `Trace` table, `/` home page, Basic Auth `/dashboard` & `/api/metrics`) | Live M3 passed; `pytest -v` (24/24 passed). Live M7 test pending Render deploy + `DASHBOARD_PASSWORD`. |
| 2026-12-24 | Antigravity (Gemini) | Checked live M7 auth & sent 4 traces (`M7-Live-Check`), built Step 7 (M6: `prompts_evals.py`, `Prompt`/`PromptVersion`/`EvalDataset`/`EvalRun` tables, background v1 vs v2 eval runner, zero-deploy promote) | Live `redis_streams` & `401` auth passed; `pytest -v` (27/27 passed). Live M6 test pending Render deploy. |
| 2026-12-24 | Copilot SDK | Built M8 refund-resolution agent with gateway-backed `lookup_order`/`issue_refund` tools, guarded mock orders, `/refund-agent` page, and M7 dashboard traces | `pytest -v` (28/28 passed), including tool authorization, ineligible refund denial, and dashboard traces. Live deployment not verified. |
| 2026-12-24 | Copilot SDK | Verified live M6 prompt versioning, 2-model eval, and v2 promotion; attempted live M8 sample-order flow | M6 passed (4 comparisons, 0 provider errors); M8 page returned 200 but agent endpoint returned 500 twice. |
| 2026-12-24 | Copilot SDK | Reproduced M8 tool flows locally with real Groq/Gemini providers and hardened the agent | Direct two-turn tool handoffs passed; Gemini thought signatures were preserved. Unexpected M8 failures now return 502 instead of 500, and concurrent duplicate refunds are blocked. |
| 2026-12-24 | Copilot SDK | Verified M8 live after session and duplicate-refund fixes | Live `TMT-1001` and `TMT-1002` both returned 200; repeated `TMT-1001` made no second refund action. |
| 2026-12-25 | Copilot SDK | Built and deployed M4 semantic cache with Gemini embeddings, team isolation, threshold/TTL, PII-redaction ordering, and trace-backed dashboard hit rate | Full suite (31 tests) passed; live identical Gemini requests returned `MISS` then `HIT` (200 each), and authenticated dashboard metrics showed the hit trace. |
| 2026-12-25 | Copilot SDK | Audited live M1–M8 OpenAPI routes, auth gates, docs, and tracked Git history for secrets | All 23 live OpenAPI path/method pairs are documented; chat, SSE, chaos fallback, synthetic PII redaction, blocked-topic 403, budget 429, and auth probes passed. Secret-pattern scan found no matches in tracked files/history and no `.env` file in history. |
| 2026-12-25 | Copilot SDK | Ran G2's local 50-stream mock benchmark; reran M6 with five cases and M8 with an ineligible order | 50/50 streams completed with zero provider calls; overhead p95 was 1,880.74–3,254.43 ms (50 ms target missed; pool/test limits documented above). M6 completed 4 comparisons/20 provider calls with zero errors and promoted v2. M8 `TMT-1002` returned 200 with no refund. |
| 2026-12-25 | Copilot SDK | Added optional `DASHBOARD_VIEW_PASSWORD` with access restricted to `/dashboard` and `/api/metrics`; retained full `DASHBOARD_PASSWORD` control-plane access | Focused auth tests and complete backend suite passed (32 tests); no credentials added to repository. |
| 2026-12-25 | Copilot SDK | Documented the view-only login using the configured environment variable, without publishing its value | Live check failed least-privilege expectation: `/dashboard` returned 200 but prompt creation returned 201, not 403. Deployment access configuration needs correction; no live pass claimed.
| 2026-12-25 | Copilot SDK | Fixed the view-only login and blocked public pages | 32 tests passed (commit 4e4f300); live dashboard and public pages returned 200, protected writes 403. |
| 2026-12-23 to 2026-12-25 | Claude, ChatGPT | Understanding the brief, planning steps, setup help and troubleshooting | Followed and checked manually by me. |
