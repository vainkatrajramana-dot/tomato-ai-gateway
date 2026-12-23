from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from app.config import get_settings
from app.providers.base import ModelSpec, ProviderAdapter
from app.providers.openai_compat import GeminiProvider, GroqProvider


class ProviderRegistry:
    """Holds only real configured LLM providers (groq, gemini). No fake providers."""

    def __init__(self) -> None:
        self._settings = get_settings()
        self.adapters: Dict[str, ProviderAdapter] = {}
        self.models: List[ModelSpec] = []
        self._load()

    def _load(self) -> None:
        s = self._settings
        groq = GroqProvider()
        gemini = GeminiProvider()

        if groq.is_configured():
            self.adapters["groq"] = groq
            self.models.extend(
                [
                    ModelSpec("groq", s.groq_fast_model, 0.05, 0.08, speed_rank=1, quality_rank=3),
                    ModelSpec("groq", s.groq_quality_model, 0.59, 0.79, speed_rank=2, quality_rank=1),
                ]
            )

        if gemini.is_configured():
            self.adapters["gemini"] = gemini
            self.models.extend(
                [
                    ModelSpec("gemini", s.gemini_fast_model, 0.10, 0.40, speed_rank=2, quality_rank=2),
                    ModelSpec("gemini", s.gemini_quality_model, 0.30, 2.50, speed_rank=3, quality_rank=1),
                ]
            )

    def configured_providers(self) -> List[str]:
        return list(self.adapters.keys())

    def resolve(self, requested_model: str) -> Optional[Tuple[ProviderAdapter, str]]:
        """Match an exact model name (or 'provider/model') to a configured real provider.

        Note: policy routing for 'auto'/unknown models will be added in Step 2 (M2).
        """
        # Support explicit "groq/model" or "gemini/model" syntax
        if "/" in requested_model:
            prov, model = requested_model.split("/", 1)
            adapter = self.adapters.get(prov.lower())
            if adapter is not None:
                return adapter, model

        for spec in self.models:
            if spec.model == requested_model and spec.provider in self.adapters:
                return self.adapters[spec.provider], spec.model

        return None

    def list_models_openai(self) -> List[Dict]:
        return [
            {
                "id": m.model,
                "object": "model",
                "owned_by": m.provider,
            }
            for m in self.models
        ]


_registry: Optional[ProviderRegistry] = None


def get_provider_registry() -> ProviderRegistry:
    global _registry
    if _registry is None:
        _registry = ProviderRegistry()
    return _registry


def reset_provider_registry() -> None:
    """Helper used in tests when environment settings change."""
    global _registry
    _registry = None
