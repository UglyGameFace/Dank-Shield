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

Deepening Slice 4 (2026-12-31): creating a giveaway now goes through
a short extras step before anything is posted — bonus entries by
role, ignored roles, a winner role, a minimum Dank level, the
winner-DM toggle, and an optional start delay (a scheduled start;
the end time counts from when it starts). Nothing is created or
posted until the manager presses Post on that step.

Remainders R1 (2026-12-31): a manager can also **edit a live
giveaway** from this panel — prize, winner count, or time left —
from the Edit button. Entries are never changed by an edit, every
edit is recorded on the giveaway and shown in this panel's Edit
history, and a giveaway whose winners have been drawn refuses
edits in plain words.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.ui.picker import DankPickerView, DankRoleSelect, make_choice
from stoney_verify.giveaway_runtime import (
    GiveawayEnterView,
    build_giveaway_embed,
    draw_giveaway,
    install_giveaway_runtime,
    reroll_giveaway,
)
from stoney_verify.giveaway_service import (
    MAX_BONUS_ENTRIES,
    MAX_WINNERS,
    STATUS_ACTIVE,
    STATUS_SCHEDULED,
    Giveaway,
    GiveawayUnavailable,
    clean_prize,
    clamp_min_level,
    clamp_winner_count,
    count_entries,
    create_giveaway,
    edit_giveaway,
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
    if giveaway.status == STATUS_SCHEDULED:
        starts = giveaway.starts_at
        start_when = f"<t:{int(starts.timestamp())}:R>" if isinstance(starts, datetime) else ""
        return f"🕒 **{giveaway.prize}** — {giveaway.winner_count} winner(s) · starts {start_when}"
    if giveaway.status == STATUS_ACTIVE:
        count = f" · {entries} entr{'y' if entries == 1 else 'ies'}" if entries is not None else ""
        return f"🎉 **{giveaway.prize}** — {giveaway.winner_count} winner(s){count} · ends {when}"
    winners = ", ".join(f"<@{int(w)}>" for w in giveaway.winners) or "no entries"
    return f"✅ **{giveaway.prize}** — winner(s): {winners}"


def _edit_history_lines(giveaways: list[Giveaway]) -> list[str]:
    lines: list[str] = []
    for giveaway in giveaways:
        for entry in giveaway.edit_history:
            changes = "; ".join(str(c) for c in (entry.get("changes") or []))
            if not changes:
                continue
            editor = int(entry.get("editor_id") or 0)
            who = f" by <@{editor}>" if editor else ""
            lines.append(f"**{giveaway.prize}** — {changes}{who}")
    return lines


def _add_edits_field(embed: discord.Embed, giveaways: list[Giveaway]) -> None:
    """The in-panel edit history: every edit a manager made to a
    live giveaway, in plain words, newest giveaways first."""
    lines = _edit_history_lines(giveaways)
    if lines:
        embed.add_field(name="Edit history", value="\n".join(lines)[:1024], inline=False)


def _add_scheduled_field(embed: discord.Embed, scheduled: list[Giveaway]) -> None:
    """Own builder section so the panel embed stays within the
    mobile field cap (same split as starboard Slice 3)."""
    if scheduled:
        embed.add_field(name="Starting soon", value="\n".join(_giveaway_line(g) for g in scheduled)[:1024], inline=False)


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
        scheduled = await list_giveaways(guild_id, status=STATUS_SCHEDULED, limit=5)
        finished = await list_giveaways(guild_id, status="ended", limit=5)
    except GiveawayUnavailable:
        embed.add_field(name="Storage", value="Giveaway storage is not ready yet, so giveaways can't run right now.", inline=False)
        return embed
    _add_scheduled_field(embed, scheduled)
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
    _add_edits_field(embed, [*active, *scheduled, *finished])
    return embed


@dataclass
class GiveawayDraft:
    """A giveaway being set up in the extras step. Nothing exists in
    storage and nothing is posted until Post is pressed."""

    prize: str
    duration_minutes: int
    winner_count: int
    required_role_id: int = 0
    start_delay_minutes: int = 0
    ignored_role_ids: list[int] = field(default_factory=list)
    bonus_entries: dict[int, int] = field(default_factory=dict)
    winner_role_id: int = 0
    dm_winners: bool = True
    min_level: int = 0


def _draft_embed(draft: GiveawayDraft) -> discord.Embed:
    embed = discord.Embed(
        title="🎉 Set up the giveaway",
        description=(
            f"**{draft.prize}** — {draft.winner_count} winner(s), runs "
            f"{draft.duration_minutes} minute(s)"
            + (f", starts in {draft.start_delay_minutes} minute(s)" if draft.start_delay_minutes else ", starts right away")
            + ".\n\nNothing is posted until you press **Post the Giveaway**. "
            "Add any extras below first, or just post it as it is."
        ),
        color=discord.Color.green(),
    )
    embed.add_field(name="Required role", value=f"<@&{draft.required_role_id}>" if draft.required_role_id else "Anyone can enter", inline=False)
    embed.add_field(
        name="Ignored roles",
        value=", ".join(f"<@&{r}>" for r in draft.ignored_role_ids) or "None — nobody is blocked by role",
        inline=False,
    )
    embed.add_field(
        name="Bonus entries",
        value=", ".join(f"<@&{r}> +{b}" for r, b in sorted(draft.bonus_entries.items())) or "None — every entry counts once",
        inline=False,
    )
    embed.add_field(name="Winner role", value=f"<@&{draft.winner_role_id}>" if draft.winner_role_id else "None", inline=False)
    _add_draft_extra_fields(embed, draft)
    return embed


def _add_draft_extra_fields(embed: discord.Embed, draft: GiveawayDraft) -> None:
    """Kept in its own builder section so the draft embed stays
    within the mobile field cap (same split as starboard Slice 3)."""
    embed.add_field(name="Minimum level", value=str(draft.min_level) if draft.min_level else "None — any level can enter", inline=False)
    embed.add_field(name="DM the winners", value="On" if draft.dm_winners else "Off", inline=False)


class _DraftRolePickView(discord.ui.View):
    """One role pick for the draft (bonus / ignored / winner role)."""

    def __init__(self, *, owner_id: int, draft: GiveawayDraft, mode: str) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.draft = draft
        self.mode = mode

        async def _pick(interaction: discord.Interaction, role: Any) -> None:
            if not _manager(interaction):
                return await _reply(interaction, "Only server managers can create giveaways.")
            role_id = int(role.id)
            if mode == "ignored":
                if role_id not in draft.ignored_role_ids:
                    draft.ignored_role_ids.append(role_id)
                note = f"✅ <@&{role_id}> is on the ignored list — members with it can't enter."
            elif mode == "winner":
                draft.winner_role_id = role_id
                note = f"✅ Winners will get the <@&{role_id}> role."
            else:  # bonus: the amount comes next, as a short form
                await interaction.response.send_modal(BonusAmountModal(owner_id=self.owner_id, draft=draft, role_id=role_id))
                return
            await _reply(interaction, note, embed=_draft_embed(draft), view=DraftView(owner_id=self.owner_id, draft=draft))

        placeholder = {
            "bonus": "Pick a role that gets bonus entries…",
            "ignored": "Pick a role that can't enter…",
            "winner": "Pick the role winners get…",
        }[mode]
        self.add_item(DankRoleSelect(author_id=int(owner_id), on_pick=_pick, placeholder=placeholder, row=0))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


class BonusAmountModal(discord.ui.Modal, title="Bonus entries for the role"):
    amount = discord.ui.TextInput(label=f"Extra entries (1–{MAX_BONUS_ENTRIES})", max_length=2, required=True, default="1")

    def __init__(self, *, owner_id: int, draft: GiveawayDraft, role_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.draft = draft
        self.role_id = int(role_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        try:
            bonus = int(str(self.amount.value).strip())
        except ValueError:
            return await _reply(interaction, "That wasn't a number. The draft is unchanged — pick the bonus role again to retry.", embed=_draft_embed(self.draft), view=DraftView(owner_id=self.owner_id, draft=self.draft))
        if bonus < 1 or bonus > MAX_BONUS_ENTRIES:
            return await _reply(interaction, f"Bonus entries must be between 1 and {MAX_BONUS_ENTRIES}. The draft is unchanged.", embed=_draft_embed(self.draft), view=DraftView(owner_id=self.owner_id, draft=self.draft))
        self.draft.bonus_entries[self.role_id] = bonus
        await _reply(interaction, f"✅ <@&{self.role_id}> now gives **+{bonus}** extra entries.", embed=_draft_embed(self.draft), view=DraftView(owner_id=self.owner_id, draft=self.draft))


class MinLevelModal(discord.ui.Modal, title="Minimum level to enter"):
    level = discord.ui.TextInput(label="Minimum Dank level (0 = no minimum)", max_length=4, required=True, default="0")

    def __init__(self, *, owner_id: int, draft: GiveawayDraft) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.draft = draft

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        self.draft.min_level = clamp_min_level(str(self.level.value))
        note = f"✅ Entrants now need at least level **{self.draft.min_level}**." if self.draft.min_level else "✅ No minimum level — anyone can enter."
        await _reply(interaction, note, embed=_draft_embed(self.draft), view=DraftView(owner_id=self.owner_id, draft=self.draft))


class DraftView(discord.ui.View):
    """The extras step: adjust the draft, then Post (or walk away —
    an unposted draft creates nothing)."""

    def __init__(self, *, owner_id: int, draft: GiveawayDraft) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.draft = draft
        self.posted = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Post the Giveaway", emoji="🎉", style=discord.ButtonStyle.success, row=0)
    async def post_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        if self.posted:
            return await _reply(interaction, "This giveaway was already posted.")
        channel = interaction.channel
        if channel is None or not hasattr(channel, "send"):
            return await _reply(interaction, "Open the panel in the channel where the giveaway should be posted.")
        draft = self.draft
        now = datetime.now(timezone.utc)
        starts_at: Optional[datetime] = now + timedelta(minutes=draft.start_delay_minutes) if draft.start_delay_minutes else None
        ends_at = (starts_at or now) + timedelta(minutes=draft.duration_minutes)
        try:
            giveaway = await create_giveaway(
                interaction.guild.id, int(channel.id), int(interaction.user.id),
                draft.prize, draft.winner_count, draft.required_role_id, ends_at,
                ignored_role_ids=tuple(draft.ignored_role_ids),
                bonus_entries=dict(draft.bonus_entries),
                winner_role_id=draft.winner_role_id,
                dm_winners=draft.dm_winners,
                starts_at=starts_at,
                min_level=draft.min_level,
            )
        except GiveawayUnavailable:
            return await _reply(interaction, "Giveaway storage is not ready yet, so this giveaway wasn't created.")
        self.posted = True
        if starts_at is not None:
            return await _reply(
                interaction,
                f"✅ Giveaway scheduled in {channel.mention}: **{draft.prize}** — it starts <t:{int(starts_at.timestamp())}:R> "
                f"and ends <t:{int(ends_at.timestamp())}:R>. The entry message is posted when it starts.",
            )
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
        await _reply(interaction, f"✅ Giveaway posted in {channel.mention}: **{draft.prize}** — it ends <t:{int(ends_at.timestamp())}:R>.")

    @discord.ui.button(label="Bonus Role", emoji="➕", style=discord.ButtonStyle.secondary, row=0)
    async def bonus_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        await _reply(interaction, "Pick a role — you'll set how many extra entries it gives next:", view=_DraftRolePickView(owner_id=self.owner_id, draft=self.draft, mode="bonus"))

    @discord.ui.button(label="Ignored Role", emoji="🚫", style=discord.ButtonStyle.secondary, row=0)
    async def ignored_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        await _reply(interaction, "Pick a role whose members can't enter (pick again to add more):", view=_DraftRolePickView(owner_id=self.owner_id, draft=self.draft, mode="ignored"))

    @discord.ui.button(label="Winner Role", emoji="🏅", style=discord.ButtonStyle.secondary, row=1)
    async def winner_role_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        await _reply(interaction, "Pick the role winners should get:", view=_DraftRolePickView(owner_id=self.owner_id, draft=self.draft, mode="winner"))

    @discord.ui.button(label="Minimum Level", emoji="⭐", style=discord.ButtonStyle.secondary, row=1)
    async def min_level_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        await interaction.response.send_modal(MinLevelModal(owner_id=self.owner_id, draft=self.draft))

    @discord.ui.button(label="Winner DM On/Off", emoji="✉️", style=discord.ButtonStyle.secondary, row=1)
    async def dm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        self.draft.dm_winners = not self.draft.dm_winners
        await _reply(interaction, f"✅ Winners will {'be' if self.draft.dm_winners else 'not be'} sent a DM when they win.", embed=_draft_embed(self.draft), view=DraftView(owner_id=self.owner_id, draft=self.draft))

    @discord.ui.button(label="Clear Role Extras", emoji="🧹", style=discord.ButtonStyle.secondary, row=2)
    async def clear_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can create giveaways.")
        self.draft.ignored_role_ids = []
        self.draft.bonus_entries = {}
        self.draft.winner_role_id = 0
        await _reply(interaction, "✅ Bonus roles, ignored roles, and the winner role are cleared.", embed=_draft_embed(self.draft), view=DraftView(owner_id=self.owner_id, draft=self.draft))


class CreateGiveawayModal(discord.ui.Modal, title="Create a giveaway"):
    prize = discord.ui.TextInput(label="Prize", max_length=200, required=True, placeholder="e.g. Nitro for a month")
    duration = discord.ui.TextInput(label="How long? (e.g. 90, 2h, 1d)", max_length=10, required=True, placeholder="2h")
    winners = discord.ui.TextInput(label=f"How many winners? (1–{MAX_WINNERS})", max_length=3, required=True, default="1")
    required_role = discord.ui.TextInput(label="Required role ID (optional)", max_length=25, required=False, placeholder="Leave blank if anyone can enter")
    start_delay = discord.ui.TextInput(label="Start in (optional, e.g. 10m, 2h)", max_length=10, required=False, placeholder="Leave blank to start now")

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
        delay = 0
        if str(self.start_delay.value or "").strip():
            delay = parse_duration_minutes(str(self.start_delay.value)) or 0
            if delay <= 0:
                return await _reply(interaction, "That start time didn't parse. Use minutes like 30, or 2h, or 1d — or leave it blank to start now.")
        channel = interaction.channel
        if channel is None or not hasattr(channel, "send"):
            return await _reply(interaction, "Open the panel in the channel where the giveaway should be posted.")
        draft = GiveawayDraft(
            prize=prize,
            duration_minutes=minutes,
            winner_count=clamp_winner_count(str(self.winners.value)),
            required_role_id=int(role_id or 0),
            start_delay_minutes=delay,
        )
        await _reply(
            interaction,
            "One more step — add any extras, then post it:",
            embed=_draft_embed(draft),
            view=DraftView(owner_id=self.owner_id, draft=draft),
        )


class EditGiveawayModal(discord.ui.Modal, title="Edit this giveaway"):
    prize = discord.ui.TextInput(label="Prize", max_length=200, required=False, placeholder="The prize members are entering for")
    winners = discord.ui.TextInput(label=f"How many winners? (1–{MAX_WINNERS})", max_length=3, required=False, placeholder="Leave blank to keep as it is")
    time_left = discord.ui.TextInput(label="New time left from now (e.g. 90, 2h, 1d)", max_length=10, required=False, placeholder="Leave blank to keep the end time")

    def __init__(self, *, owner_id: int, giveaway: Giveaway) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.giveaway = giveaway
        self.prize.default = giveaway.prize
        self.winners.default = str(giveaway.winner_count)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can edit giveaways.")
        duration_minutes: Optional[int] = None
        time_text = str(self.time_left.value or "").strip()
        if time_text:
            duration_minutes = parse_duration_minutes(time_text)
            if duration_minutes is None:
                return await _reply(interaction, "That time didn't parse. Use minutes like 90, or 2h, or 1d — or leave it blank to keep the end time. Nothing was changed.")
        prize_text = str(self.prize.value or "").strip()
        winners_text = str(self.winners.value or "").strip()
        try:
            result = await edit_giveaway(
                self.giveaway.giveaway_id,
                editor_id=int(interaction.user.id),
                prize=prize_text or None,
                winner_count=winners_text or None,
                duration_minutes=duration_minutes,
            )
        except GiveawayUnavailable:
            return await _reply(interaction, "Giveaway storage is not ready yet, so this giveaway wasn't edited.")
        if not result.edited or result.giveaway is None:
            return await _reply(interaction, result.message)
        updated = result.giveaway
        changes = ""
        if updated.edit_history:
            changes = "; ".join(str(c) for c in (updated.edit_history[-1].get("changes") or []))
        entries: Optional[int] = None
        try:
            entries = await count_entries(updated.giveaway_id)
        except GiveawayUnavailable:
            entries = None
        await _refresh_entry_message(interaction, updated, entries)
        entry_note = f" Entries are unchanged ({entries} entered)." if entries is not None else " Entries are unchanged."
        await _reply(
            interaction,
            f"✅ Giveaway updated: **{updated.prize}** — {changes}.{entry_note}",
            embed=await _panel_embed(interaction.guild, interaction.guild.id),
            view=GiveawaysPanelView(owner_id=self.owner_id),
        )


async def _refresh_entry_message(interaction: discord.Interaction, giveaway: Giveaway, entries: Optional[int]) -> None:
    """Best-effort refresh of the public entry message after an edit,
    so the prize / winner count / end time members see match the
    stored giveaway. A deleted message or missing channel never
    blocks the edit itself (the edit is already saved)."""
    if not giveaway.message_id or entries is None:
        return
    guild = interaction.guild
    channel = guild.get_channel(int(giveaway.channel_id)) if guild is not None and hasattr(guild, "get_channel") else None
    if channel is None or not hasattr(channel, "fetch_message"):
        return
    try:
        message = await channel.fetch_message(int(giveaway.message_id))
        await message.edit(
            embed=build_giveaway_embed(giveaway, entries),
            view=GiveawayEnterView(giveaway.giveaway_id),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception:
        pass


def _giveaway_pick_view(*, owner_id: int, action: str, giveaways: list[Giveaway]) -> DankPickerView:
    """The house picker listing giveaways for an End or Reroll press."""

    async def _picked(interaction: discord.Interaction, value: str) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can manage giveaways.")
        giveaway_id = int(value)
        bot = getattr(interaction, "client", None)
        if action == "edit":
            try:
                giveaway = await get_giveaway(giveaway_id)
            except GiveawayUnavailable:
                return await _reply(interaction, "Giveaway storage is not ready yet.")
            if giveaway is None:
                return await _reply(interaction, "That giveaway could not be found.")
            if giveaway.status == "ended":
                return await _reply(interaction, "This giveaway has already ended and its winners have been drawn, so it can't be edited. Start a new giveaway instead.")
            await interaction.response.send_modal(EditGiveawayModal(owner_id=int(interaction.user.id), giveaway=giveaway))
            return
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
            description=("Ends " + g.ends_at.strftime("%b %d %H:%M UTC")) if action in ("end", "edit") and isinstance(g.ends_at, datetime) else ("Reroll this giveaway" if action == "reroll" else "End this giveaway now"),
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

    @discord.ui.button(label="Edit a Giveaway", emoji="✏️", style=discord.ButtonStyle.primary, row=1)
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can edit giveaways.")
        try:
            active = await list_giveaways(interaction.guild.id, status=STATUS_ACTIVE, limit=25)
            scheduled = await list_giveaways(interaction.guild.id, status=STATUS_SCHEDULED, limit=25)
        except GiveawayUnavailable:
            return await _reply(interaction, "Giveaway storage is not ready yet.")
        editable = [*active, *scheduled]
        if not editable:
            return await _reply(interaction, "No live giveaway to edit right now. A giveaway whose winners have been drawn can't be edited.")
        await _reply(interaction, "Pick the live giveaway to edit — its entries stay exactly as they are:", view=_giveaway_pick_view(owner_id=self.owner_id, action="edit", giveaways=editable))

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
