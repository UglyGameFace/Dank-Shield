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

import logging
import time
from datetime import datetime, timezone
from typing import Any

import discord

from .guild_config import get_guild_config, upsert_guild_config
from .leveling_service import (
    SETTINGS_KEY,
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
    text, updated_settings = announce_message_for(
        settings, user_mention=author.mention, level=result.new_level,
        server_name=str(getattr(message.guild, "name", "this server")),
    )
    if updated_settings is not None:
        # A pack message was drawn: persist the advanced shuffle-bag
        # through the one config write path so the rotation survives
        # restarts. Best-effort — a failed save must never cost the
        # announcement itself.
        try:
            await upsert_guild_config(
                int(message.guild.id),
                {SETTINGS_KEY: settings_payload(updated_settings)},
            )
        except Exception as exc:
            logger.warning(
                "leveling announce pack save failed guild=%s: %s",
                message.guild.id, type(exc).__name__,
            )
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


def install_leveling_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_leveling_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_message, "on_message")
    bot._dank_leveling_installed = True
    _INSTALLED = True
    return True


__all__ = ["install_leveling_runtime", "on_message", "role_grant_blocker", "sync_reward_roles"]
