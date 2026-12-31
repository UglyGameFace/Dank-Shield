from __future__ import annotations

"""Scheduled-backup worker (deepening Slice 7, 2026-12-31).

An hourly tick over the bot's guilds: for each guild whose backup
schedule is on and due, capture a structure-only snapshot and store
it as an automatic backup, then stamp the run time back into the
guild's schedule settings. A failed capture leaves the stamp alone,
so the guild is retried on the next tick instead of silently
skipping a whole interval. One guild's failure never stops the tick.
"""

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from .guild_config import get_guild_config, upsert_guild_config
from .services import server_backup_service as backup_service
from .services.server_backup_schedule import (
    AUTO_LABEL,
    SETTINGS_KEY,
    schedule_from_config,
    schedule_payload,
)

logger = logging.getLogger(__name__)

_TASK: asyncio.Task[None] | None = None
TICK_SECONDS = 3600


async def run_due_backups(bot: Any, *, now: datetime | None = None) -> list[int]:
    """Run every due guild's automatic backup once. Returns guild ids run."""
    moment = now or datetime.now(timezone.utc)
    ran: list[int] = []
    for guild in list(getattr(bot, "guilds", None) or ()):
        guild_id = int(getattr(guild, "id", 0) or 0)
        if guild_id <= 0:
            continue
        try:
            schedule = schedule_from_config(await get_guild_config(guild_id))
            if not schedule.is_due(moment):
                continue
            await backup_service.create_backup(
                guild, created_by=0, label=AUTO_LABEL, include_history=False,
            )
            await upsert_guild_config(
                guild_id,
                {SETTINGS_KEY: schedule_payload(replace(schedule, last_run_at=moment))},
            )
            ran.append(guild_id)
        except Exception as exc:  # one guild's failure never stops the tick
            logger.warning("automatic backup failed guild=%s: %s", guild_id, type(exc).__name__)
    return ran


async def _worker(bot: Any) -> None:
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            await run_due_backups(bot)
        except Exception as exc:
            logger.warning("automatic backup tick failed: %s", type(exc).__name__)


def start_backup_schedule_worker(bot: Any) -> bool:
    global _TASK
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker(bot))
    except RuntimeError:
        return False
    return True


__all__ = ["run_due_backups", "start_backup_schedule_worker"]
