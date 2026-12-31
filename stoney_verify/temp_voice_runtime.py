from __future__ import annotations

"""Temporary voice channels runtime: join-to-create, empty cleanup,
and restart reconciliation (G12).

* A ``on_voice_state_update`` listener watches the guild's hub
  channel. A member who joins the hub gets a personal voice channel
  (created in the hub's category), is tracked in the guild config
  BEFORE being moved — so a crash between create and move can never
  strand an untracked channel — and is then moved into it. A member
  who already owns a live temp channel is moved back into that one
  instead of getting a second.
* The same listener deletes a tracked temp channel the moment its
  last member leaves (or moves out of it).
* A background worker follows the codebase's existing worker pattern
  (see ``giveaway_runtime``): its first pass at startup is the
  restart reconcile — every tracked channel that is empty, or gone
  from Discord entirely, is deleted / untracked; channels people are
  still sitting in are kept. The pass repeats every 60 seconds, so a
  cleanup missed while the bot was busy is caught, never stranded.

Locking a channel means the @everyone role loses Connect on that
channel only; unlocking restores it. The owner themselves is never
locked out of their own channel (they are already inside when they
lock it, and the stored flag is what the panel reports).

Every failure is swallowed after a warning: temp voice must never
break other voice-state handling.
"""

import asyncio
import logging
from typing import Any, Optional

import discord

from .guild_config import get_guild_config, upsert_guild_config
from .temp_voice_service import (
    SETTINGS_KEY,
    TempChannel,
    TempVoiceSettings,
    default_channel_name,
    find_channel,
    find_owned,
    settings_from_config,
    settings_payload,
    track_channel,
    untrack_channel,
)

logger = logging.getLogger(__name__)

_INSTALLED = False
_TASK: asyncio.Task[None] | None = None
_BOT: Any = None
TICK_SECONDS = 60


async def _load_settings(guild_id: int) -> TempVoiceSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: TempVoiceSettings) -> None:
    await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})


