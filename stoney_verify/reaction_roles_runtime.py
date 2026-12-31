from __future__ import annotations

"""Reaction-roles runtime: raw reaction listeners (G9).

Uses RAW reaction events, so bindings work on messages sent before
the bot restarted and on messages that are not in cache — the payload
already carries guild / channel / message / user / emoji, which is
everything a binding needs.

Rules, all silent for the member (a reaction that can't be honoured
is logged and skipped, never a DM or a channel post):

* bots are ignored, and so are DMs (no guild on the payload);
* the role must still exist — a deleted role makes the binding inert;
* Discord hierarchy is strict: managed/integration roles and roles
  at or above the bot's own top role are never granted or removed;
* a lock role (when the message's bindings set one) must already be
  held by the member before a grant;
* unique mode: granting one role from a message's set first removes
  the member's other roles from that same message's set (each removal
  still hierarchy-checked on its own).

Every failure is swallowed after a warning: reaction roles must never
break other event handling.
"""

import logging
from typing import Any, Optional

from .guild_config import get_guild_config
from .reaction_roles_service import (
    ReactionRoleBinding,
    bindings_for_message,
    bindings_from_config,
    find_binding,
    hierarchy_block_reason,
    lock_satisfied,
)

logger = logging.getLogger(__name__)

_INSTALLED = False


def _role_ids(member: Any) -> set[int]:
    ids: set[int] = set()
    for role in getattr(member, "roles", []) or []:
        try:
            ids.add(int(getattr(role, "id", 0) or 0))
        except (TypeError, ValueError):
            continue
    ids.discard(0)
    return ids


def _hierarchy_block(guild: Any, role: Any) -> str:
    me = getattr(guild, "me", None)
    top = getattr(me, "top_role", None) if me is not None else None
    if top is None:
        return "hierarchy"  # cannot prove reach — refuse rather than guess
    return hierarchy_block_reason(
        role_managed=bool(getattr(role, "managed", False)),
        role_position=int(getattr(role, "position", 0) or 0),
        bot_top_position=int(getattr(top, "position", 0) or 0),
    )


async def _resolve_member(guild: Any, user_id: int, payload: Any) -> Optional[Any]:
    member = getattr(payload, "member", None)
    if member is not None and int(getattr(member, "id", 0) or 0) == int(user_id):
        return member
    if hasattr(guild, "get_member"):
        member = guild.get_member(int(user_id))
        if member is not None:
            return member
    fetch = getattr(guild, "fetch_member", None)
    if fetch is not None:
        try:
            return await fetch(int(user_id))
        except Exception:
            return None
    return None


async def apply_reaction_role(bot: Any, payload: Any, *, added: bool) -> str:
    """One raw-reaction pass. Returns a short outcome string:
    "grant" / "remove" / "skip:<reason>". Never raises."""
    guild_id = getattr(payload, "guild_id", None)
    if guild_id is None:
        return "skip:dm"
    try:
        config = await get_guild_config(int(guild_id))
    except Exception:
        return "skip:config"
    bindings = bindings_from_config(config)
    if not bindings:
        return "skip:no_bindings"
    binding = find_binding(bindings, int(getattr(payload, "message_id", 0) or 0), getattr(payload, "emoji", ""))
    if binding is None:
        return "skip:no_binding"
    guild = bot.get_guild(int(guild_id)) if hasattr(bot, "get_guild") else None
    if guild is None:
        return "skip:no_guild"
    user_id = int(getattr(payload, "user_id", 0) or 0)
    if not user_id:
        return "skip:no_user"
    member = await _resolve_member(guild, user_id, payload)
    if member is None:
        return "skip:no_member"
    if bool(getattr(member, "bot", False)):
        return "skip:bot"
    role = guild.get_role(int(binding.role_id)) if hasattr(guild, "get_role") else None
    if role is None:
        return "skip:role_gone"  # binding is inert until the role exists again
    block = _hierarchy_block(guild, role)
    if block:
        logger.warning(
            "reaction role %s skipped guild=%s role=%s reason=%s",
            "grant" if added else "remove", guild_id, binding.role_id, block,
        )
        return f"skip:{block}"
    held = _role_ids(member)
    if added:
        if not lock_satisfied(held, binding):
            return "skip:locked"
        if int(binding.role_id) in held:
            return "skip:already_has"
        if binding.unique:
            for other in bindings_for_message(bindings, int(binding.message_id)):
                if int(other.role_id) == int(binding.role_id) or int(other.role_id) not in held:
                    continue
                other_role = guild.get_role(int(other.role_id))
                if other_role is None or _hierarchy_block(guild, other_role):
                    continue
                try:
                    await member.remove_roles(other_role, reason="Dank Shield reaction role (unique choice)")
                except Exception as exc:
                    logger.warning("reaction role unique-remove failed guild=%s: %s", guild_id, type(exc).__name__)
        try:
            await member.add_roles(role, reason="Dank Shield reaction role")
        except Exception as exc:
            logger.warning("reaction role grant failed guild=%s: %s", guild_id, type(exc).__name__)
            return "skip:error"
        return "grant"
    # Reaction removed: take the role away (lock does not gate removal —
    # a member must always be able to give a reaction role back).
    if int(binding.role_id) not in held:
        return "skip:not_held"
    try:
        await member.remove_roles(role, reason="Dank Shield reaction role removed")
    except Exception as exc:
        logger.warning("reaction role remove failed guild=%s: %s", guild_id, type(exc).__name__)
        return "skip:error"
    return "remove"


async def on_raw_reaction_add(bot: Any, payload: Any) -> None:
    try:
        await apply_reaction_role(bot, payload, added=True)
    except Exception as exc:  # never break other event handling
        logger.warning("reaction role add failed: %s", type(exc).__name__)


async def on_raw_reaction_remove(bot: Any, payload: Any) -> None:
    try:
        await apply_reaction_role(bot, payload, added=False)
    except Exception as exc:
        logger.warning("reaction role remove failed: %s", type(exc).__name__)


def _add_listener(bot: Any, name: str, handler: Any) -> None:
    async def _wrapper(payload: Any, _handler: Any = handler, _bot: Any = bot) -> None:
        await _handler(_bot, payload)

    _wrapper.__name__ = f"reaction_roles_{name}"
    bot.add_listener(_wrapper, name)


def install_reaction_roles_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_reaction_roles_installed", False)):
        _INSTALLED = True
        return True
    _add_listener(bot, "on_raw_reaction_add", on_raw_reaction_add)
    _add_listener(bot, "on_raw_reaction_remove", on_raw_reaction_remove)
    bot._dank_reaction_roles_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "apply_reaction_role",
    "install_reaction_roles_runtime",
    "on_raw_reaction_add",
    "on_raw_reaction_remove",
]
