from __future__ import annotations

"""Member recovery runtime (deepening Slice 7, 2026-12-31).

Two additive listeners:

* ``on_member_remove`` — save the departing member's role ids into
  the role-snapshot store (bots skipped). This runs whether or not
  re-apply is on: the save is what makes a later rejoin restorable,
  and the panel copy says roles are saved when a member leaves.
* ``on_member_join`` — when the guild's re-apply toggle is on and a
  snapshot exists, hand back the saved roles that still exist, are
  not managed, are not @everyone, and sit below the bot's top role.
  Anything else is skipped and logged, never forced.

Neither listener may break join/leave handling: failures are
swallowed after a warning.
"""

import logging
from typing import Any

import discord

from .guild_config import get_guild_config
from .services import member_role_snapshot_service as snapshots

logger = logging.getLogger(__name__)

_INSTALLED = False


def _role_blocker(guild: Any, role: Any) -> str | None:
    """None when the bot may grant ``role``; otherwise the plain reason."""
    if role is None:
        return "that role no longer exists"
    if int(getattr(role, "id", 0)) == int(getattr(guild, "id", 0)):
        return "the @everyone role cannot be re-applied"
    if bool(getattr(role, "managed", False)):
        return "that role is managed by an integration"
    me = getattr(guild, "me", None)
    top = getattr(me, "top_role", None)
    if top is None or not (top > role):
        return "the bot's top role is not above that role"
    return None


async def on_member_remove(member: discord.Member) -> None:
    guild = getattr(member, "guild", None)
    if guild is None or bool(getattr(member, "bot", False)):
        return
    try:
        role_ids = [int(role.id) for role in getattr(member, "roles", None) or ()]
        await snapshots.save_roles(int(guild.id), int(member.id), role_ids)
    except snapshots.MemberRoleSnapshotUnavailable:
        return
    except Exception as exc:  # never let recovery break member handling
        logger.warning("role snapshot save failed guild=%s: %s", guild.id, type(exc).__name__)


async def on_member_join(member: discord.Member) -> None:
    guild = getattr(member, "guild", None)
    if guild is None or bool(getattr(member, "bot", False)):
        return
    try:
        config = await get_guild_config(int(guild.id))
        if not snapshots.role_reapply_enabled(config):
            return
        saved = await snapshots.fetch_roles(int(guild.id), int(member.id))
        if not saved:
            return
        held = {int(role.id) for role in getattr(member, "roles", None) or ()}
        for role_id in saved:
            if int(role_id) in held:
                continue
            role = guild.get_role(int(role_id))
            blocker = _role_blocker(guild, role)
            if blocker is not None:
                logger.warning(
                    "role re-apply skipped guild=%s user=%s role=%s: %s",
                    guild.id, member.id, role_id, blocker,
                )
                continue
            try:
                await member.add_roles(role, reason="Role re-apply on rejoin (saved at departure)")
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning(
                    "role re-apply failed guild=%s user=%s role=%s: %s",
                    guild.id, member.id, role_id, type(exc).__name__,
                )
    except snapshots.MemberRoleSnapshotUnavailable:
        return
    except Exception as exc:  # never let recovery break member handling
        logger.warning("role re-apply failed guild=%s: %s", guild.id, type(exc).__name__)


def install_member_recovery_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_member_recovery_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_member_remove, "on_member_remove")
    bot.add_listener(on_member_join, "on_member_join")
    bot._dank_member_recovery_installed = True
    _INSTALLED = True
    return True


__all__ = ["install_member_recovery_runtime", "on_member_join", "on_member_remove"]
