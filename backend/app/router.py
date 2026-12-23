from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple

from app.config import get_settings
from app.providers.base import ProviderError, ProviderResult, StreamChunk
from app.providers.registry import get_provider_registry
from app.state_store import get_state_store


def parse_chaos_header(header_val: Optional[str]) -> Set[str]:
    """Parse `X-Tomato-Chaos: fail-provider=<name>` (supports comma-separated directives)."""
    failed: Set[str] = set()
    if not header_val:
        return failed
    for part in header_val.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip().lower() == "fail-provider" and v.strip():
            failed.add(v.strip().lower())
    return failed


@dataclass
class RouteOutcome:
    result: ProviderResult
    fallback_used: bool
    fallback_chain: List[str] = field(default_factory=list)
    chaos_triggered: bool = False


async def route_chat_completion(
    payload: Dict[str, Any],
    requested_model: str,
    policy: str,
    chaos_header: Optional[str] = None,
) -> RouteOutcome:
    """Run non-streaming chat completion with policy routing, retries, circuit breaker & chaos fallback."""
    settings = get_settings()
    registry = get_provider_registry()
    state = get_state_store()

    chaos_providers = parse_chaos_header(chaos_header)
    chaos_triggered = False
    ewma = {p: await state.get_latency(p) for p in registry.configured_providers()}
    candidates = registry.rank_candidates(requested_model, policy, ewma)

    if not candidates:
        raise ProviderError("gateway", "No LLM providers configured.", 503, retryable=False)

    chain: List[str] = []
    last_error: Optional[ProviderError] = None
    attempt_idx = 0

    for spec in candidates:
        adapter = registry.get_adapter(spec.provider)
        if adapter is None:
            continue

        # Chaos header forces failure for THIS request only without opening the global breaker
        if spec.provider.lower() in chaos_providers:
            chaos_triggered = True
            chain.append(f"{spec.provider}:{spec.model}(chaos_fail)")
            last_error = ProviderError(
                spec.provider,
                f"Chaos header forced failure for provider '{spec.provider}'",
                503,
                retryable=True,
                error_type="chaos_forced",
            )
            attempt_idx += 1
            continue

        allowed, cb_state = await state.cb_allow(spec.provider)
        if not allowed:
            chain.append(f"{spec.provider}:{spec.model}(cb_{cb_state.lower()})")
            last_error = ProviderError(
                spec.provider,
                f"Circuit breaker {cb_state} for provider '{spec.provider}'",
                503,
                retryable=True,
                error_type="circuit_open",
            )
            attempt_idx += 1
            continue

        for retry in range(settings.max_retries_per_provider + 1):
            try:
                t0 = time.perf_counter()
                result = await adapter.chat_completion(
                    payload, spec.model, timeout_sec=settings.request_timeout_sec
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                result.latency_ms = elapsed_ms
                await state.cb_record_success(spec.provider)
                await state.record_latency(spec.provider, elapsed_ms)
                chain.append(f"{spec.provider}:{spec.model}(ok)")
                return RouteOutcome(
                    result=result,
                    fallback_used=attempt_idx > 0 or retry > 0,
                    fallback_chain=chain,
                    chaos_triggered=chaos_triggered,
                )
            except ProviderError as exc:
                last_error = exc
                chain.append(f"{spec.provider}:{spec.model}({exc.error_type})")
                if not exc.retryable:
                    raise exc
                await state.cb_record_failure(spec.provider, exc.message)
                if retry < settings.max_retries_per_provider:
                    backoff = (0.15 * (2**retry)) + random.uniform(0.0, 0.08)
                    await asyncio.sleep(backoff)
        attempt_idx += 1

    if last_error is not None:
        raise last_error
    raise ProviderError("gateway", "All providers failed.", 503, retryable=False)


async def open_routed_stream(
    payload: Dict[str, Any],
    requested_model: str,
    policy: str,
    chaos_header: Optional[str] = None,
) -> Tuple[str, str, AsyncIterator[StreamChunk], StreamChunk, bool, List[str], bool]:
    """Open a streaming chat completion with fallback BEFORE the first byte is sent to client.

    Returns: (provider, model, iterator, first_chunk, fallback_used, chain, chaos_triggered)
    """
    settings = get_settings()
    registry = get_provider_registry()
    state = get_state_store()

    chaos_providers = parse_chaos_header(chaos_header)
    chaos_triggered = False
    ewma = {p: await state.get_latency(p) for p in registry.configured_providers()}
    candidates = registry.rank_candidates(requested_model, policy, ewma)

    if not candidates:
        raise ProviderError("gateway", "No LLM providers configured.", 503, retryable=False)

    chain: List[str] = []
    last_error: Optional[ProviderError] = None
    attempt_idx = 0

    for spec in candidates:
        adapter = registry.get_adapter(spec.provider)
        if adapter is None:
            continue

        if spec.provider.lower() in chaos_providers:
            chaos_triggered = True
            chain.append(f"{spec.provider}:{spec.model}(chaos_fail)")
            last_error = ProviderError(
                spec.provider,
                f"Chaos header forced failure for provider '{spec.provider}'",
                503,
                retryable=True,
                error_type="chaos_forced",
            )
            attempt_idx += 1
            continue

        allowed, cb_state = await state.cb_allow(spec.provider)
        if not allowed:
            chain.append(f"{spec.provider}:{spec.model}(cb_{cb_state.lower()})")
            last_error = ProviderError(
                spec.provider,
                f"Circuit breaker {cb_state} for provider '{spec.provider}'",
                503,
                retryable=True,
                error_type="circuit_open",
            )
            attempt_idx += 1
            continue

        for retry in range(settings.max_retries_per_provider + 1):
            try:
                t0 = time.perf_counter()
                it = adapter.stream_chat_completion(
                    payload, spec.model, timeout_sec=settings.request_timeout_sec
                ).__aiter__()
                first_chunk = await it.__anext__()
                ttfb_ms = (time.perf_counter() - t0) * 1000.0
                await state.cb_record_success(spec.provider)
                await state.record_latency(spec.provider, ttfb_ms)
                chain.append(f"{spec.provider}:{spec.model}(ok)")
                return (
                    spec.provider,
                    spec.model,
                    it,
                    first_chunk,
                    attempt_idx > 0 or retry > 0,
                    chain,
                    chaos_triggered,
                )
            except StopAsyncIteration:
                chain.append(f"{spec.provider}:{spec.model}(empty_stream)")
                last_error = ProviderError(
                    spec.provider, "Provider returned empty stream", 502, retryable=True
                )
                await state.cb_record_failure(spec.provider, "empty stream")
            except ProviderError as exc:
                last_error = exc
                chain.append(f"{spec.provider}:{spec.model}({exc.error_type})")
                if not exc.retryable:
                    raise exc
                await state.cb_record_failure(spec.provider, exc.message)
                if retry < settings.max_retries_per_provider:
                    backoff = (0.15 * (2**retry)) + random.uniform(0.0, 0.08)
                    await asyncio.sleep(backoff)
        attempt_idx += 1

    if last_error is not None:
        raise last_error
    raise ProviderError("gateway", "All streaming providers failed.", 503, retryable=False)
