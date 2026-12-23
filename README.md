# tomato-ai-gateway

AI gateway for Tomato with routing, fallback, budgets and tracing.

OpenAI-compatible internal LLM gateway built step-by-step for **AI Engineer · Scale (Round 2)**.

> **Live Link:** _Pending — Step 3 (Deployment)_
> **Test Logins:** _Pending — Admin UI not built yet_

---

## Feature Status (Honest Tracker)

| ID | Requirement | Status | Notes |
| :--- | :--- | :--- | :--- |
| **M1** | Gateway: `/v1/chat/completions`, SSE streaming, tool calls, 2+ real providers, per-team API keys | Verified live (with 1 note) | Groq (`openai/gpt-oss-20b`, `openai/gpt-oss-120b`) and Gemini (`gemini-3.5-flash-lite`) passed live chat, SSE streaming, and tool calls. `gemini-3.8-flash` returned upstream 504/503 ("high demand") during test — fallback comes in Step 2 (M2). |
| **M2** | Routing policies (`cheapest`, `fastest`, `best_quality`), fallback, retries, circuit breaker, chaos header, test hooks | ⏳ Next | Step 2 |
| **Deploy** | Live free-tier deployment (Render + Neon/Supabase Postgres + Upstash Redis) | ⏳ Pending | Step 3 |
| **M5** | Guardrails (PII redaction, blocked topics, JSON schema repair retry) | ⏳ Pending | Step 4 |
| **M3** | Budgets & rate limits (per-team ₹/tokens, per-key RPM, 429s) | ⏳ Pending | Step 5 |
| **M7** | Observability (async trace pipeline + dashboard) | ⏳ Pending | Step 6 |
| **M6** | Prompt registry & evals (v1 vs v2 across 2 models, promote live) | ⏳ Pending | Step 7 |
| **M4** | Semantic cache (embeddings, threshold, TTL, team isolation) | ⏳ Pending | Step 8 |
| **M8** | Refund-resolution reference agent through gateway | ⏳ Pending | Step 9 |
| **G1–G3** | Admin UI, 50-stream load test, shadow traffic | ⏳ Pending | After M8 |
| **Bonus** | MCP server, Hindi PII, A/B routing | ⏳ Pending | After M8 |

---

## Exact Required Endpoints & Headers

- `POST /v1/chat/completions` — OpenAI-compatible API (`Authorization: Bearer <key>`, `stream: true`, `tools`)
- `GET /v1/models` — list configured models (`Authorization: Bearer <key>`)
- `GET /health` — health check and configured provider names (never returns secrets)
- `X-Tomato-Chaos: fail-provider=<name>` — _(coming in Step 2)_
- `POST /api/eval/team` — _(coming in Step 2)_
- `GET /api/eval/providers` — _(coming in Step 2)_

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

5. **Run automated tests:**
   ```powershell
   .\.venv\Scripts\pytest.exe -v
   ```

---

## AI Usage Log

| Date | Tool / Assistant | What it was used for | Verification |
| :--- | :--- | :--- | :--- |
| 2026-12-23 | Antigravity (Gemini) | Planned simple free-tier architecture and built Step 1 (M1 Gateway: FastAPI app, Groq & Gemini adapters, per-team API key auth, SSE streaming, tool calls, unit tests, docs) | `pytest -v` (6/6 passed with `httpx.MockTransport`). |
| 2026-12-23 | Antigravity (Gemini) | Updated models to `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `gemini-3.5-flash-lite`, `gemini-3.8-flash` and ran live Groq & Gemini tests | Live tests passed for chat, SSE stream, and tool calls on Groq + `gemini-3.5-flash-lite`; `gemini-3.8-flash` returned upstream 504/503 high demand. |
