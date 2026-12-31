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
"""

import logging
from typing import Any

import discord

from .guild_config import get_guild_config
from .leveling_service import (
    LevelingUnavailable,
    award_message_xp,
    rewards_due,
    settings_from_config,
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


async def _grant_rewards(member: Any, settings: Any, result: Any) -> list[str]:
    granted: list[str] = []
    for _level, role_id in rewards_due(result.old_level, result.new_level, settings.rewards):
        role = member.guild.get_role(int(role_id))
        blocker = role_grant_blocker(member.guild, role)
        if blocker is not None:
            logger.warning(
                "leveling reward skipped guild=%s user=%s role=%s: %s",
                member.guild.id, member.id, role_id, blocker,
            )
            continue
        if role in member.roles:
            continue
        try:
            await member.add_roles(role, reason=f"Level {_level} reward")
            granted.append(role.name)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                "leveling reward failed guild=%s user=%s role=%s: %s",
                member.guild.id, member.id, role_id, type(exc).__name__,
            )
    return granted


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
        result = await award_message_xp(int(guild.id), int(author.id))
    except LevelingUnavailable:
        return
    except Exception as exc:  # never let leveling break message handling
        logger.warning("leveling award failed guild=%s: %s", guild.id, type(exc).__name__)
        return
    if result.awarded:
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
    member = author if isinstance(author, discord.Member) else guild.get_member(int(author.id))
    granted: list[str] = []
    if member is not None:
        granted = await _grant_rewards(member, settings, result)
    text = f"🎉 {author.mention} reached **Level {result.new_level}**!"
    if granted:
        text += f" New role: **{', '.join(granted)}**."
    try:
        await message.channel.send(text, allowed_mentions=discord.AllowedMentions(users=[author]))
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("leveling announce failed guild=%s channel=%s", guild.id, getattr(message.channel, "id", "?"))


def install_leveling_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_leveling_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_message, "on_message")
    bot._dank_leveling_installed = True
    _INSTALLED = True
    return True


__all__ = ["install_leveling_runtime", "on_message", "role_grant_blocker"]
