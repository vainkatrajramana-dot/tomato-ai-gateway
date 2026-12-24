from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import EvalDataset, EvalRun, Prompt, PromptVersion
from app.providers.base import ProviderError
from app.providers.registry import get_provider_registry
from app.router import route_chat_completion

logger = logging.getLogger("tomato.evals")
_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


def extract_variables(*templates: str) -> List[str]:
    """Return sorted unique {{variable}} names found across templates."""
    found = set()
    for tpl in templates:
        if tpl:
            found.update(_VAR_RE.findall(tpl))
    return sorted(found)


def render_template(template: str, variables: Optional[Dict[str, Any]] = None) -> str:
    """Substitute {{variable}} placeholders safely without using eval/format."""
    vals = variables or {}

    def _replace(match: re.Match) -> str:
        key = match.group(1)
        return str(vals[key]) if key in vals else match.group(0)

    return _VAR_RE.sub(_replace, template or "")


def score_case(actual_text: str, expected: Any) -> Tuple[bool, str]:
    """Deterministic scoring: JSON key match if dict, substring match if string."""
    text = (actual_text or "").strip()
    if isinstance(expected, dict):
        cleaned = text
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            return False, f"invalid_json:{exc.msg}"
        if not isinstance(parsed, dict):
            return False, "expected_json_object"
        for k, v in expected.items():
            if k not in parsed or str(parsed[k]).strip().lower() != str(v).strip().lower():
                return False, f"mismatch:{k}"
        return True, "json_match"

    exp_str = str(expected or "").strip().lower()
    if not exp_str:
        return bool(text), "non_empty"
    if exp_str in text.lower():
        return True, "substring_match"
    return False, "mismatch"


async def promote_prompt_version(
    db: AsyncSession, prompt_name: str, version: int
) -> Optional[Prompt]:
    """Atomically promote `version` to active without redeploying the gateway."""
    prompt = (
        await db.execute(
            select(Prompt)
            .options(selectinload(Prompt.versions))
            .where(Prompt.name == prompt_name)
        )
    ).scalar_one_or_none()
    if prompt is None:
        return None
    if not any(v.version == version for v in prompt.versions):
        raise ValueError(f"Version {version} does not exist for prompt '{prompt_name}'.")

    await db.execute(
        update(PromptVersion)
        .where(PromptVersion.prompt_id == prompt.id)
        .values(is_active=False)
    )
    await db.execute(
        update(PromptVersion)
        .where(PromptVersion.prompt_id == prompt.id, PromptVersion.version == version)
        .values(is_active=True)
    )
    prompt_id = prompt.id
    prompt.active_version = version
    await db.commit()
    db.expire_all()
    reloaded = (
        await db.execute(
            select(Prompt)
            .options(selectinload(Prompt.versions))
            .where(Prompt.id == prompt_id)
        )
    ).scalar_one()
    return reloaded


async def execute_eval_run(
    run_id: str, session_factory: Callable[[], AsyncSession]
) -> None:
    """Background job: compare prompt versions across models on accuracy, latency & INR cost."""
    registry = get_provider_registry()
    async with session_factory() as db:
        run = (await db.execute(select(EvalRun).where(EvalRun.id == run_id))).scalar_one_or_none()
        if run is None:
            return
        run.status = "running"
        await db.commit()

        try:
            prompt = (
                await db.execute(
                    select(Prompt)
                    .options(selectinload(Prompt.versions))
                    .where(Prompt.name == run.prompt_name)
                )
            ).scalar_one_or_none()
            dataset = (
                await db.execute(
                    select(EvalDataset).where(EvalDataset.name == run.dataset_name)
                )
            ).scalar_one_or_none()

            if prompt is None:
                raise ValueError(f"Prompt '{run.prompt_name}' not found.")
            if dataset is None:
                raise ValueError(f"Dataset '{run.dataset_name}' not found.")

            version_map = {v.version: v for v in prompt.versions}
            cases = list(dataset.cases or [])
            if not cases:
                raise ValueError(f"Dataset '{run.dataset_name}' has no test cases.")

            matrix: List[Dict[str, Any]] = []
            details: List[Dict[str, Any]] = []

            for ver_num in run.versions:
                ver = version_map.get(ver_num)
                if ver is None:
                    raise ValueError(f"Version {ver_num} not found on prompt '{prompt.name}'.")

                for model_name in run.models:
                    passed = 0
                    latencies: List[float] = []
                    total_cost_inr = 0.0
                    total_tokens = 0
                    errors = 0

                    for idx, case in enumerate(cases):
                        case_vars = dict(case.get("variables") or {})
                        if "input" in case and "input" not in case_vars:
                            case_vars["input"] = case["input"]
                        sys_msg = render_template(ver.system_template, case_vars)
                        usr_msg = render_template(ver.user_template, case_vars)
                        expected = case.get("expected")

                        payload = {
                            "model": model_name,
                            "messages": [
                                {"role": "system", "content": sys_msg},
                                {"role": "user", "content": usr_msg},
                            ],
                            "max_tokens": 512,
                        }

                        t0 = time.perf_counter()
                        try:
                            outcome = await route_chat_completion(
                                payload=payload,
                                requested_model=model_name,
                                policy="cheapest",
                            )
                            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            latencies.append(latency_ms)
                            res = outcome.result
                            choices = res.response_json.get("choices") or []
                            content = (
                                ((choices[0].get("message") or {}).get("content") or "")
                                if choices
                                else ""
                            )
                            pt = int(res.prompt_tokens or 0)
                            ct = int(res.completion_tokens or 0)
                            cost = registry.calculate_cost_inr(res.provider, res.model, pt, ct)
                            total_cost_inr += cost
                            total_tokens += pt + ct
                            ok, reason = score_case(str(content), expected)
                            if ok:
                                passed += 1
                            details.append(
                                {
                                    "version": ver_num,
                                    "model": model_name,
                                    "case_index": idx,
                                    "passed": ok,
                                    "reason": reason,
                                    "latency_ms": latency_ms,
                                    "tokens": pt + ct,
                                    "cost_inr": round(cost, 6),
                                    "output_preview": str(content)[:160],
                                }
                            )
                        except ProviderError as exc:
                            errors += 1
                            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            details.append(
                                {
                                    "version": ver_num,
                                    "model": model_name,
                                    "case_index": idx,
                                    "passed": False,
                                    "reason": f"provider_error:{exc.error_type}",
                                    "latency_ms": latency_ms,
                                    "tokens": 0,
                                    "cost_inr": 0.0,
                                    "output_preview": exc.message[:160],
                                }
                            )

                    total_cases = len(cases)
                    avg_lat = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
                    accuracy = round((passed / total_cases) * 100.0, 2) if total_cases else 0.0
                    matrix.append(
                        {
                            "version": ver_num,
                            "model": model_name,
                            "passed": passed,
                            "total": total_cases,
                            "errors": errors,
                            "accuracy_pct": accuracy,
                            "avg_latency_ms": avg_lat,
                            "total_tokens": total_tokens,
                            "total_cost_inr": round(total_cost_inr, 6),
                        }
                    )

            winner = max(
                matrix,
                key=lambda m: (m["accuracy_pct"], -m["total_cost_inr"], -m["avg_latency_ms"]),
            ) if matrix else None

            run.status = "completed"
            run.summary = {"comparisons": matrix, "winner": winner}
            run.details = details
            run.completed_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            await db.commit()
        except Exception as exc:
            logger.exception("Eval run %s failed: %s", run_id, exc)
            run.status = "failed"
            run.error_message = str(exc)[:400]
            run.completed_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            await db.commit()
