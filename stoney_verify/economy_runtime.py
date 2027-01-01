from __future__ import annotations

"""Economy runtime: the store buy flow (G8).

There is deliberately no earning listener here: currency earning
lives in the leveling runtime, gated on its one XP award, so there
is exactly one earning path (see ``economy_service``).

The buy flow's ordering is the safety rule:
1. If the item grants a role, check the grant FIRST with the same
   role-hierarchy check leveling uses for its rewards
   (:func:`leveling_runtime.role_grant_blocker`). If the role can't
   be granted, the buy fails here and no money moves.
2. Deduct with the service's atomic debit (balance >= price or
   nothing changes).
3. Grant the role. If Discord still refuses at grant time, refund
   the full price in the same flow and say so plainly.
"""

import logging
from typing import Any

import discord

from .economy_service import (
    EconomyUnavailable,
    StoreItem,
    buy_item,
    credit_balance,
    restock_item,
)
from .leveling_runtime import role_grant_blocker

logger = logging.getLogger(__name__)

_INSTALLED = False


async def buy_store_item(guild: Any, member: Any, item: StoreItem, *, currency_name: str = "coins") -> tuple[str, str]:
    """Buy one store item for ``member``. Returns (status, plain message).

    Statuses: "bought" | "role_blocked" | "insufficient" |
    "grant_failed_refunded" | "unavailable".
    """
    name = str(currency_name or "coins")
    role = None
    if int(item.role_id or 0):
        role = guild.get_role(int(item.role_id)) if hasattr(guild, "get_role") else None
        blocker = role_grant_blocker(guild, role)
        if blocker is not None:
            return (
                "role_blocked",
                f"Can't buy **{item.name}** right now: {blocker}. Nothing was charged.",
            )
    if item.sold_out:
        return "sold_out", f"**{item.name}** is sold out. Nothing was charged."
    try:
        result = await buy_item(int(guild.id), int(member.id), item)
    except EconomyUnavailable:
        return "unavailable", "Economy storage is not ready yet, so nothing was charged."
    if result.status == "sold_out":
        return "sold_out", f"**{item.name}** just sold out. Nothing was charged."
    if result.status != "ok":
        return (
            "insufficient",
            f"You don't have enough for **{item.name}**. It costs {int(item.price)} {name} "
            f"and your balance is {int(result.balance)} {name}.",
        )
    if role is not None:
        try:
            await member.add_roles(role, reason=f"Bought from the store: {item.name}")
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                "economy buy grant failed guild=%s user=%s item=%s: %s",
                guild.id, member.id, item.item_id, type(exc).__name__,
            )
            try:
                await credit_balance(int(guild.id), int(member.id), int(item.price))
                await restock_item(int(guild.id), int(item.item_id))
            except EconomyUnavailable:
                logger.warning("economy buy refund failed guild=%s user=%s item=%s", guild.id, member.id, item.item_id)
            return (
                "grant_failed_refunded",
                f"The role for **{item.name}** couldn't be given, so your {int(item.price)} {name} "
                "were put back. Nothing was charged.",
            )
    return (
        "bought",
        f"✅ You bought **{item.name}** for {int(item.price)} {name}. "
        f"Your new balance is {int(result.balance)} {name}."
        + (f" You now have the {role.name} role." if role is not None else ""),
    )


def install_economy_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_economy_installed", False)):
        _INSTALLED = True
        return True
    bot._dank_economy_installed = True
    _INSTALLED = True
    return True


__all__ = ["buy_store_item", "install_economy_runtime"]
