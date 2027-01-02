from __future__ import annotations

"""Leveling runtime: one additive on_message listener (G1).

Awards message XP only. There is no generic voice-activity hook in the
codebase (voice state is owned by toke sessions and live captions), so
voice XP is intentionally not shipped rather than bolted onto a session
feature that does not represent general voice activity.

Level-up handling: a plain message in the same channel, plus any level ->
role rewards from the guild's leveling settings. A reward role is granted
only when the bot's top role sits above it and the role is not managed and
not @everyone; otherwise the grant is skipped and logged (never forced).

Depth I: messages in a no-XP channel, or from a member holding a no-XP
role, earn nothing. Otherwise the award is scaled by the settings'
multiplier chain (channel, then highest role, then server-wide, times an
active double-XP window). The level-up announcement goes where the
settings say: the current channel (default), a DM to the member, a chosen
channel, or nowhere (off) — using the custom message template when set.

Voice sweep (Slice 6): reward roles are kept in sync by ONE function,
:func:`sync_reward_roles`, used by the message flow, the voice flow,
and the staff XP tools — stack mode grants every earned reward and
(optionally, with remove-on-drop on) takes back rewards a drop
disqualifies; replace mode always keeps only the highest earned
reward. Every earned award (message or voice) also records its XP
into the weekly gains table for the weekly leaderboard.
"""

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Optional

import discord

from .guild_config import get_guild_config, upsert_guild_config
from .leveling_service import (
    SETTINGS_KEY,
    LevelingSettings,
    LevelingUnavailable,
    announce_message_for,
    award_message_xp,
    effective_multiplier,
    is_no_xp,
    record_weekly_gain,
    reward_role_changes,
    settings_from_config,
    settings_payload,
)

logger = logging.getLogger(__name__)

_INSTALLED = False

# ---------------------------------------------------------------------------
# Pack-draw serialization (concurrency fix, 2026-12-31).
#
# The shuffle-bag lives inside the leveling settings payload, so a
# draw is load -> draw -> save of the whole payload. Two level-ups
# landing in the same moment used to start from the same snapshot:
# both drew the same template and each save overwrote the other's
# advance (stress test S5: 20 concurrent draws -> 14 distinct
# templates, the stored bag advanced by 1). Draws for one guild now
# serialize on a per-guild lock and re-read the settings fresh
# inside it — never the shared cache snapshot — while draws in
# different guilds never block each other. If a save fails, the
# advance is remembered in-process (_PENDING_BAG) and laid over the
# next draw's read, so a failed save can never hand the same
# template out twice within this process.
# ---------------------------------------------------------------------------

_DRAW_LOCKS: dict[int, asyncio.Lock] = {}
# guild_id -> (announce_pack, announce_pack_bag, announce_pack_last):
# the newest advance this process drew but has not confirmed saved.
_PENDING_BAG: dict[int, tuple[str, tuple[int, ...], int]] = {}


def _draw_lock_for(guild_id: int) -> asyncio.Lock:
    lock = _DRAW_LOCKS.get(int(guild_id))
    if lock is None:
        lock = _DRAW_LOCKS[int(guild_id)] = asyncio.Lock()
    return lock


def _apply_pending_bag(guild_id: int, settings: LevelingSettings) -> LevelingSettings:
    """Lay this process's newest unsaved bag advance over a fresh
    read. No pending record — or a store that has caught up, or a
    pack switch since the failed save — returns the read untouched."""
    pending = _PENDING_BAG.get(int(guild_id))
    if pending is None:
        return settings
    pack, bag, last = pending
    if str(settings.announce_pack) != pack:
        # The pack was switched after the failed save; the stored
        # settings (fresh bag for the new pack) win.
        _PENDING_BAG.pop(int(guild_id), None)
        return settings
    if tuple(settings.announce_pack_bag) == tuple(bag) and int(settings.announce_pack_last) == int(last):
        _PENDING_BAG.pop(int(guild_id), None)  # the store caught up
        return settings
    return replace(
        settings, announce_pack_bag=tuple(bag), announce_pack_last=int(last),
    )