def _channel_id(state: Any) -> int:
    channel = getattr(state, "channel", None) if state is not None else None
    try:
        return int(getattr(channel, "id", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _member_ids(channel: Any) -> list[int]:
    ids: list[int] = []
    for member in getattr(channel, "members", []) or []:
        try:
            ids.append(int(getattr(member, "id", 0) or 0))
        except (TypeError, ValueError):
            continue
    return [value for value in ids if value]


async def _delete_channel(channel: Any) -> bool:
    try:
        await channel.delete(reason="Dank Shield temp voice: channel is empty")
        return True
    except Exception as exc:
        logger.warning("temp voice delete failed channel=%s: %s", getattr(channel, "id", "?"), type(exc).__name__)
        return False


async def _create_for_member(guild: Any, member: Any, settings: TempVoiceSettings) -> str:
    existing = find_owned(settings, int(member.id))
    if existing is not None:
        channel = guild.get_channel(int(existing.channel_id)) if hasattr(guild, "get_channel") else None
        if channel is not None:
            try:
                await member.move_to(channel, reason="Dank Shield temp voice: back to your channel")
            except Exception as exc:
                logger.warning("temp voice move-back failed guild=%s: %s", guild.id, type(exc).__name__)
                return "skip:move"
            return "moved_existing"
        # The tracked channel is gone from Discord: untrack, then create fresh.
        settings, _ = untrack_channel(settings, int(existing.channel_id))
    hub = guild.get_channel(int(settings.hub_channel_id)) if hasattr(guild, "get_channel") else None
    category = getattr(hub, "category", None) if hub is not None else None
    name = default_channel_name(getattr(member, "display_name", "") or getattr(member, "name", ""))
    try:
        created = await guild.create_voice_channel(
            name,
            category=category,
            reason="Dank Shield temp voice: join-to-create hub",
        )
    except Exception as exc:
        logger.warning("temp voice create failed guild=%s: %s", guild.id, type(exc).__name__)
        return "skip:create"
    tracked, error = track_channel(
        settings,
        TempChannel(channel_id=int(created.id), owner_id=int(member.id), name=str(getattr(created, "name", name) or name)),
    )
    if error:
        # Cap or duplicate race: never strand an untracked channel.
        await _delete_channel(created)
        return f"skip:{error}"
    try:
        await _save_settings(int(guild.id), tracked)
    except Exception:
        await _delete_channel(created)
        return "skip:save"
    try:
        await member.move_to(created, reason="Dank Shield temp voice: your channel is ready")
    except Exception as exc:
        logger.warning("temp voice move failed guild=%s: %s", guild.id, type(exc).__name__)
        return "skip:move"
    return "created"


async def _cleanup_if_empty(guild: Any, settings: TempVoiceSettings, channel_id: int) -> tuple[TempVoiceSettings, bool]:
    """Delete + untrack one tracked channel when it has no members.
    Returns (settings, deleted)."""
    tracked = find_channel(settings, int(channel_id))
    if tracked is None:
        return settings, False
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    if channel is None:
        updated, removed = untrack_channel(settings, int(channel_id))
        if removed:
            try:
                await _save_settings(int(guild.id), updated)
            except Exception:
                return settings, False
            return updated, True
        return settings, False
    if _member_ids(channel):
        return settings, False
    if not await _delete_channel(channel):
        return settings, False
    updated, _ = untrack_channel(settings, int(channel_id))
    try:
        await _save_settings(int(guild.id), updated)
    except Exception:
        return settings, True  # the channel is gone; the next reconcile untracks it
    return updated, True


async def handle_voice_state_update(bot: Any, member: Any, before: Any, after: Any) -> str:
    """One voice-state pass. Returns a short outcome string:
    "created" / "moved_existing" / "deleted_empty" /
    "created_and_deleted" / "skip:<reason>". Never raises."""
    if member is None or bool(getattr(member, "bot", False)):
        return "skip:bot"
    guild = getattr(member, "guild", None)
    if guild is None:
        return "skip:no_guild"
    guild_id = int(getattr(guild, "id", 0) or 0)
    if not guild_id:
        return "skip:no_guild"
    try:
        settings = await _load_settings(guild_id)
    except Exception:
        return "skip:config"
    before_id = _channel_id(before)
    after_id = _channel_id(after)
    if before_id == after_id:
        return "skip:no_move"
    deleted = False
    if before_id and find_channel(settings, before_id) is not None:
        settings, deleted = await _cleanup_if_empty(guild, settings, before_id)
    if settings.hub_channel_id and after_id == int(settings.hub_channel_id):
        outcome = await _create_for_member(guild, member, settings)
        if outcome.startswith("skip:"):
            return outcome
        return "created_and_deleted" if deleted and outcome == "created" else outcome
    return "deleted_empty" if deleted else "skip:no_match"


async def on_voice_state_update(bot: Any, member: Any, before: Any, after: Any) -> None:
    try:
        await handle_voice_state_update(bot, member, before, after)
    except Exception as exc:  # never break other voice handling
        logger.warning("temp voice state pass failed: %s", type(exc).__name__)


async def reconcile_temp_channels(bot: Any) -> int:
    """Reconcile every guild the bot can see: delete tracked temp
    channels that are empty, untrack ones already gone from Discord,
    and clear a hub that no longer exists. Channels with members in
    them are kept. Returns how many tracked entries were cleaned."""
    cleaned = 0
    for guild in list(getattr(bot, "guilds", []) or []):
        guild_id = int(getattr(guild, "id", 0) or 0)
        if not guild_id:
            continue
        try:
            settings = await _load_settings(guild_id)
        except Exception:
            continue
        changed = False
        if settings.hub_channel_id:
            hub = guild.get_channel(int(settings.hub_channel_id)) if hasattr(guild, "get_channel") else None
            if hub is None:
                settings = TempVoiceSettings(hub_channel_id=0, channels=settings.channels)
                changed = True
        for tracked in list(settings.channels):
            channel = guild.get_channel(int(tracked.channel_id)) if hasattr(guild, "get_channel") else None
            if channel is None:
                settings, removed = untrack_channel(settings, int(tracked.channel_id))
                cleaned += int(removed)
                changed = changed or removed
                continue
            if _member_ids(channel):
                continue
            if await _delete_channel(channel):
                settings, removed = untrack_channel(settings, int(tracked.channel_id))
                cleaned += int(removed)
                changed = changed or removed
        if changed:
            try:
                await _save_settings(guild_id, settings)
            except Exception as exc:
                logger.warning("temp voice reconcile save failed guild=%s: %s", guild_id, type(exc).__name__)
    return cleaned


async def _worker(bot: Any) -> None:
    await reconcile_temp_channels(bot)  # startup reconcile first
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            await reconcile_temp_channels(bot)
        except Exception as exc:  # the reconcile loop must never die silently
            logger.warning("temp voice worker pass failed: %s", type(exc).__name__)


def start_temp_voice_worker(bot: Any) -> bool:
    global _TASK, _BOT
    _BOT = bot
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker(bot))
    except RuntimeError:
        return False
    return True


def install_temp_voice_runtime(bot: Any) -> bool:
    global _INSTALLED, _BOT
    _BOT = bot
    if _INSTALLED or bool(getattr(bot, "_dank_temp_voice_installed", False)):
        _INSTALLED = True
        return True

    async def _wrapper(member: Any, before: Any, after: Any, _bot: Any = bot) -> None:
        await on_voice_state_update(_bot, member, before, after)

    _wrapper.__name__ = "temp_voice_on_voice_state_update"
    bot.add_listener(_wrapper, "on_voice_state_update")
    bot._dank_temp_voice_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "handle_voice_state_update",
    "install_temp_voice_runtime",
    "on_voice_state_update",
    "reconcile_temp_channels",
    "start_temp_voice_worker",
]
