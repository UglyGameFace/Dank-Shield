from __future__ import annotations

"""Giveaways inside /dank giveaways (G7).

Panel path (depth <= 3 from /dank): /dank giveaways panel -> buttons
to create a giveaway (a short form), end one early, or reroll a
finished one. Creating posts the entry message — with its Enter
button — in the channel the panel was opened in. Anyone can press
Enter on that message; only server managers can create, end, or
reroll giveaways.

Plain words throughout, including the reroll rule: a reroll picks new
winners from the same entries and leaves the last winners out when
there are enough other entries to fill every winner slot; if there
are not, the last winners stay in the draw.
"""

from datetime import datetime, timezone
from typing import Any

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.ui.picker import DankPickerView, make_choice
from stoney_verify.giveaway_runtime import (
    GiveawayEnterView,
    build_giveaway_embed,
    draw_giveaway,
    install_giveaway_runtime,
    reroll_giveaway,
)
from stoney_verify.giveaway_service import (
    MAX_WINNERS,
    STATUS_ACTIVE,
    Giveaway,
    GiveawayUnavailable,
    clean_prize,
    clamp_winner_count,
    count_entries,
    create_giveaway,
    ends_at_from_now,
    get_giveaway,
    list_giveaways,
    parse_duration_minutes,
    parse_role_id,
    set_message_id,
)

_REGISTERED = False
giveaways_group = app_commands.Group(name="giveaways", description="Giveaways: post a prize, members enter with one press, winners are drawn for you.")


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


def _giveaway_line(giveaway: Giveaway, entries: int | None = None) -> str:
    ends = giveaway.ends_at
    when = f"<t:{int(ends.timestamp())}:R>" if isinstance(ends, datetime) else ""
    if giveaway.status == STATUS_ACTIVE:
        count = f" · {entries} entr{'y' if entries == 1 else 'ies'}" if entries is not None else ""
        return f"🎉 **{giveaway.prize}** — {giveaway.winner_count} winner(s){count} · ends {when}"
    winners = ", ".join(f"<@{int(w)}>" for w in giveaway.winners) or "no entries"
    return f"✅ **{giveaway.prize}** — winner(s): {winners}"


async def _panel_embed(guild: discord.Guild, guild_id: int) -> discord.Embed:
    embed = discord.Embed(
        title="🎉 Giveaways",
        description=(
            "A server manager creates a giveaway here, and the entry message is posted "
            "in the channel this panel was opened in. Members press **Enter** once to join — "
            "one entry each, and bots can't enter. When the time runs out, winners are "
            "drawn at random from the entries and announced in that channel.\n\n"
            "**Reroll rule:** a reroll picks new winners from the same entries and leaves "
            "the last winners out when there are enough other entries to fill every winner "
            "slot. If there are not, the last winners stay in the draw."
        ),
        color=discord.Color.green(),
    )
    try:
        active = await list_giveaways(guild_id, status=STATUS_ACTIVE, limit=5)
        finished = await list_giveaways(guild_id, status="ended", limit=5)
    except GiveawayUnavailable:
        embed.add_field(name="Storage", value="Giveaway storage is not ready yet, so giveaways can't run right now.", inline=False)
        return embed
    if active:
        lines = []
        for giveaway in active:
            try:
                entries = await count_entries(giveaway.giveaway_id)
            except GiveawayUnavailable:
                entries = None
            lines.append(_giveaway_line(giveaway, entries))
        embed.add_field(name="Running now", value="\n".join(lines)[:1024], inline=False)
    else:
        embed.add_field(name="Running now", value="No giveaway is running. A server manager can start one below.", inline=False)
    if finished:
        embed.add_field(name="Finished lately", value="\n".join(_giveaway_line(g) for g in finished)[:1024], inline=False)
    return embed


