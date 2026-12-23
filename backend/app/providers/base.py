from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional


class ProviderError(Exception):
    """Normalized exception raised by LLM provider adapters."""

    def __init__(
        self,
        provider: str,
        message: str,
        status_code: int = 502,
        retryable: bool = True,
        error_type: str = "provider_error",
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.error_type = error_type


@dataclass
class ModelSpec:
    provider: str
    model: str
    input_usd_per_1m: float
    output_usd_per_1m: float
    speed_rank: int  # 1 = fastest
    quality_rank: int  # 1 = highest quality
    supports_tools: bool = True

    def cost_inr(self, prompt_tokens: int, completion_tokens: int, usd_to_inr: float) -> float:
        usd = (
            (prompt_tokens / 1_000_000.0) * self.input_usd_per_1m
            + (completion_tokens / 1_000_000.0) * self.output_usd_per_1m
        )
        return round(usd * usd_to_inr, 6)

    @property
    def avg_usd_per_1m(self) -> float:
        return (self.input_usd_per_1m + self.output_usd_per_1m) / 2.0


@dataclass
class StreamChunk:
    """Normalized SSE chunk wrapper yielding OpenAI-compatible payload + optional usage."""

    data: Dict[str, Any]
    prompt_tokens: int = 0
    completion_tokens: int = 0
    text_delta: str = ""
    raw_line: str = ""


@dataclass
class ProviderResult:
    provider: str
    model: str
    response_json: Dict[str, Any]
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)


class ProviderAdapter(ABC):
    name: str

    @abstractmethod
    def is_configured(self) -> bool:
        ...

    @abstractmethod
    async def chat_completion(
        self, payload: Dict[str, Any], model: str, timeout_sec: float
    ) -> ProviderResult:
        ...

    @abstractmethod
    def stream_chat_completion(
        self, payload: Dict[str, Any], model: str, timeout_sec: float
    ) -> AsyncIterator[StreamChunk]:
        ...
