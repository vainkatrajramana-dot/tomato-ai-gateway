from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator, Dict, Optional

import httpx

from app.config import get_settings
from app.providers.base import ProviderAdapter, ProviderError, ProviderResult, StreamChunk


class OpenAICompatProvider(ProviderAdapter):
    """Async adapter for any OpenAI-compatible Chat Completions API (Groq, Gemini)."""

    def __init__(
        self,
        name: str,
        api_key: str,
        base_url: str,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.name = name
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None

    def _get_client(self, timeout_sec: float) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_sec, connect=10.0),
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=40),
                transport=self._transport,
            )
        return self._client

    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def _build_body(self, payload: Dict[str, Any], model: str, stream: bool) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": model,
            "messages": payload.get("messages", []),
            "stream": stream,
        }
        for key in (
            "temperature",
            "top_p",
            "max_tokens",
            "stop",
            "tools",
            "tool_choice",
            "presence_penalty",
            "frequency_penalty",
        ):
            if key in payload and payload[key] is not None:
                body[key] = payload[key]
        if payload.get("response_format") is not None:
            rf = payload["response_format"]
            # Groq's OpenAI-compat models reliably support json_object; gateway enforces full json_schema + repair.
            if rf.get("type") == "json_schema" and self.name == "groq":
                body["response_format"] = {"type": "json_object"}
            else:
                body["response_format"] = rf
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    async def chat_completion(
        self, payload: Dict[str, Any], model: str, timeout_sec: float
    ) -> ProviderResult:
        if not self.is_configured():
            raise ProviderError(
                self.name, f"{self.name} API key is not configured", 503, retryable=True
            )
        url = f"{self._base_url}/chat/completions"
        body = self._build_body(payload, model, stream=False)
        client = self._get_client(timeout_sec)
        t0 = time.perf_counter()
        try:
            resp = await client.post(url, headers=self._headers(), json=body, timeout=timeout_sec)
        except httpx.TimeoutException as exc:
            raise ProviderError(
                self.name, f"Timeout after {timeout_sec}s", 504, retryable=True, error_type="timeout"
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                self.name, f"Network error: {exc}", 502, retryable=True, error_type="network_error"
            ) from exc

        latency_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code == 429:
            raise ProviderError(
                self.name, f"Rate limited (429): {resp.text[:300]}", 429, retryable=True, error_type="rate_limit"
            )
        if resp.status_code >= 500:
            raise ProviderError(
                self.name, f"Upstream error ({resp.status_code}): {resp.text[:300]}", resp.status_code, retryable=True, error_type="server_error"
            )
        if resp.status_code >= 400:
            raise ProviderError(
                self.name, f"Request rejected ({resp.status_code}): {resp.text[:300]}", resp.status_code, retryable=False, error_type="bad_request"
            )

        data = resp.json()
        usage = data.get("usage") or {}
        return ProviderResult(
            provider=self.name,
            model=data.get("model") or model,
            response_json=data,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=latency_ms,
        )

    async def stream_chat_completion(
        self, payload: Dict[str, Any], model: str, timeout_sec: float
    ) -> AsyncIterator[StreamChunk]:
        if not self.is_configured():
            raise ProviderError(
                self.name, f"{self.name} API key is not configured", 503, retryable=True
            )
        url = f"{self._base_url}/chat/completions"
        body = self._build_body(payload, model, stream=True)
        client = self._get_client(timeout_sec)

        try:
            async with client.stream(
                "POST", url, headers=self._headers(), json=body, timeout=timeout_sec
            ) as resp:
                if resp.status_code == 429:
                    detail = (await resp.aread()).decode("utf-8", errors="ignore")[:300]
                    raise ProviderError(
                        self.name, f"Rate limited (429): {detail}", 429, retryable=True, error_type="rate_limit"
                    )
                if resp.status_code >= 500:
                    detail = (await resp.aread()).decode("utf-8", errors="ignore")[:300]
                    raise ProviderError(
                        self.name, f"Upstream error ({resp.status_code}): {detail}", resp.status_code, retryable=True, error_type="server_error"
                    )
                if resp.status_code >= 400:
                    detail = (await resp.aread()).decode("utf-8", errors="ignore")[:300]
                    raise ProviderError(
                        self.name, f"Request rejected ({resp.status_code}): {detail}", resp.status_code, retryable=False, error_type="bad_request"
                    )

                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        return
                    try:
                        chunk_json = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    usage = chunk_json.get("usage") or (chunk_json.get("x_groq") or {}).get("usage") or {}
                    delta_text = ""
                    choices = chunk_json.get("choices") or []
                    if choices:
                        delta = choices[0].get("delta") or {}
                        if isinstance(delta.get("content"), str):
                            delta_text = delta["content"]
                    yield StreamChunk(
                        data=chunk_json,
                        prompt_tokens=int(usage.get("prompt_tokens") or 0),
                        completion_tokens=int(usage.get("completion_tokens") or 0),
                        text_delta=delta_text,
                        raw_line=raw,
                    )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                self.name, f"Stream timeout after {timeout_sec}s", 504, retryable=True, error_type="timeout"
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                self.name, f"Stream network error: {exc}", 502, retryable=True, error_type="network_error"
            ) from exc


class GroqProvider(OpenAICompatProvider):
    """Real Groq adapter (OpenAI-compatible API)."""

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        s = get_settings()
        super().__init__(
            name="groq",
            api_key=s.groq_api_key,
            base_url=s.groq_base_url,
            transport=transport,
        )


class GeminiProvider(OpenAICompatProvider):
    """Real Google Gemini adapter (OpenAI-compatible API)."""

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        s = get_settings()
        super().__init__(
            name="gemini",
            api_key=s.gemini_api_key,
            base_url=s.gemini_base_url,
            transport=transport,
        )