class CreateGiveawayModal(discord.ui.Modal, title="Create a giveaway"):
    prize = discord.ui.TextInput(label="Prize", max_length=200, required=True, placeholder="e.g. Nitro for a month")
    duration = discord.ui.TextInput(label="How long? (e.g. 90, 2h, 1d)", max_length=10, required=True, placeholder="2h")
    winners = discord.ui.TextInput(label=f"How many winners? (1–{MAX_WINNERS})", max_length=3, required=True, default="1")
    required_role = discord.ui.TextInput(label="Required role ID (optional)", max_length=25, required=False, placeholder="Leave blank if anyone can enter")

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        prize = clean_prize(str(self.prize.value))
        if not prize:
            return await _reply(interaction, "Give the giveaway a prize first.")
        minutes = parse_duration_minutes(str(self.duration.value))
        if minutes is None:
            return await _reply(interaction, "That time didn't parse. Use minutes like 90, or 2h, or 1d.")
        role_id = parse_role_id(str(self.required_role.value))
        if role_id is None:
            return await _reply(interaction, "That role ID didn't parse. Paste the role's numbers only, or leave it blank.")
        if role_id and interaction.guild.get_role(int(role_id)) is None:
            return await _reply(interaction, "That role isn't in this server. Check the ID and try again.")
        channel = interaction.channel
        if channel is None or not hasattr(channel, "send"):
            return await _reply(interaction, "Open the panel in the channel where the giveaway should be posted.")
        try:
            giveaway = await create_giveaway(
                interaction.guild.id, int(channel.id), int(interaction.user.id),
                prize, clamp_winner_count(str(self.winners.value)), int(role_id or 0),
                ends_at_from_now(minutes),
            )
        except GiveawayUnavailable:
            return await _reply(interaction, "Giveaway storage is not ready yet, so this giveaway wasn't created.")
        try:
            message = await channel.send(
                embed=build_giveaway_embed(giveaway, 0),
                view=GiveawayEnterView(giveaway.giveaway_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            return await _reply(interaction, "The giveaway was saved but the entry message couldn't be posted in this channel. Check my permissions here.")
        try:
            await set_message_id(giveaway.giveaway_id, int(message.id))
            bot = getattr(interaction, "client", None)
            if bot is not None and hasattr(bot, "add_view"):
                bot.add_view(GiveawayEnterView(giveaway.giveaway_id), message_id=int(message.id))
        except GiveawayUnavailable:
            pass
        await _reply(interaction, f"✅ Giveaway posted in {channel.mention}: **{prize}** — it ends <t:{int(giveaway.ends_at.timestamp())}:R>.")


def _giveaway_pick_view(*, owner_id: int, action: str, giveaways: list[Giveaway]) -> DankPickerView:
    """The house picker listing giveaways for an End or Reroll press."""

    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage giveaways.")
        giveaway_id = int(value)
        bot = getattr(interaction, "client", None)
        if action == "end":
            finished = await draw_giveaway(bot, giveaway_id)
            if finished is None:
                return await _reply(interaction, "That giveaway already ended, or it couldn't be drawn.")
            winners = ", ".join(f"<@{int(w)}>" for w in finished.winners) or "no entries, so no winner"
            return await _reply(interaction, f"✅ Giveaway ended early: **{finished.prize}** — winner(s): {winners}.")
        updated = await reroll_giveaway(bot, giveaway_id)
        if updated is None:
            return await _reply(interaction, "That giveaway couldn't be rerolled.")
        if not updated.winners:
            return await _reply(interaction, f"**{updated.prize}** had no entries, so there is no winner to reroll.")
        winners = ", ".join(f"<@{int(w)}>" for w in updated.winners)
        return await _reply(interaction, f"✅ Rerolled **{updated.prize}** — new winner(s): {winners}.")

    choices = [
        make_choice(
            g.prize or "Giveaway",
            str(g.giveaway_id),
            description=("Ends " + g.ends_at.strftime("%b %d %H:%M UTC")) if action == "end" and isinstance(g.ends_at, datetime) else ("Reroll this giveaway" if action == "reroll" else "End this giveaway now"),
            emoji="🎉",
        )
        for g in giveaways[:25]
    ]
    return DankPickerView(
        author_id=int(owner_id),
        choices=choices,
        on_pick=_picked,
        custom_id=f"dank:giveaways:pick:{action}",
        placeholder="Pick a giveaway…",
        title="Giveaways",
        timeout=300,
    )


class GiveawaysPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Create Giveaway", emoji="🎉", style=discord.ButtonStyle.success, row=0)
    async def create_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        await interaction.response.send_modal(CreateGiveawayModal(owner_id=self.owner_id))

    @discord.ui.button(label="End a Giveaway Now", emoji="🏁", style=discord.ButtonStyle.primary, row=0)
    async def end_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can end giveaways.")
        try:
            active = await list_giveaways(interaction.guild.id, status=STATUS_ACTIVE, limit=25)
        except GiveawayUnavailable:
            return await _reply(interaction, "Giveaway storage is not ready yet.")
        if not active:
            return await _reply(interaction, "No giveaway is running right now.")
        await _reply(interaction, "Pick the giveaway to end now — it draws its winners right away:", view=_giveaway_pick_view(owner_id=self.owner_id, action="end", giveaways=active))

    @discord.ui.button(label="Reroll a Giveaway", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def reroll_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can reroll giveaways.")
        try:
            finished = await list_giveaways(interaction.guild.id, status="ended", limit=25)
        except GiveawayUnavailable:
            return await _reply(interaction, "Giveaway storage is not ready yet.")
        if not finished:
            return await _reply(interaction, "No finished giveaway to reroll yet.")
        await _reply(interaction, "Pick the finished giveaway to reroll:", view=_giveaway_pick_view(owner_id=self.owner_id, action="reroll", giveaways=finished))

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reply(interaction, None, embed=await _panel_embed(interaction.guild, interaction.guild.id))


async def open_giveaways_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    ``panel_command`` below is a discord.py ``Command`` object once the
    group decorator wraps it, so it is NOT callable as a plain function;
    anything routing to this panel must call this coroutine instead
    (the 2026-12-30 "/dank levels did not respond" bug, fixed for
    levels/alerts/analytics in #1019 — giveaways follows the same shape).
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    await _reply(interaction, None, embed=await _panel_embed(interaction.guild, interaction.guild.id), view=GiveawaysPanelView(owner_id=interaction.user.id))


@giveaways_group.command(name="panel", description="Open the giveaways panel: create, list, end early, reroll.")
async def panel_command(interaction: discord.Interaction) -> None:
    return await open_giveaways_panel(interaction)


def register_public_giveaways(bot: Any, tree: Any) -> None:
    global _REGISTERED
    install_giveaway_runtime(bot)
    if _REGISTERED:
        return
    try:
        dank_group.add_command(giveaways_group)
    except Exception:
        pass  # already attached (reload)
    _REGISTERED = True


__all__ = ["giveaways_group", "open_giveaways_panel", "register_public_giveaways"]
