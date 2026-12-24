from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from app.config import get_settings
from app.providers.base import ModelSpec, ProviderAdapter
from app.providers.openai_compat import GeminiProvider, GroqProvider


def normalize_policy(policy: Optional[str]) -> str:
    p = (policy or "cheapest").strip().lower().replace("-", "_").replace(" ", "_")
    if p in ("fastest", "fast", "low_latency"):
        return "fastest"
    if p in ("best_quality", "quality", "best"):
        return "best_quality"
    return "cheapest"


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

        # Indicative USD per 1M token pricing used for 'cheapest' ranking
        if groq.is_configured():
            self.adapters["groq"] = groq
            self.models.extend(
                [
                    ModelSpec("groq", s.groq_fast_model, 0.075, 0.30, speed_rank=1, quality_rank=3),
                    ModelSpec("groq", s.groq_quality_model, 0.15, 0.60, speed_rank=2, quality_rank=1),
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

    def get_adapter(self, name: str) -> Optional[ProviderAdapter]:
        return self.adapters.get(name)

    def lookup_model(self, requested_model: str) -> Optional[ModelSpec]:
        """Match exact model name or 'provider/model' prefix against configured providers."""
        if "/" in requested_model:
            prov, inner = requested_model.split("/", 1)
            if prov.lower() in self.adapters:
                for spec in self.models:
                    if spec.provider == prov.lower() and spec.model == inner:
                        return spec
        for spec in self.models:
            if spec.model == requested_model and spec.provider in self.adapters:
                return spec
        return None

    def rank_candidates(
        self,
        requested_model: str,
        policy: str,
        ewma_latencies: Dict[str, float],
    ) -> List[ModelSpec]:
        """Build an ordered failover list putting distinct providers first.

        - If requested_model is known (e.g. 'gemini-3.5-flash-lite'), try it first,
          then fail over to the best model on OTHER providers, then remaining backups.
        - If requested_model is 'auto' or unknown, rank by team policy:
          * cheapest     -> lowest average USD/1M tokens
          * fastest      -> lowest rolling EWMA latency (tie-break by speed_rank)
          * best_quality -> lowest quality_rank (1 = best), tie-break by cost
        """
        active = [m for m in self.models if m.provider in self.adapters]
        if not active:
            return []

        norm_policy = normalize_policy(policy)

        def sort_key(spec: ModelSpec) -> Tuple[float, float, int]:
            if norm_policy == "fastest":
                lat = ewma_latencies.get(spec.provider, spec.speed_rank * 150.0)
                return (lat, float(spec.speed_rank), spec.quality_rank)
            if norm_policy == "best_quality":
                return (float(spec.quality_rank), spec.avg_usd_per_1m, spec.speed_rank)
            return (spec.avg_usd_per_1m, float(spec.speed_rank), spec.quality_rank)

        sorted_all = sorted(active, key=sort_key)
        explicit = self.lookup_model(requested_model)

        ordered: List[ModelSpec] = []
        seen_providers = set()

        if explicit is not None:
            ordered.append(explicit)
            seen_providers.add(explicit.provider)

        # Put best candidate from every other distinct provider next for fast cross-provider failover
        for spec in sorted_all:
            if spec.provider not in seen_providers:
                ordered.append(spec)
                seen_providers.add(spec.provider)

        # Append any remaining models from already-seen providers as last-resort backups
        for spec in sorted_all:
            if spec not in ordered:
                ordered.append(spec)

        return ordered

    def calculate_cost_inr(
        self, provider: str, model: str, prompt_tokens: int, completion_tokens: int
    ) -> float:
        spec = self.lookup_model(model)
        if spec is None:
            spec = ModelSpec(provider, model, 0.15, 0.60, 2, 2)
        return spec.cost_inr(prompt_tokens, completion_tokens, self._settings.usd_to_inr)

    def list_models_openai(self) -> List[Dict]:
        return [
            {"id": m.model, "object": "model", "owned_by": m.provider}
            for m in self.models
            if m.provider in self.adapters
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
