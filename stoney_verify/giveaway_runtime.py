from __future__ import annotations

"""Giveaway runtime: the Enter button, the timed draw, and restart
reconcile (G7).

* The entry message carries one persistent **Enter** button
  (``dank:giveaway:enter:<id>``). The view is registered with
  ``bot.add_view(..., message_id=...)`` when the giveaway is created
  and again for every still-active giveaway when the worker starts,
  so presses keep working across restarts. Every press answers
  visibly: entered / already entered / missing role / ended / bot.
* A background worker follows the codebase's existing worker pattern
  (see ``analytics_runtime``): every 30 seconds it draws every active
  giveaway whose end time has passed. The first pass runs at startup,
  which is the restart reconcile — a giveaway that ended while the
  bot was down is drawn then, never lost.
* Ending is an atomic claim in the service layer, so the worker, an
  end-early press, and the reconcile can never draw the same
  giveaway twice. Winners are announced in the giveaway's channel
  with user mentions only — never @everyone or @here.

Deepening Slice 4 (2026-12-31): entry also enforces the giveaway's
ignored roles and minimum Dank level; the draw applies bonus-entry
weights from the roles entrants hold at draw time; winners get the
optional winner role and a DM (a closed DM or an ungrantable role is
skipped quietly — the channel announcement always happens); and the
worker starts scheduled giveaways when their start time arrives
(atomic start claim, then the entry message is posted).
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import discord

from .giveaway_service import (
    STATUS_ACTIVE,
    STATUS_ENDED,
    Giveaway,
    GiveawayUnavailable,
    add_entry,
    claim_start,
    due_giveaways,
    due_starts,
    entry_decision,
    entry_weight,
    finish_giveaway,
    get_giveaway,
    has_entry,
    list_entries,
    list_giveaways,
    pick_winners,
    pick_winners_weighted,
    replace_winners,
    set_message_id,
)

logger = logging.getLogger(__name__)

_INSTALLED = False
_TASK: asyncio.Task[None] | None = None
_BOT: Any = None
TICK_SECONDS = 30
ENTER_CUSTOM_ID_PREFIX = "dank:giveaway:enter:"


def enter_custom_id(giveaway_id: int) -> str:
    return f"{ENTER_CUSTOM_ID_PREFIX}{int(giveaway_id)}"


def _add_edited_field(embed: discord.Embed, giveaway: Giveaway) -> None:
    """The last edit, shown on the entry message. Own builder
    section so the main embed builder stays within the mobile
    field cap (same split as the panel builders)."""
    if giveaway.edit_history:
        last = giveaway.edit_history[-1]
        embed.add_field(
            name="Edited",
            value="; ".join(str(c) for c in (last.get("changes") or []))[:1024] or "Edited by a manager.",
            inline=False,
        )


def winner_mentions(winners: Any) -> str:
    return ", ".join(f"<@{int(w)}>" for w in winners) if winners else ""


def build_giveaway_embed(giveaway: Giveaway, entry_count: int) -> discord.Embed:
    ended = giveaway.status == STATUS_ENDED
    description = f"**{giveaway.prize}**"
    if giveaway.required_role_id:
        description += f"\nYou need the <@&{int(giveaway.required_role_id)}> role to enter."
    if giveaway.ignored_role_ids:
        mentions = ", ".join(f"<@&{int(r)}>" for r in giveaway.ignored_role_ids)
        description += f"\nMembers with {mentions} can't enter this one."
    if giveaway.min_level:
        description += f"\nYou need to be at least **level {int(giveaway.min_level)}** in this server to enter."
    if giveaway.bonus_entries:
        parts = ", ".join(
            f"<@&{int(role_id)}> +{int(bonus)}"
            for role_id, bonus in sorted(giveaway.bonus_entries.items())
        )
        description += f"\nBonus entries: {parts} (extra chances in the draw)."
    if giveaway.winner_role_id:
        description += f"\nWinners also get the <@&{int(giveaway.winner_role_id)}> role."
    embed = discord.Embed(
        title="🎉 Giveaway" + (" — ended" if ended else ""),
        description=description,
        color=discord.Color.greyple() if ended else discord.Color.green(),
    )
    ends = giveaway.ends_at
    when = f"<t:{int(ends.timestamp())}:R>" if isinstance(ends, datetime) else "soon"
    embed.add_field(name="Winners", value=str(int(giveaway.winner_count)), inline=True)
    embed.add_field(name="Entries", value=str(int(entry_count)), inline=True)
    embed.add_field(name="Ends" if not ended else "Ended", value=when, inline=True)
    _add_edited_field(embed, giveaway)
    if ended:
        mentions = winner_mentions(giveaway.winners)
        embed.add_field(
            name="Winner" if len(giveaway.winners) == 1 else "Winners",
            value=mentions or "No entries, so no winner this time.",
            inline=False,
        )
    embed.set_footer(text="Press Enter once to join. One entry per member.")
    return embed


class GiveawayEnterView(discord.ui.View):
    """Persistent Enter button for one giveaway's entry message."""

    def __init__(self, giveaway_id: int, *, ended: bool = False) -> None:
        super().__init__(timeout=None)
        self.giveaway_id = int(giveaway_id)
        button = discord.ui.Button(
            label="Enter",
            emoji="🎉",
            style=discord.ButtonStyle.success,
            custom_id=enter_custom_id(giveaway_id),
            disabled=bool(ended),
        )
        button.callback = self._on_enter  # type: ignore[method-assign]
        self.add_item(button)

    async def _on_enter(self, interaction: discord.Interaction) -> None:
        await handle_enter(interaction, self.giveaway_id)


