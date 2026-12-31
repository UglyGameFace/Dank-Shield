from __future__ import annotations

"""Historical analytics runtime: event listeners + rollup worker (G5).

Three additive listeners record events into the analytics ledger:
messages (bots and DMs ignored), member joins, and member leaves.
Counting never blocks or breaks message handling — every failure is
swallowed after a warning, and a missing analytics table simply
counts nothing.

A background worker follows the codebase's existing worker pattern
(see ``social_alerts_runtime``): guilds that recorded an event are
marked dirty, and every few minutes the worker rolls up today and
yesterday (UTC) for each dirty guild. The panel also rolls up on
press, so what a manager sees is never waiting on the worker.

Voice is intentionally not tracked: there is no generic
voice-activity hook in the codebase, and no parallel voice tracker
is built here (see ``analytics_service``).
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import discord

from .analytics_service import (
    AnalyticsUnavailable,
    event_from_member,
    event_from_message,
    record_event,
    rollup_recent,
)

logger = logging.getLogger(__name__)

_INSTALLED = False
_TASK: asyncio.Task[None] | None = None
TICK_SECONDS = 60
ROLLS_EVERY_TICKS = 5  # roll up dirty guilds about every 5 minutes
_dirty_guilds: set[int] = set()


def mark_dirty(guild_id: int) -> None:
    _dirty_guilds.add(int(guild_id))


async def _record(event: Any, guild_id: int) -> None:
    try:
        if await record_event(event):
            mark_dirty(guild_id)
    except AnalyticsUnavailable:
        return
    except Exception as exc:  # never let analytics break event handling
        logger.warning("analytics record failed guild=%s: %s", guild_id, type(exc).__name__)


async def on_message(message: discord.Message) -> None:
    guild = getattr(message, "guild", None)
    author = getattr(message, "author", None)
    channel = getattr(message, "channel", None)
    if guild is None or author is None or bool(getattr(author, "bot", False)):
        return
    when = getattr(message, "created_at", None) or datetime.now(timezone.utc)
    await _record(
        event_from_message(message.id, guild.id, getattr(channel, "id", 0), when, user_id=getattr(author, "id", 0)),
        int(guild.id),
    )


async def on_member_join(member: discord.Member) -> None:
    guild = getattr(member, "guild", None)
    if guild is None or bool(getattr(member, "bot", False)):
        return
    await _record(
        event_from_member("join", guild.id, member.id, datetime.now(timezone.utc)),
        int(guild.id),
    )


async def on_member_remove(member: discord.Member) -> None:
    guild = getattr(member, "guild", None)
    if guild is None or bool(getattr(member, "bot", False)):
        return
    await _record(
        event_from_member("leave", guild.id, member.id, datetime.now(timezone.utc)),
        int(guild.id),
    )


async def rollup_dirty_guilds() -> int:
    """One worker pass: roll up every dirty guild, return how many."""
    guilds = list(_dirty_guilds)
    _dirty_guilds.clear()
    done = 0
    for guild_id in guilds:
        try:
            await rollup_recent(guild_id)
            done += 1
        except AnalyticsUnavailable:
            continue
        except Exception as exc:
            logger.warning("analytics rollup failed guild=%s: %s", guild_id, type(exc).__name__)
    return done


async def _worker() -> None:
    ticks = 0
    while True:
        await asyncio.sleep(TICK_SECONDS)
        ticks += 1
        if ticks % ROLLS_EVERY_TICKS == 0 and _dirty_guilds:
            await rollup_dirty_guilds()


def start_analytics_worker(bot: Any) -> bool:
    global _TASK
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker())
    except RuntimeError:
        return False
    return True


def install_analytics_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_analytics_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_message, "on_message")
    bot.add_listener(on_member_join, "on_member_join")
    bot.add_listener(on_member_remove, "on_member_remove")
    bot._dank_analytics_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "install_analytics_runtime", "mark_dirty", "on_member_join",
    "on_member_remove", "on_message", "rollup_dirty_guilds",
    "start_analytics_worker",
]
