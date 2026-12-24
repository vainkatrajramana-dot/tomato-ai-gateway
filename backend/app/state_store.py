from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, Optional, Tuple

from app.config import get_settings

logger = logging.getLogger(__name__)


class StateStore:
    """Stores per-provider circuit breaker state and rolling EWMA latency.

    Production (with REDIS_URL): Redis, so all gateway replicas share one breaker state.
    Local dev (REDIS_URL=memory://): clean in-memory fallback.
    """

    def __init__(self) -> None:
        self._settings = get_settings()
        self._redis = None
        self._cb_state: Dict[str, Dict[str, Any]] = {}
        self._cb_failures: Dict[str, Deque[float]] = defaultdict(deque)
        self._ewma_latency: Dict[str, float] = {}
        self._rpm_windows: Dict[str, Deque[float]] = defaultdict(deque)
        self._initialized = False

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
                logger.info("StateStore connected to Redis")
            except Exception as exc:
                logger.warning("Redis unavailable (%s); falling back to in-memory state", exc)
                self._redis = None
        self._initialized = True

    @property
    def backend(self) -> str:
        return "redis" if self._redis is not None else "in_memory"

    def _ensure_cb(self, provider: str) -> Dict[str, Any]:
        if provider not in self._cb_state:
            self._cb_state[provider] = {
                "state": "CLOSED",
                "opened_at": 0.0,
                "half_open_probes": 0,
                "half_open_successes": 0,
                "last_error": "",
            }
        return self._cb_state[provider]

    async def cb_allow(self, provider: str) -> Tuple[bool, str]:
        """Ask the circuit breaker if a request may try `provider`.

        State transitions:
          CLOSED    -> allow requests normally
          OPEN      -> skip fast until cooldown_sec passes, then move to HALF_OPEN
          HALF_OPEN -> allow up to half_open_probes test requests
        """
        now = time.time()
        cooldown = self._settings.circuit_breaker_cooldown_sec
        max_probes = self._settings.circuit_breaker_half_open_probes

        if self._redis is not None:
            try:
                rkey = f"tomato:cb:{provider}"
                data = await self._redis.hgetall(rkey)
                state = data.get("state", "CLOSED")
                opened_at = float(data.get("opened_at", "0") or 0)
                probes = int(data.get("half_open_probes", "0") or 0)

                if state == "CLOSED":
                    return True, "CLOSED"
                if state == "OPEN":
                    if now - opened_at >= cooldown:
                        await self._redis.hset(
                            rkey,
                            mapping={
                                "state": "HALF_OPEN",
                                "half_open_probes": "1",
                                "half_open_successes": "0",
                            },
                        )
                        return True, "HALF_OPEN"
                    return False, "OPEN"
                if state == "HALF_OPEN":
                    if probes < max_probes:
                        await self._redis.hincrby(rkey, "half_open_probes", 1)
                        return True, "HALF_OPEN"
                    return False, "HALF_OPEN"
            except Exception as exc:
                logger.warning("Redis cb_allow error (%s); using memory", exc)

        cb = self._ensure_cb(provider)
        if cb["state"] == "CLOSED":
            return True, "CLOSED"
        if cb["state"] == "OPEN":
            if now - cb["opened_at"] >= cooldown:
                cb["state"] = "HALF_OPEN"
                cb["half_open_probes"] = 1
                cb["half_open_successes"] = 0
                return True, "HALF_OPEN"
            return False, "OPEN"
        if cb["state"] == "HALF_OPEN":
            if cb["half_open_probes"] < max_probes:
                cb["half_open_probes"] += 1
                return True, "HALF_OPEN"
            return False, "HALF_OPEN"
        return True, "CLOSED"

    async def cb_record_success(self, provider: str) -> None:
        """A succeeded probe in HALF_OPEN moves the breaker back to CLOSED."""
        max_probes = self._settings.circuit_breaker_half_open_probes

        if self._redis is not None:
            try:
                rkey = f"tomato:cb:{provider}"
                state = await self._redis.hget(rkey, "state") or "CLOSED"
                if state == "HALF_OPEN":
                    succ = await self._redis.hincrby(rkey, "half_open_successes", 1)
                    if succ >= max_probes:
                        await self._redis.hset(
                            rkey,
                            mapping={
                                "state": "CLOSED",
                                "opened_at": "0",
                                "half_open_probes": "0",
                                "half_open_successes": "0",
                                "last_error": "",
                            },
                        )
                        await self._redis.delete(f"tomato:cb_fail:{provider}")
                return
            except Exception:
                pass

        cb = self._ensure_cb(provider)
        if cb["state"] == "HALF_OPEN":
            cb["half_open_successes"] += 1
            if cb["half_open_successes"] >= max_probes:
                cb["state"] = "CLOSED"
                cb["opened_at"] = 0.0
                cb["half_open_probes"] = 0
                cb["half_open_successes"] = 0
                cb["last_error"] = ""
                self._cb_failures[provider].clear()

    async def cb_record_failure(self, provider: str, reason: str = "") -> str:
        """Record a real provider failure (never chaos-forced). Returns new state."""
        now = time.time()
        window = self._settings.circuit_breaker_window_sec
        threshold = self._settings.circuit_breaker_failure_threshold

        if self._redis is not None:
            try:
                fkey = f"tomato:cb_fail:{provider}"
                rkey = f"tomato:cb:{provider}"
                pipe = self._redis.pipeline()
                pipe.zadd(fkey, {f"{now}:{time.monotonic_ns()}": now})
                pipe.zremrangebyscore(fkey, "-inf", now - window)
                pipe.zcard(fkey)
                pipe.expire(fkey, window + 10)
                _, _, fail_count, _ = await pipe.execute()
                state = await self._redis.hget(rkey, "state") or "CLOSED"
                if state == "HALF_OPEN" or fail_count >= threshold:
                    await self._redis.hset(
                        rkey,
                        mapping={
                            "state": "OPEN",
                            "opened_at": str(now),
                            "half_open_probes": "0",
                            "half_open_successes": "0",
                            "last_error": reason[:200],
                        },
                    )
                    return "OPEN"
                await self._redis.hset(rkey, "last_error", reason[:200])
                return state
            except Exception:
                pass

        cb = self._ensure_cb(provider)
        dq = self._cb_failures[provider]
        dq.append(now)
        while dq and dq[0] < now - window:
            dq.popleft()
        cb["last_error"] = reason[:200]
        if cb["state"] == "HALF_OPEN" or len(dq) >= threshold:
            cb["state"] = "OPEN"
            cb["opened_at"] = now
            cb["half_open_probes"] = 0
            cb["half_open_successes"] = 0
            return "OPEN"
        return cb["state"]

    async def cb_status(self, provider: str) -> Dict[str, Any]:
        now = time.time()
        window = self._settings.circuit_breaker_window_sec
        cooldown = self._settings.circuit_breaker_cooldown_sec

        if self._redis is not None:
            try:
                rkey = f"tomato:cb:{provider}"
                fkey = f"tomato:cb_fail:{provider}"
                data = await self._redis.hgetall(rkey)
                await self._redis.zremrangebyscore(fkey, "-inf", now - window)
                fails = await self._redis.zcard(fkey)
                state = data.get("state", "CLOSED")
                opened_at = float(data.get("opened_at", "0") or 0)
                remaining = max(0, int(cooldown - (now - opened_at))) if state == "OPEN" else 0
                return {
                    "provider": provider,
                    "state": state,
                    "recent_failures": int(fails),
                    "cooldown_remaining_sec": remaining,
                    "last_error": data.get("last_error", ""),
                    "ewma_latency_ms": round(await self.get_latency(provider), 1),
                }
            except Exception:
                pass

        cb = self._ensure_cb(provider)
        dq = self._cb_failures[provider]
        while dq and dq[0] < now - window:
            dq.popleft()
        remaining = max(0, int(cooldown - (now - cb["opened_at"]))) if cb["state"] == "OPEN" else 0
        return {
            "provider": provider,
            "state": cb["state"],
            "recent_failures": len(dq),
            "cooldown_remaining_sec": remaining,
            "last_error": cb["last_error"],
            "ewma_latency_ms": round(self._ewma_latency.get(provider, 0.0), 1),
        }

    async def record_latency(self, provider: str, latency_ms: float, alpha: float = 0.25) -> None:
        """Rolling EWMA latency used by the 'fastest' routing policy."""
        prev = self._ewma_latency.get(provider)
        updated = latency_ms if prev is None else (alpha * latency_ms + (1 - alpha) * prev)
        self._ewma_latency[provider] = updated
        if self._redis is not None:
            try:
                await self._redis.set(f"tomato:ewma:{provider}", f"{updated:.2f}")
            except Exception:
                pass

    async def get_latency(self, provider: str, default: float = 500.0) -> float:
        if self._redis is not None:
            try:
                val = await self._redis.get(f"tomato:ewma:{provider}")
                if val is not None:
                    return float(val)
            except Exception:
                pass
        return self._ewma_latency.get(provider, default)

    # ------------------------------------------------------------------
    # Per-key RPM Sliding Window (M3)
    # ------------------------------------------------------------------
    async def check_and_increment_rpm(
        self, key_id: str, limit: int, window_sec: int = 60
    ) -> Tuple[bool, int, int]:
        """Return (allowed, current_count, retry_after_sec)."""
        if limit <= 0:
            return False, 0, window_sec
        now = time.time()
        cutoff = now - window_sec

        if self._redis is not None:
            try:
                rkey = f"tomato:rpm:{key_id}"
                pipe = self._redis.pipeline()
                pipe.zremrangebyscore(rkey, "-inf", cutoff)
                pipe.zcard(rkey)
                _, count = await pipe.execute()
                if int(count) >= limit:
                    oldest = await self._redis.zrange(rkey, 0, 0, withscores=True)
                    retry = (
                        max(1, int(window_sec - (now - oldest[0][1])))
                        if oldest
                        else window_sec
                    )
                    return False, int(count), retry
                pipe = self._redis.pipeline()
                pipe.zadd(rkey, {f"{now}:{time.monotonic_ns()}": now})
                pipe.expire(rkey, window_sec + 5)
                await pipe.execute()
                return True, int(count) + 1, 0
            except Exception as exc:
                logger.warning("Redis RPM error (%s); using memory fallback", exc)

        dq = self._rpm_windows[key_id]
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            retry = max(1, int(window_sec - (now - dq[0])))
            return False, len(dq), retry
        dq.append(now)
        return True, len(dq), 0

    def reset_all(self) -> None:
        """Helper for unit tests."""
        self._cb_state.clear()
        self._cb_failures.clear()
        self._ewma_latency.clear()
        self._rpm_windows.clear()


_state_store: Optional[StateStore] = None


def get_state_store() -> StateStore:
    global _state_store
    if _state_store is None:
        _state_store = StateStore()
    return _state_store


def reset_state_store() -> None:
    global _state_store
    _state_store = None
