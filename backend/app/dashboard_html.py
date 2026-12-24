from __future__ import annotations

from typing import Any, Dict, List


def render_home_html(providers: List[str], state_backend: str, db_backend: str, trace_backend: str) -> str:
    prov_badges = "".join(
        f'<span class="badge">{p}</span>' for p in (providers or ["none configured"])
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Tomato AI Gateway</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f1117; color: #e8ecf1; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 24px; }}
    .card {{ max-width: 680px; width: 100%; background: #171a23; border: 1px solid #262b3b; border-radius: 14px; padding: 36px; }}
    h1 {{ font-size: 28px; margin-bottom: 8px; color: #ff5b4a; }}
    p.sub {{ color: #9aa4b8; margin-bottom: 24px; line-height: 1.5; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 24px; }}
    .stat {{ background: #11141c; border: 1px solid #262b3b; border-radius: 10px; padding: 14px; }}
    .stat .label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: #7e889d; }}
    .stat .val {{ font-size: 15px; font-weight: 600; margin-top: 6px; }}
    .badge {{ display: inline-block; background: #1f2e28; color: #4ade80; border: 1px solid #2d4c3e; padding: 2px 8px; border-radius: 999px; font-size: 12px; margin-right: 6px; }}
    .links {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 20px; }}
    a.btn {{ text-decoration: none; padding: 10px 16px; border-radius: 8px; font-weight: 600; font-size: 14px; border: 1px solid #2e3447; color: #e8ecf1; background: #1d2230; }}
    a.btn.primary {{ background: #ff5b4a; border-color: #ff5b4a; color: #fff; }}
    .endpoints {{ margin-top: 24px; font-size: 13px; color: #9aa4b8; line-height: 1.8; background: #11141c; padding: 14px 16px; border-radius: 8px; border: 1px solid #262b3b; }}
    code {{ color: #7dd3fc; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Tomato AI Gateway</h1>
    <p class="sub">OpenAI-compatible LLM gateway with routing policies, circuit breaker failover, guardrails, token/&#8377; budgets, and async Redis Streams tracing.</p>
    <div class="grid">
      <div class="stat"><div class="label">Providers</div><div class="val">{prov_badges}</div></div>
      <div class="stat"><div class="label">Database</div><div class="val">{db_backend}</div></div>
      <div class="stat"><div class="label">State / Queue</div><div class="val">{state_backend} / {trace_backend}</div></div>
    </div>
    <div class="links">
      <a class="btn primary" href="/dashboard">Observability Dashboard</a>
      <a class="btn" href="/refund-agent">Refund Agent</a>
      <a class="btn" href="/health">Health JSON</a>
      <a class="btn" href="/docs">API Docs</a>
    </div>
    <div class="endpoints">
      <div><code>POST /v1/chat/completions</code> &mdash; OpenAI-compatible (SSE + tools + auto routing)</div>
      <div><code>GET  /api/providers/status</code> &mdash; Circuit breaker &amp; EWMA latency</div>
      <div><code>GET  /api/usage</code> &mdash; Team token &amp; INR spend (Bearer key)</div>
      <div><code>GET  /api/metrics</code> &mdash; p50/p95, error rate &amp; spend by team (Basic Auth)</div>
    </div>
  </div>
</body>
</html>"""


def render_dashboard_html(metrics: Dict[str, Any], providers: List[Dict[str, Any]], trace_backend: str) -> str:
    import html

    team_rows = "".join(
        f"""<tr>
          <td>{html.escape(t['team'])}</td>
          <td>{t['requests']}</td>
          <td>{t['tokens']:,}</td>
          <td>&#8377;{t['spend_inr']:.6f}</td>
          <td>{t['errors']}</td>
        </tr>"""
        for t in metrics.get("spend_by_team", [])
    ) or '<tr><td colspan="5" class="muted">No traces yet.</td></tr>'

    trace_rows = "".join(
        f"""<tr>
          <td>{html.escape(tr['created_at'][:19].replace('T', ' '))}</td>
          <td>{html.escape(tr['team'])}</td>
          <td>{html.escape(tr['route_policy'])}</td>
          <td>{html.escape(tr['provider'] or '-')}/{html.escape(tr['model'] or '-')}</td>
          <td>{tr['tokens']}</td>
          <td>&#8377;{tr['cost_inr']:.6f}</td>
          <td>{tr['latency_ms']} ms</td>
          <td>{'Yes' if tr['cache_hit'] else 'No'}</td>
          <td>{'Yes' if tr['fallback_used'] else 'No'}</td>
          <td class="{'err' if tr['status_code'] >= 400 else 'ok'}">{tr['status_code']}</td>
        </tr>"""
        for tr in metrics.get("recent_traces", [])
    ) or '<tr><td colspan="10" class="muted">No traces yet.</td></tr>'

    cb_badges = "".join(
        f'<span class="cb {p["state"].lower()}">{html.escape(p["provider"])}: {html.escape(p["state"])} ({p["ewma_latency_ms"]} ms)</span>'
        for p in providers
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Tomato AI Gateway &mdash; Dashboard</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f1117; color: #e8ecf1; padding: 24px; }}
    .wrap {{ max-width: 1200px; margin: 0 auto; }}
    header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 20px; }}
    h1 {{ font-size: 22px; color: #ff5b4a; }}
    .sub {{ font-size: 13px; color: #9aa4b8; }}
    .actions a, .actions button {{ text-decoration: none; cursor: pointer; background: #1d2230; color: #e8ecf1; border: 1px solid #2e3447; padding: 8px 14px; border-radius: 8px; font-size: 13px; margin-left: 8px; }}
    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-bottom: 20px; }}
    .kpi {{ background: #171a23; border: 1px solid #262b3b; border-radius: 10px; padding: 16px; }}
    .kpi .lbl {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: #7e889d; }}
    .kpi .val {{ font-size: 24px; font-weight: 700; margin-top: 6px; }}
    .cb-strip {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 20px; }}
    .cb {{ font-size: 12px; padding: 5px 10px; border-radius: 999px; border: 1px solid #2e3447; background: #171a23; }}
    .cb.closed {{ color: #4ade80; border-color: #2d4c3e; }}
    .cb.open {{ color: #f87171; border-color: #5c2a2a; }}
    .cb.half_open {{ color: #fbbf24; border-color: #5c4b23; }}
    section {{ background: #171a23; border: 1px solid #262b3b; border-radius: 10px; padding: 16px; margin-bottom: 20px; overflow-x: auto; }}
    h2 {{ font-size: 15px; margin-bottom: 12px; color: #cbd5e1; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #232836; white-space: nowrap; }}
    th {{ color: #7e889d; font-weight: 600; font-size: 11px; text-transform: uppercase; }}
    .ok {{ color: #4ade80; font-weight: 600; }}
    .err {{ color: #f87171; font-weight: 600; }}
    .muted {{ color: #7e889d; text-align: center; padding: 18px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>Tomato AI Observability Dashboard</h1>
        <div class="sub">Trace pipeline: <strong>{html.escape(trace_backend)}</strong> &middot; Last {metrics['total_requests']} traces (no PII or API keys stored)</div>
      </div>
      <div class="actions">
        <a href="/">Home</a>
        <a href="/api/metrics">JSON API</a>
        <button onclick="location.reload()">Refresh</button>
      </div>
    </header>
    <div class="cb-strip">{cb_badges}</div>
    <div class="kpis">
      <div class="kpi"><div class="lbl">Requests</div><div class="val">{metrics['total_requests']}</div></div>
      <div class="kpi"><div class="lbl">p50 Latency</div><div class="val">{metrics['p50_latency_ms']} ms</div></div>
      <div class="kpi"><div class="lbl">p95 Latency</div><div class="val">{metrics['p95_latency_ms']} ms</div></div>
      <div class="kpi"><div class="lbl">Error Rate</div><div class="val">{metrics['error_rate']}%</div></div>
      <div class="kpi"><div class="lbl">Total Spend</div><div class="val">&#8377;{metrics['total_spend_inr']:.4f}</div></div>
      <div class="kpi"><div class="lbl">Cache Hit Rate</div><div class="val">{metrics['cache_hit_rate']}%</div></div>
    </div>
    <section>
      <h2>Spend by Team</h2>
      <table>
        <thead><tr><th>Team</th><th>Requests</th><th>Tokens</th><th>Spend (&#8377;)</th><th>Errors</th></tr></thead>
        <tbody>{team_rows}</tbody>
      </table>
    </section>
    <section>
      <h2>Recent Traces (newest 50)</h2>
      <table>
        <thead><tr><th>Time (UTC)</th><th>Team</th><th>Route</th><th>Provider / Model</th><th>Tokens</th><th>Cost</th><th>Latency</th><th>Cache</th><th>Fallback</th><th>Status</th></tr></thead>
        <tbody>{trace_rows}</tbody>
      </table>
    </section>
  </div>
</body>
</html>"""
