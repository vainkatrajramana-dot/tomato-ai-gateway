"""Tiny CLI helper to create a Tomato team and API key in the database (M1)."""

from __future__ import annotations

import asyncio
import re
import sys

from sqlalchemy import select

from app.db import AsyncSessionLocal, init_db
from app.models import ApiKey, Team
from app.security import generate_api_key


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "team"


async def create_team_key(team_name: str) -> None:
    await init_db()
    slug = _slugify(team_name)
    async with AsyncSessionLocal() as db:
        team = (await db.execute(select(Team).where(Team.slug == slug))).scalar_one_or_none()
        if team is None:
            team = Team(name=team_name, slug=slug)
            db.add(team)
            await db.flush()

        raw_key, key_hash, prefix = generate_api_key()
        db.add(ApiKey(team_id=team.id, name="cli-key", key_hash=key_hash, key_prefix=prefix))
        await db.commit()

        print(f"Team: {team.name} (slug={team.slug})")
        print(f"API Key (save this now, shown only once): {raw_key}")


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "Demo Team"
    asyncio.run(create_team_key(name))