async def handle_enter(interaction: Any, giveaway_id: int) -> str:
    """One Enter press. Always answers visibly; returns the reason."""
    async def _answer(text: str) -> None:
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.response.send_message(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            pass

    user = interaction.user
    try:
        giveaway = await get_giveaway(int(giveaway_id))
    except GiveawayUnavailable:
        await _answer("Giveaway storage is not ready yet, so entries are closed right now.")
        return "unavailable"
    member_roles = [int(r.id) for r in (getattr(user, "roles", None) or []) if getattr(r, "id", None)]
    already = False
    if giveaway is not None and giveaway.status == STATUS_ACTIVE:
        try:
            already = await has_entry(giveaway.giveaway_id, int(user.id))
        except GiveawayUnavailable:
            already = False
    member_level: Optional[int] = None
    if giveaway is not None and giveaway.min_level:
        member_level = await _member_level(int(giveaway.guild_id), int(user.id))
    decision = entry_decision(
        status=giveaway.status if giveaway is not None else None,
        is_bot=bool(getattr(user, "bot", False)),
        required_role_id=giveaway.required_role_id if giveaway is not None else 0,
        member_role_ids=member_roles,
        already_entered=already,
        ignored_role_ids=giveaway.ignored_role_ids if giveaway is not None else (),
        min_level=giveaway.min_level if giveaway is not None else 0,
        member_level=member_level,
    )
    if not decision.allowed:
        await _answer(decision.message)
        return decision.reason
    try:
        added = await add_entry(giveaway.giveaway_id, int(giveaway.guild_id), int(user.id))
    except GiveawayUnavailable:
        await _answer("Giveaway storage is not ready yet, so entries are closed right now.")
        return "unavailable"
    if not added:  # lost a race with a double-press: still one entry
        await _answer("You're already entered in this giveaway.")
        return "already_entered"
    await _answer(decision.message)
    return "entered"


async def _member_level(guild_id: int, user_id: int) -> Optional[int]:
    """The member's Dank level, or None when leveling has no row for
    them (or its storage is unreachable) — entry_decision treats None
    as below any minimum, so a level-gated giveaway fails closed
    rather than waving everyone through."""
    try:
        from .leveling_service import get_member, level_for_xp

        row = await get_member(int(guild_id), int(user_id))
    except Exception:
        return None
    if not row:
        return None
    return level_for_xp(int(row.get("xp") or 0))


def _allowed_winner_mentions() -> discord.AllowedMentions:
    # Winners are pinged by user mention only — never @everyone/@here/roles.
    return discord.AllowedMentions(everyone=False, users=True, roles=False, replied_user=False)


async def _announce(bot: Any, giveaway: Giveaway, *, rerolled: bool = False) -> None:
    guild = bot.get_guild(int(giveaway.guild_id)) if hasattr(bot, "get_guild") else None
    channel = guild.get_channel(int(giveaway.channel_id)) if guild is not None else None
    if channel is None:
        return
    mentions = winner_mentions(giveaway.winners)
    if giveaway.winners:
        text = (
            f"🎉 {'New winners' if rerolled else 'Giveaway over'} for **{giveaway.prize}**! "
            f"Winner{'s' if len(giveaway.winners) != 1 else ''}: {mentions}"
        )
    else:
        text = f"🎉 Giveaway over for **{giveaway.prize}** — no one entered, so there is no winner this time."
    try:
        await channel.send(text, allowed_mentions=_allowed_winner_mentions())
    except Exception as exc:
        logger.warning("giveaway announce failed guild=%s giveaway=%s: %s", giveaway.guild_id, giveaway.giveaway_id, type(exc).__name__)
    # Mark the entry message ended and disable its button.
    if giveaway.message_id:
        try:
            message = await channel.fetch_message(int(giveaway.message_id))
            entries = await list_entries(giveaway.giveaway_id)
            await message.edit(
                embed=build_giveaway_embed(giveaway, len(entries)),
                view=GiveawayEnterView(giveaway.giveaway_id, ended=True),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            pass  # a deleted entry message must not block the draw
    await _apply_winner_extras(bot, giveaway)


async def _apply_winner_extras(bot: Any, giveaway: Giveaway) -> None:
    """Winner follow-through: grant the winner role and DM the win.

    Every step is best-effort and quiet: a member who left, a role the
    bot can't grant, or a closed DM never blocks the announcement
    that already happened in the channel."""
    if not giveaway.winners:
        return
    guild = bot.get_guild(int(giveaway.guild_id)) if hasattr(bot, "get_guild") else None
    if guild is None:
        return
    role = None
    if giveaway.winner_role_id:
        get_role = getattr(guild, "get_role", None)
        role = get_role(int(giveaway.winner_role_id)) if callable(get_role) else None
    for winner_id in giveaway.winners:
        get_member = getattr(guild, "get_member", None)
        member = get_member(int(winner_id)) if callable(get_member) else None
        if member is None:
            continue
        if role is not None:
            try:
                await member.add_roles(role, reason="Giveaway winner")
            except Exception as exc:
                logger.warning("giveaway winner role failed guild=%s giveaway=%s: %s", giveaway.guild_id, giveaway.giveaway_id, type(exc).__name__)
        if giveaway.dm_winners:
            try:
                await member.send(
                    f"🎉 You won **{giveaway.prize}** in {guild.name}! "
                    "The host will follow up in the server."
                )
            except Exception:
                pass  # DMs closed — the channel announcement already named them


def _pick_for_draw(bot: Any, giveaway: Giveaway, entries: list[int], *, exclude: Any = ()) -> list[int]:
    """Pick winners for one draw, applying bonus-entry weights from
    the roles entrants hold right now when the giveaway has any.
    Members the bot can't see weigh the plain 1 — never 0."""
    if not giveaway.bonus_entries:
        return pick_winners(entries, giveaway.winner_count, exclude=exclude)
    weights: dict[int, int] = {}
    guild = bot.get_guild(int(giveaway.guild_id)) if bot is not None and hasattr(bot, "get_guild") else None
    get_member = getattr(guild, "get_member", None) if guild is not None else None
    for user_id in entries:
        member = get_member(int(user_id)) if callable(get_member) else None
        role_ids = [int(r.id) for r in (getattr(member, "roles", None) or []) if getattr(r, "id", None)]
        weights[int(user_id)] = entry_weight(giveaway.bonus_entries, role_ids)
    return pick_winners_weighted(entries, giveaway.winner_count, weights, exclude=exclude)


async def draw_giveaway(bot: Any, giveaway_id: int) -> Optional[Giveaway]:
    """Draw one active giveaway now (timed end, end-early, reconcile).

    Returns the finished giveaway, or None when it was already ended
    or could not be drawn — the atomic finish claim means exactly one
    caller ever announces a given draw."""
    try:
        giveaway = await get_giveaway(int(giveaway_id))
        if giveaway is None or giveaway.status != STATUS_ACTIVE:
            return None
        entries = await list_entries(giveaway.giveaway_id)
        winners = _pick_for_draw(bot, giveaway, entries)
        finished = await finish_giveaway(giveaway.giveaway_id, winners)
    except GiveawayUnavailable:
        return None
    if finished is None:
        return None
    await _announce(bot, finished)
    return finished


async def reroll_giveaway(bot: Any, giveaway_id: int) -> Optional[Giveaway]:
    """Draw fresh winners for a finished giveaway (see the service
    docstring for the previous-winner rule)."""
    try:
        giveaway = await get_giveaway(int(giveaway_id))
        if giveaway is None or giveaway.status != STATUS_ENDED:
            return None
        entries = await list_entries(giveaway.giveaway_id)
        if not entries:
            return giveaway
        winners = _pick_for_draw(bot, giveaway, entries, exclude=giveaway.winners)
        updated = await replace_winners(giveaway.giveaway_id, winners)
    except GiveawayUnavailable:
        return None
    if updated is None:
        return None
    await _announce(bot, updated, rerolled=True)
    return updated


async def start_due_giveaways(bot: Any) -> int:
    """Start every scheduled giveaway whose start time has arrived:
    claim the start atomically, post its entry message, and record
    the message so Enter presses and the end-of-giveaway edit work
    exactly like an immediately-created giveaway."""
    try:
        due = await due_starts(datetime.now(timezone.utc))
    except GiveawayUnavailable:
        return 0
    started = 0
    for scheduled in due:
        try:
            giveaway = await claim_start(scheduled.giveaway_id)
        except GiveawayUnavailable:
            return started
        if giveaway is None:
            continue  # another pass claimed this start first
        guild = bot.get_guild(int(giveaway.guild_id)) if hasattr(bot, "get_guild") else None
        channel = guild.get_channel(int(giveaway.channel_id)) if guild is not None else None
        if channel is None:
            logger.warning("giveaway start: channel missing guild=%s giveaway=%s", giveaway.guild_id, giveaway.giveaway_id)
            continue
        try:
            message = await channel.send(
                embed=build_giveaway_embed(giveaway, 0),
                view=GiveawayEnterView(giveaway.giveaway_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as exc:
            logger.warning("giveaway start post failed guild=%s giveaway=%s: %s", giveaway.guild_id, giveaway.giveaway_id, type(exc).__name__)
            continue
        try:
            await set_message_id(giveaway.giveaway_id, int(message.id))
            bot.add_view(GiveawayEnterView(giveaway.giveaway_id), message_id=int(message.id))
        except Exception:
            pass
        started += 1
    return started


async def reconcile_due_giveaways(bot: Any) -> int:
    """Draw every giveaway whose end time has passed. Runs on the
    worker's first pass at startup (the restart reconcile) and on
    every tick after that. Returns how many were drawn."""
    try:
        due = await due_giveaways(datetime.now(timezone.utc))
    except GiveawayUnavailable:
        return 0
    drawn = 0
    for giveaway in due:
        if await draw_giveaway(bot, giveaway.giveaway_id) is not None:
            drawn += 1
    return drawn


async def register_active_views(bot: Any) -> int:
    """Re-register Enter views for active giveaways after a restart,
    so their buttons keep working. Best effort per giveaway."""
    count = 0
    # Walk the bot's guilds so no cross-guild scan helper is needed.
    for guild in list(getattr(bot, "guilds", []) or []):
        try:
            active = await list_giveaways(int(guild.id), status=STATUS_ACTIVE, limit=50)
        except GiveawayUnavailable:
            continue
        except Exception:
            continue
        for giveaway in active:
            if giveaway.message_id:
                try:
                    bot.add_view(GiveawayEnterView(giveaway.giveaway_id), message_id=int(giveaway.message_id))
                    count += 1
                except Exception:
                    pass
    return count


async def _worker(bot: Any) -> None:
    await start_due_giveaways(bot)  # starts that fell due while down
    await reconcile_due_giveaways(bot)  # startup reconcile first
    await register_active_views(bot)
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            await start_due_giveaways(bot)
            await reconcile_due_giveaways(bot)
        except Exception as exc:  # the draw loop must never die silently
            logger.warning("giveaway worker pass failed: %s", type(exc).__name__)


def start_giveaway_worker(bot: Any) -> bool:
    global _TASK, _BOT
    _BOT = bot
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker(bot))
    except RuntimeError:
        return False
    return True


def install_giveaway_runtime(bot: Any) -> bool:
    global _INSTALLED, _BOT
    _BOT = bot
    if _INSTALLED or bool(getattr(bot, "_dank_giveaways_installed", False)):
        _INSTALLED = True
        return True
    bot._dank_giveaways_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "ENTER_CUSTOM_ID_PREFIX", "GiveawayEnterView", "build_giveaway_embed",
    "draw_giveaway", "enter_custom_id", "handle_enter",
    "install_giveaway_runtime", "reconcile_due_giveaways",
    "register_active_views", "reroll_giveaway", "start_due_giveaways",
    "start_giveaway_worker",
    "winner_mentions",
]
