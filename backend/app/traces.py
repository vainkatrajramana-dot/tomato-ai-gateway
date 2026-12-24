from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Trace

logger = logging.getLogger("tomato.traces")

TRACE_STREAM = "tomato:traces"
TRACE_GROUP = "trace-writers"


def percentile(values: List[float], p: float) -> float:
    """Compute linear-interpolated percentile (0-100) for a list of floats."""
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(s[int(k)], 2)
    return round(s[f] * (c - k) + s[c] * (k - f), 2)


class TracePipeline:
    """Async trace pipeline: Gateway -> Redis Streams -> Postgres (never blocks requests).

    Falls back to a bounded in-memory asyncio.Queue when REDIS_URL=memory://.
    """

    def __init__(self) -> None:
        self._settings = get_settings()
        self._redis = None
        self._mem_queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=10000)
        self._initialized = False
        self._worker_task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    async def init(self) -> None:
        if self._initialized:
            return
        if self._settings.uses_redis:
            try:
                import redis.asyncio as aioredis

                self._redis = aioredis.from_url(
                    self._settings.redis_url, decode_responses=True
                )
                await self._redis.ping()
                try:
                    await self._redis.xgroup_create(
                        TRACE_STREAM, TRACE_GROUP, id="0", mkstream=True
                    )
                except Exception:
                    pass  # Consumer group already exists
                logger.info("TracePipeline connected to Redis Streams")
            except Exception as exc:
                logger.warning("Redis Streams unavailable (%s); using in-memory queue", exc)
                self._redis = None
        self._initialized = True

    @property
    def backend(self) -> str:
        return "redis_streams" if self._redis is not None else "in_memory"

    async def publish(self, trace_data: Dict[str, Any]) -> bool:
        """Non-blocking publish onto Redis Streams (or in-memory queue)."""
        if self._redis is not None:
            try:
                await self._redis.xadd(
                    TRACE_STREAM,
                    {"data": json.dumps(trace_data, default=str)},
                    maxlen=50000,
                    approximate=True,
                )
                return True
            except Exception as exc:
                logger.warning("Redis XADD failed (%s); using mem fallback", exc)
        try:
            self._mem_queue.put_nowait(trace_data)
            return True
        except asyncio.QueueFull:
            logger.warning("Trace queue full; dropping trace")
            return False

    def publish_background(self, trace_data: Dict[str, Any]) -> None:
        """Fire-and-forget wrapper so the Gateway hot path never waits on queue I/O."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.publish(trace_data))
        except RuntimeError:
            pass

    async def consume_batch(
        self, consumer: str = "worker-1", count: int = 50, block_ms: int = 400
    ) -> List[Tuple[str, Dict[str, Any]]]:
        if self._redis is not None:
            try:
                resp = await self._redis.xreadgroup(
                    TRACE_GROUP,
                    consumer,
                    {TRACE_STREAM: ">"},
                    count=count,
                    block=block_ms,
                )
                items: List[Tuple[str, Dict[str, Any]]] = []
                for _stream, messages in resp or []:
                    for msg_id, fields in messages:
                        items.append((msg_id, json.loads(fields.get("data", "{}"))))
                return items
            except Exception as exc:
                logger.warning("Redis XREADGROUP error: %s", exc)
                await asyncio.sleep(0.5)
                return []

        items = []
        try:
            first = await asyncio.wait_for(
                self._mem_queue.get(), timeout=block_ms / 1000.0
            )
            items.append(("mem", first))
            while len(items) < count:
                try:
                    items.append(("mem", self._mem_queue.get_nowait()))
                except asyncio.QueueEmpty:
                    break
        except asyncio.TimeoutError:
            pass
        return items

    async def ack_batch(self, msg_ids: List[str]) -> None:
        if self._redis is not None:
            real_ids = [m for m in msg_ids if m != "mem"]
            if real_ids:
                try:
                    await self._redis.xack(TRACE_STREAM, TRACE_GROUP, *real_ids)
                except Exception:
                    pass

    async def flush_once(self, session_factory: Callable[[], AsyncSession]) -> int:
        """Consume one batch and insert into Postgres/SQLite. Returns inserted count."""
        batch = await self.consume_batch(block_ms=200)
        if not batch:
            return 0
        msg_ids = [mid for mid, _ in batch]
        rows = [
            Trace(
                request_id=str(d.get("request_id", ""))[:64],
                team_id=str(d.get("team_id", ""))[:36],
                team_name=str(d.get("team_name", "unknown"))[:120],
                route_policy=str(d.get("route_policy", "cheapest"))[:32],
                requested_model=str(d.get("requested_model", "auto"))[:100],
                resolved_provider=str(d.get("resolved_provider", ""))[:32],
                resolved_model=str(d.get("resolved_model", ""))[:100],
                prompt_tokens=int(d.get("prompt_tokens") or 0),
                completion_tokens=int(d.get("completion_tokens") or 0),
                total_tokens=int(d.get("total_tokens") or 0),
                cost_inr=float(d.get("cost_inr") or 0.0),
                latency_ms=float(d.get("latency_ms") or 0.0),
                cache_hit=bool(d.get("cache_hit", False)),
                fallback_used=bool(d.get("fallback_used", False)),
                chaos_triggered=bool(d.get("chaos_triggered", False)),
                schema_repaired=bool(d.get("schema_repaired", False)),
                pii_redacted_count=int(d.get("pii_redacted_count") or 0),
                blocked_topic=str(d.get("blocked_topic") or "")[:120],
                is_stream=bool(d.get("is_stream", False)),
                status_code=int(d.get("status_code") or 200),
                error_type=str(d.get("error_type") or "")[:64],
                sanitized_prompt_preview=str(d.get("sanitized_prompt_preview") or "")[:200],
                created_at=(
                    dt.datetime.fromisoformat(d["created_at"])
                    if isinstance(d.get("created_at"), str)
                    else dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
                ),
            )
            for _, d in batch
        ]
        try:
            async with session_factory() as db:
                db.add_all(rows)
                await db.commit()
            await self.ack_batch(msg_ids)
            return len(rows)
        except Exception as exc:
            logger.warning("Failed to persist trace batch (%d items): %s", len(rows), exc)
            return 0

    def start_worker(self, session_factory: Callable[[], AsyncSession]) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stop_event = asyncio.Event()

        async def _loop() -> None:
            while self._stop_event and not self._stop_event.is_set():
                await self.flush_once(session_factory)

        self._worker_task = asyncio.create_task(_loop())

    async def stop_worker(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None


async def compute_dashboard_metrics(
    db: AsyncSession, limit: int = 500
) -> Dict[str, Any]:
    """Aggregate p50/p95 latency, error rate, spend by team, and recent traces."""
    rows = (
        await db.execute(select(Trace).order_by(desc(Trace.created_at)).limit(limit))
    ).scalars().all()

    total = len(rows)
    latencies = [r.latency_ms for r in rows if r.latency_ms >= 0]
    errors = sum(1 for r in rows if r.status_code >= 400)
    cache_hits = sum(1 for r in rows if r.cache_hit)
    fallbacks = sum(1 for r in rows if r.fallback_used)
    total_tokens = sum(r.total_tokens for r in rows)
    total_spend_inr = round(sum(r.cost_inr for r in rows), 6)

    by_team: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"team": "", "requests": 0, "tokens": 0, "spend_inr": 0.0, "errors": 0}
    )
    for r in rows:
        entry = by_team[r.team_id]
        entry["team"] = r.team_name
        entry["requests"] += 1
        entry["tokens"] += r.total_tokens
        entry["spend_inr"] += r.cost_inr
        if r.status_code >= 400:
            entry["errors"] += 1

    spend_by_team = sorted(
        [
            {
                **v,
                "spend_inr": round(v["spend_inr"], 6),
            }
            for v in by_team.values()
        ],
        key=lambda x: x["spend_inr"],
        reverse=True,
    )

    recent_traces = [
        {
            "request_id": r.request_id,
            "team": r.team_name,
            "route_policy": r.route_policy,
            "provider": r.resolved_provider,
            "model": r.resolved_model,
            "tokens": r.total_tokens,
            "cost_inr": round(r.cost_inr, 6),
            "latency_ms": round(r.latency_ms, 1),
            "cache_hit": r.cache_hit,
            "fallback_used": r.fallback_used,
            "chaos_triggered": r.chaos_triggered,
            "pii_redacted": r.pii_redacted_count,
            "status_code": r.status_code,
            "error_type": r.error_type,
            "created_at": r.created_at.isoformat() if r.created_at else "",
        }
        for r in rows[:50]
    ]

    return {
        "total_requests": total,
        "p50_latency_ms": percentile(latencies, 50),
        "p95_latency_ms": percentile(latencies, 95),
        "error_rate": round((errors / total) * 100.0, 2) if total else 0.0,
        "error_count": errors,
        "cache_hit_rate": round((cache_hits / total) * 100.0, 2) if total else 0.0,
        "fallback_rate": round((fallbacks / total) * 100.0, 2) if total else 0.0,
        "total_tokens": total_tokens,
        "total_spend_inr": total_spend_inr,
        "spend_by_team": spend_by_team,
        "recent_traces": recent_traces,
    }


_trace_pipeline: Optional[TracePipeline] = None


def get_trace_pipeline() -> TracePipeline:
    global _trace_pipeline
    if _trace_pipeline is None:
        _trace_pipeline = TracePipeline()
    return _trace_pipeline


def reset_trace_pipeline() -> None:
    global _trace_pipeline
    _trace_pipeline = None