async def draw_announcement_text(
    guild_id: int,
    fallback_settings: LevelingSettings,
    *,
    user_mention: str,
    level: int,
    server_name: str,
) -> tuple[Optional[str], LevelingSettings]:
    """Draw one guild's level-up announcement text, serialized.

    The one draw path for BOTH XP flows (message and voice): under
    the guild's draw lock the settings are re-read fresh, any
    unsaved in-process advance is laid over them, and a pack draw's
    advanced bag is persisted before the lock is released — so
    concurrent level-ups in one guild each get the NEXT message in
    the rotation, never the same one twice.

    Returns ``(text, settings)``: ``text`` is None when the
    freshest settings say announcements are off, and ``settings``
    is the freshest copy, for the caller's mode/channel decisions.
    A failed re-read (or one that returns no stored payload) falls
    back to ``fallback_settings`` and skips the save — the advance
    is still kept in-process. A failed save stays best-effort,
    exactly as before: it never costs the announcement.
    """
    gid = int(guild_id)
    async with _draw_lock_for(gid):
        settings = fallback_settings
        authoritative = False
        try:
            config = await get_guild_config(gid, force_refresh=True)
        except Exception as exc:  # a broken read must not cost the announcement
            logger.warning(
                "leveling announce fresh read failed guild=%s: %s",
                gid, type(exc).__name__,
            )
            config = None
        if isinstance(config, Mapping) and isinstance(config.get(SETTINGS_KEY), Mapping):
            settings = settings_from_config(config)
            authoritative = True
        settings = _apply_pending_bag(gid, settings)
        if settings.announce_mode == "off":
            return None, settings
        text, updated = announce_message_for(
            settings,
            user_mention=user_mention, level=int(level), server_name=server_name,
        )
        if updated is not None:
            _PENDING_BAG[gid] = (
                str(updated.announce_pack),
                tuple(updated.announce_pack_bag),
                int(updated.announce_pack_last),
            )
            if authoritative:
                try:
                    await upsert_guild_config(
                        gid, {SETTINGS_KEY: settings_payload(updated)},
                    )
                except Exception as exc:
                    logger.warning(
                        "leveling announce pack save failed guild=%s: %s",
                        gid, type(exc).__name__,
                    )
                else:
                    _PENDING_BAG.pop(gid, None)
        return text, settings


def role_grant_blocker(guild: Any, role: Any) -> str | None:
    """None when the bot may grant ``role``; otherwise the plain reason."""
    if role is None:
        return "that role no longer exists"
    if int(getattr(role, "id", 0)) == int(getattr(guild, "id", 0)):
        return "the @everyone role cannot be a reward"
    if bool(getattr(role, "managed", False)):
        return "that role is managed by an integration"
    me = getattr(guild, "me", None)
    top = getattr(me, "top_role", None)
    if top is None or not (top > role):
        return "the bot's top role is not above that role"
    return None


async def sync_reward_roles(member: Any, settings: Any, level: int) -> tuple[list[str], list[str]]:
    """Bring a member's reward roles in line with their level.

    The single role-sync path for message awards, voice awards, and
    staff XP changes — statrole rules (R2) are synced HERE too, by the
    same :func:`reward_role_changes` maths, never by a second
    listener. Returns (granted role names, removed role
    names). Grants honour the hierarchy/managed blockers; removals
    only ever touch roles in the rewards map or the statrole rules
    and only when the mode or the remove-on-drop setting calls for
    them. A statrole whose role was deleted is skipped (logged) and
    stays inert."""
    granted: list[str] = []
    removed: list[str] = []
    if not settings.rewards and not getattr(settings, "statroles", ()):
        return granted, removed
    held_ids = [int(role.id) for role in getattr(member, "roles", None) or ()]
    to_add, to_remove = reward_role_changes(held_ids, int(level), settings)
    for role_id in sorted(to_add):
        role = member.guild.get_role(int(role_id))
        blocker = role_grant_blocker(member.guild, role)
        if blocker is not None:
            logger.warning(
                "leveling reward skipped guild=%s user=%s role=%s: %s",
                member.guild.id, member.id, role_id, blocker,
            )
            continue
        try:
            await member.add_roles(role, reason="Level reward")
            granted.append(role.name)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                "leveling reward failed guild=%s user=%s role=%s: %s",
                member.guild.id, member.id, role_id, type(exc).__name__,
            )
    for role_id in sorted(to_remove):
        role = member.guild.get_role(int(role_id))
        if role is None or int(getattr(role, "id", 0)) == int(member.guild.id) or bool(getattr(role, "managed", False)):
            continue
        try:
            await member.remove_roles(role, reason="Level reward no longer earned")
            removed.append(role.name)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                "leveling reward removal failed guild=%s user=%s role=%s: %s",
                member.guild.id, member.id, role_id, type(exc).__name__,
            )
    return granted, removed


