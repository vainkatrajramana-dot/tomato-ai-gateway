from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, Team
from app.state_store import get_state_store


@dataclass
class LimitDecision:
    allowed: bool
    status_code: int = 200
    error_type: str = ""
    message: str = ""
    retry_after_sec: int = 0


async def check_limits(team: Team, api_key: ApiKey) -> LimitDecision:
    """Enforce per-team INR/token budgets and per-key RPM limit."""
    # 1. Per-team INR budget (check before burning RPM slot)
    if team.budget_inr >= 0 and team.spent_inr >= team.budget_inr:
        return LimitDecision(
            allowed=False,
            status_code=429,
            error_type="budget_exceeded",
            message=(
                f"Team '{team.name}' exhausted INR budget "
                f"(₹{team.spent_inr:.6f} / ₹{team.budget_inr:.2f})."
            ),
            retry_after_sec=60,
        )

    # 2. Per-team token budget
    if team.token_budget > 0 and team.spent_tokens >= team.token_budget:
        return LimitDecision(
            allowed=False,
            status_code=429,
            error_type="token_budget_exceeded",
            message=(
                f"Team '{team.name}' exhausted token budget "
                f"({team.spent_tokens} / {team.token_budget})."
            ),
            retry_after_sec=60,
        )

    # 3. Per-key RPM sliding window
    rpm_ok, _count, retry_after = await get_state_store().check_and_increment_rpm(
        api_key.id, api_key.rpm_limit
    )
    if not rpm_ok:
        return LimitDecision(
            allowed=False,
            status_code=429,
            error_type="rate_limit_exceeded",
            message=(
                f"Rate limit exceeded: {api_key.rpm_limit} requests per minute "
                f"for key {api_key.key_prefix}..."
            ),
            retry_after_sec=retry_after,
        )

    return LimitDecision(allowed=True)


async def record_usage(
    db: AsyncSession,
    team_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost_inr: float,
) -> None:
    """Atomically increment team token and INR usage."""
    total_tokens = int(prompt_tokens) + int(completion_tokens)
    if total_tokens <= 0 and cost_inr <= 0:
        return
    await db.execute(
        update(Team)
        .where(Team.id == team_id)
        .values(
            spent_tokens=Team.spent_tokens + total_tokens,
            spent_inr=Team.spent_inr + float(cost_inr),
        )
    )
    await db.commit()