async def _announce_level_up(message: Any, member: Any, settings: Any, result: Any, granted: list[str]) -> None:
    """Send the level-up announcement where the settings say to send it."""
    if settings.announce_mode == "off":
        return
    author = message.author
    # The draw (and its bag persistence) goes through the serialized
    # per-guild draw path; the settings it returns are the freshest
    # copy and drive the mode/channel decisions below.
    text, settings = await draw_announcement_text(
        int(message.guild.id), settings,
        user_mention=author.mention, level=result.new_level,
        server_name=str(getattr(message.guild, "name", "this server")),
    )
    if text is None:
        return
    if granted:
        text += f" New role: **{', '.join(granted)}**."
    mentions = discord.AllowedMentions(users=[author])
    try:
        if settings.announce_mode == "dm":
            if member is None:
                return
            await member.send(text, allowed_mentions=mentions)
            return
        target = message.channel
        if settings.announce_mode == "custom" and settings.announce_channel_id:
            chosen = message.guild.get_channel(int(settings.announce_channel_id))
            if chosen is not None:
                target = chosen
            else:
                logger.warning(
                    "leveling announce channel missing guild=%s channel=%s; using current channel",
                    message.guild.id, settings.announce_channel_id,
                )
        await target.send(text, allowed_mentions=mentions)
    except (discord.Forbidden, discord.HTTPException):
        logger.warning(
            "leveling announce failed guild=%s mode=%s",
            message.guild.id, settings.announce_mode,
        )


def _safe_get_member(guild: Any, user_id: Any) -> Any:
    """guild.get_member that tolerates guilds without a member cache."""
    getter = getattr(guild, "get_member", None)
    if getter is None:
        return None
    try:
        return getter(int(user_id))
    except Exception:
        return None


async def on_message(message: discord.Message) -> None:
    guild = getattr(message, "guild", None)
    author = getattr(message, "author", None)
    if guild is None or author is None or bool(getattr(author, "bot", False)):
        return
    # Slash-command invocations and bot-command chatter are not chat XP.
    if not str(getattr(message, "content", "") or "").strip():
        return
    try:
        config = await get_guild_config(int(guild.id))
        settings = settings_from_config(config)
        if not settings.enabled:
            return
        member = author if isinstance(author, discord.Member) else _safe_get_member(guild, author.id)
        role_ids = [int(role.id) for role in getattr(member, "roles", None) or ()]
        channel_id = int(getattr(message.channel, "id", 0) or 0)
        if is_no_xp(settings, channel_id=channel_id, role_ids=role_ids):
            return
        multiplier = effective_multiplier(
            settings, channel_id=channel_id, role_ids=role_ids, now_ts=time.time(),
        )
        result = await award_message_xp(int(guild.id), int(author.id), multiplier=multiplier)
    except LevelingUnavailable:
        return
    except Exception as exc:  # never let leveling break message handling
        logger.warning("leveling award failed guild=%s: %s", guild.id, type(exc).__name__)
        return
    if result.awarded:
        # Weekly gains: earned XP only (staff corrections never land here).
        try:
            await record_weekly_gain(
                int(guild.id), int(author.id),
                amount=int(result.amount), day=datetime.now(timezone.utc).date(),
            )
        except Exception as exc:  # weekly board must never break XP
            logger.warning("weekly gain record failed guild=%s: %s", guild.id, type(exc).__name__)
        # Economy (G8) earns HERE and nowhere else: this one award is
        # the single earning event for both XP and currency, so the
        # XP cooldown / opt-out / enable switch govern currency too.
        # credit_for_xp_award itself checks the economy settings and
        # never raises for economy storage problems.
        try:
            from .economy_service import credit_for_xp_award

            await credit_for_xp_award(int(guild.id), int(author.id), config=config)
        except Exception as exc:  # currency must never break XP
            logger.warning("economy earn credit failed guild=%s: %s", guild.id, type(exc).__name__)
    if not result.awarded or result.new_level <= result.old_level:
        return
    if member is None:
        member = author if isinstance(author, discord.Member) else _safe_get_member(guild, author.id)
    granted: list[str] = []
    if member is not None:
        granted, _removed = await sync_reward_roles(member, settings, result.new_level)
    await _announce_level_up(message, member, settings, result, granted)
    # Automations (second-wave Slice 4): level_up rules react here,
    # after the announcement, best-effort — an automation failure
    # must never break leveling.
    if member is not None:
        try:
            from .automations_runtime import handle_level_up

            await handle_level_up(
                guild, member,
                channel=getattr(message, "channel", None),
                new_level=int(result.new_level),
            )
        except Exception as exc:
            logger.warning("automations level-up pass failed guild=%s: %s", guild.id, type(exc).__name__)


def install_leveling_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_leveling_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_message, "on_message")
    bot._dank_leveling_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "draw_announcement_text",
    "install_leveling_runtime",
    "on_message",
    "role_grant_blocker",
    "sync_reward_roles",
]
