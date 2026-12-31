from __future__ import annotations

"""Starboard inside /dank starboard (G6).

Panel path (depth <= 3 from /dank): /dank starboard panel -> buttons
to turn the starboard on/off (server managers), pick the starboard
channel (house channel picker), and set the emoji + threshold
(a short form). The same settings are also settable with
/dank starboard channel, /dank starboard emoji, and
/dank starboard threshold. One source of truth:
starboard_settings_v1 in the canonical guild config.

Deepening Slice 3 (2026-12-31) adds, in the same panel: a channel
ignore list (add via the house channel picker, remove via the
framework multi-picker), a "when stars drop" toggle (keep the saved
post — the default, matching how the starboard has always behaved —
or remove it), a stats view (most-starred posts + per-member star
totals, read from dank_starboard_posts), and a random starred post.

Plain words throughout: an unconfigured server is told exactly what
is missing ("Pick a channel first") instead of a silent nothing.
"""

from dataclasses import replace
from typing import Any

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.starboard_runtime import build_starboard_embed, install_starboard_runtime
from stoney_verify.starboard_service import (
    MAX_IGNORED_CHANNELS,
    MAX_THRESHOLD,
    MIN_THRESHOLD,
    SETTINGS_KEY,
    StarboardSettings,
    StarboardUnavailable,
    clamp_threshold,
    clean_emoji,
    member_stats,
    random_post,
    settings_from_config,
    settings_payload,
    top_posts,
)
from stoney_verify.ui.picker import DankChannelSelect, DankMultiPickerView, make_choice

_REGISTERED = False
starboard_group = app_commands.Group(name="starboard", description="Starboard: save the server's best messages in one channel.")


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> StarboardSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: StarboardSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


def _missing(settings: StarboardSettings) -> list[str]:
    missing = []
    if not settings.channel_id:
        missing.append("Pick a channel first")
    return missing


def _ignored_text(guild: discord.Guild, settings: StarboardSettings) -> str:
    if not settings.ignored_channel_ids:
        return "None — every channel can reach the starboard."
    names = []
    for channel_id in settings.ignored_channel_ids:
        channel = guild.get_channel(int(channel_id))
        names.append(channel.mention if channel is not None else f"a deleted channel ({channel_id})")
    return ", ".join(names)


def _panel_embed(guild: discord.Guild, settings: StarboardSettings) -> discord.Embed:
    embed = discord.Embed(
        title="⭐ Starboard",
        description=(
            f"When a message gets **{settings.threshold}** {settings.emoji} reactions "
            "(not counting the author's own), it is saved to the starboard channel. "
            "More stars just update the count on the saved post — it is never posted twice."
        ),
        color=discord.Color.gold(),
    )
    channel = guild.get_channel(int(settings.channel_id or 0))
    embed.add_field(name="Starboard is", value="On ✅" if settings.enabled else "Off — a server manager can turn it on below.", inline=False)
    embed.add_field(
        name="Starboard channel",
        value=channel.mention if isinstance(channel, discord.TextChannel) else "No channel set yet. Pick a channel first.",
        inline=False,
    )
    embed.add_field(name="Star emoji · Stars needed", value=f"{settings.emoji} · {settings.threshold}", inline=False)
    _add_depth_fields(embed, guild, settings)
    missing = _missing(settings)
    if missing:
        embed.add_field(name="Still needed", value=" • ".join(missing), inline=False)
    embed.set_footer(text="Messages from NSFW channels are only saved to an NSFW starboard channel.")
    return embed


def _add_depth_fields(embed: discord.Embed, guild: discord.Guild, settings: StarboardSettings) -> None:
    """Deepening Slice 3 fields, kept in their own builder section so
    the core panel embed stays within the mobile field cap (the same
    split Slice 1 used for leveling)."""
    embed.add_field(name="Ignored channels", value=_ignored_text(guild, settings), inline=False)
    embed.add_field(
        name="When stars drop below the count",
        value=(
            "The saved post is **removed**."
            if settings.delete_below_threshold
            else "The saved post **stays** — only its count updates."
        ),
        inline=False,
    )


def _stats_embed(guild: discord.Guild, settings: StarboardSettings, posts: list[dict[str, Any]], members: list[dict[str, Any]]) -> discord.Embed:
    embed = discord.Embed(title="⭐ Starboard stats", color=discord.Color.gold())
    if posts:
        lines = []
        for index, row in enumerate(posts, start=1):
            link = (
                f"https://discord.com/channels/{guild.id}/"
                f"{int(row.get('original_channel_id') or 0)}/{int(row.get('original_message_id') or 0)}"
            )
            author_id = int(row.get("author_id") or 0)
            by = f" by <@{author_id}>" if author_id else ""
            lines.append(f"{index}. {settings.emoji} **{int(row.get('star_count') or 0)}** — [jump to the message]({link}){by}")
        embed.add_field(name="Most-starred posts", value="\n".join(lines)[:1024], inline=False)
    else:
        embed.add_field(name="Most-starred posts", value="Nothing has reached the starboard yet.", inline=False)
    if members:
        lines = [
            f"{index}. <@{int(row.get('author_id') or 0)}> — **{int(row.get('stars') or 0)}** stars across {int(row.get('posts') or 0)} post(s)"
            for index, row in enumerate(members, start=1)
        ]
        embed.add_field(name="Members with the most stars", value="\n".join(lines)[:1024], inline=False)
    else:
        embed.add_field(
            name="Members with the most stars",
            value="No member totals yet. Totals count posts saved from now on.",
            inline=False,
        )
    return embed


class EmojiThresholdModal(discord.ui.Modal, title="Starboard emoji and count"):
    emoji = discord.ui.TextInput(label="Star emoji (e.g. ⭐)", max_length=64, required=False)
    threshold = discord.ui.TextInput(label=f"Stars needed ({MIN_THRESHOLD}–{MAX_THRESHOLD})", max_length=3, required=False)

    def __init__(self, *, owner_id: int, settings: StarboardSettings) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.emoji.default = settings.emoji
        self.threshold.default = str(settings.threshold)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change starboard settings.")
        settings = await _load_settings(interaction.guild.id)
        updated = replace(
            settings,
            emoji=clean_emoji(str(self.emoji.value)) if str(self.emoji.value or "").strip() else settings.emoji,
            threshold=clamp_threshold(str(self.threshold.value)) if str(self.threshold.value or "").strip() else settings.threshold,
        )
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        await _reply(
            interaction,
            f"✅ Starboard now uses {updated.emoji} and needs **{updated.threshold}** stars.",
            embed=_panel_embed(interaction.guild, updated),
        )


class ChannelPickView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

        async def _pick(interaction: discord.Interaction, channel: Any) -> None:
            if not isinstance(channel, discord.TextChannel):
                return await _reply(interaction, "Choose a text channel from this server.")
            if not _manager(interaction):
                return await _reply(interaction, "Only server managers can pick the starboard channel.")
            settings = await _load_settings(interaction.guild.id)
            updated = replace(settings, channel_id=int(channel.id))
            if not await _save_settings(interaction.guild.id, updated):
                return await _reply(interaction, "Couldn't save that channel. Try again.")
            await _reply(
                interaction,
                f"✅ Starboard posts now go to {channel.mention}.",
                embed=_panel_embed(interaction.guild, updated),
            )

        self.add_item(DankChannelSelect(
            author_id=int(owner_id), on_pick=_pick,
            placeholder="Choose the starboard channel…",
            channel_types=[discord.ChannelType.text], row=0,
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


class IgnoreAddView(discord.ui.View):
    """Add one channel to the ignore list via the house channel picker."""

    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

        async def _pick(interaction: discord.Interaction, channel: Any) -> None:
            if not isinstance(channel, discord.TextChannel):
                return await _reply(interaction, "Choose a text channel from this server.")
            if not _manager(interaction):
                return await _reply(interaction, "Only server managers can change the ignore list.")
            settings = await _load_settings(interaction.guild.id)
            if int(channel.id) == int(settings.channel_id):
                return await _reply(interaction, "That is the starboard channel itself — it is already never starred.")
            if int(channel.id) in settings.ignored_channel_ids:
                return await _reply(interaction, f"{channel.mention} is already on the ignore list.")
            if len(settings.ignored_channel_ids) >= MAX_IGNORED_CHANNELS:
                return await _reply(interaction, f"The ignore list is full ({MAX_IGNORED_CHANNELS} channels). Take one off before adding another.")
            updated = replace(settings, ignored_channel_ids=settings.ignored_channel_ids + (int(channel.id),))
            if not await _save_settings(interaction.guild.id, updated):
                return await _reply(interaction, "Couldn't save that change. Try again.")
            await _reply(
                interaction,
                f"✅ Messages in {channel.mention} will no longer reach the starboard.",
                embed=_panel_embed(interaction.guild, updated),
            )

        self.add_item(DankChannelSelect(
            author_id=int(owner_id), on_pick=_pick,
            placeholder="Choose a channel to ignore…",
            channel_types=[discord.ChannelType.text], row=0,
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


def _ignore_remove_picker(interaction: discord.Interaction, settings: StarboardSettings) -> DankMultiPickerView:
    guild = interaction.guild
    choices = []
    for channel_id in sorted(settings.ignored_channel_ids)[:25]:
        channel = guild.get_channel(int(channel_id)) if guild is not None else None
        name = str(getattr(channel, "name", "") or f"Deleted channel {channel_id}")
        choices.append(make_choice(name, str(channel_id)))

    async def _on_pick(pick_interaction: discord.Interaction, values: list[str]) -> None:
        if not _manager(pick_interaction):
            return await _reply(pick_interaction, "Only server managers can change the ignore list.")
        picked = {int(v) for v in values if str(v).isdigit()}
        if not picked:
            return await _reply(pick_interaction, "Nothing was picked, so nothing changed.")
        current = await _load_settings(pick_interaction.guild.id)
        updated = replace(
            current,
            ignored_channel_ids=tuple(cid for cid in current.ignored_channel_ids if cid not in picked),
        )
        if not await _save_settings(pick_interaction.guild.id, updated):
            return await _reply(pick_interaction, "Couldn't save that change. Try again.")
        await _reply(
            pick_interaction,
            f"✅ Took {len(picked)} channel(s) off the ignore list — their messages can reach the starboard again.",
            embed=_panel_embed(pick_interaction.guild, updated),
        )

    return DankMultiPickerView(
        author_id=interaction.user.id,
        choices=choices,
        on_pick=_on_pick,
        custom_id="dank:starboard:remove_ignored",
        placeholder="Pick the channels to stop ignoring…",
        title="Stop ignoring channels",
        min_values=1,
    )


class StarboardPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Turn On / Off", emoji="🔁", style=discord.ButtonStyle.primary, row=0)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can turn the starboard on or off.")
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, enabled=not settings.enabled)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        note = ""
        if updated.enabled and not updated.channel_id:
            note = " Pick a channel first so starred messages have somewhere to go."
        await _reply(
            interaction,
            f"Starboard is now **{'on' if updated.enabled else 'off'}** for this server.{note}",
            embed=_panel_embed(interaction.guild, updated),
        )

    @discord.ui.button(label="Pick Channel", emoji="📍", style=discord.ButtonStyle.secondary, row=0)
    async def channel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can pick the starboard channel.")
        await _reply(interaction, "Pick the channel where starred messages should be saved:", view=ChannelPickView(owner_id=self.owner_id))

    @discord.ui.button(label="Set Emoji & Count", emoji="⭐", style=discord.ButtonStyle.secondary, row=0)
    async def emoji_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change starboard settings.")
        settings = await _load_settings(interaction.guild.id)
        await interaction.response.send_modal(EmojiThresholdModal(owner_id=self.owner_id, settings=settings))

    @discord.ui.button(label="Show Settings", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def show_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings))

    @discord.ui.button(label="Ignore a Channel", emoji="🚫", style=discord.ButtonStyle.secondary, row=1)
    async def ignore_add_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change the ignore list.")
        await _reply(interaction, "Pick a channel whose messages should never reach the starboard:", view=IgnoreAddView(owner_id=self.owner_id))

    @discord.ui.button(label="Stop Ignoring", emoji="↩️", style=discord.ButtonStyle.secondary, row=1)
    async def ignore_remove_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change the ignore list.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.ignored_channel_ids:
            return await _reply(interaction, "No channels are being ignored right now.")
        await _reply(interaction, "Pick the channels to stop ignoring:", view=_ignore_remove_picker(interaction, settings))

    @discord.ui.button(label="When Stars Drop", emoji="📉", style=discord.ButtonStyle.secondary, row=2)
    async def drop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change starboard settings.")
        settings = await _load_settings(interaction.guild.id)
        updated = replace(settings, delete_below_threshold=not settings.delete_below_threshold)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        note = (
            "When a saved message's stars drop below the count, its starboard post will now be **removed**."
            if updated.delete_below_threshold
            else "When a saved message's stars drop below the count, its starboard post now **stays** — only the count updates."
        )
        await _reply(interaction, f"✅ {note}", embed=_panel_embed(interaction.guild, updated))

    @discord.ui.button(label="Stats", emoji="🏆", style=discord.ButtonStyle.secondary, row=2)
    async def stats_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        settings = await _load_settings(interaction.guild.id)
        try:
            posts = await top_posts(interaction.guild.id, 10)
            members = await member_stats(interaction.guild.id, 10)
        except StarboardUnavailable:
            return await _reply(interaction, "Starboard stats are not available yet — the storage for them is not switched on.")
        await _reply(interaction, None, embed=_stats_embed(interaction.guild, settings, posts, members))

    @discord.ui.button(label="Random Post", emoji="🎲", style=discord.ButtonStyle.secondary, row=2)
    async def random_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        settings = await _load_settings(interaction.guild.id)
        try:
            row = await random_post(interaction.guild.id)
        except StarboardUnavailable:
            return await _reply(interaction, "Starboard posts are not available yet — the storage for them is not switched on.")
        if not row:
            return await _reply(interaction, "Nothing has reached the starboard yet, so there is nothing to pick.")
        channel = interaction.guild.get_channel(int(row.get("original_channel_id") or 0))
        message = None
        if channel is not None:
            try:
                message = await channel.fetch_message(int(row.get("original_message_id") or 0))
            except Exception:
                message = None
        if message is None:
            return await _reply(interaction, "That starred message is gone, so it can't be shown again.")
        await _reply(interaction, None, embed=build_starboard_embed(message, settings, int(row.get("star_count") or 0)))


async def open_starboard_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    ``panel_command`` below is a discord.py ``Command`` object once the
    group decorator wraps it, so it is NOT callable as a plain function;
    anything routing to this panel must call this coroutine instead
    (the 2026-12-30 "/dank levels did not respond" bug, fixed for
    levels/alerts/analytics in #1019 — starboard follows the same shape).
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings), view=StarboardPanelView(owner_id=interaction.user.id))


@starboard_group.command(name="panel", description="Open the starboard panel: on/off, channel, emoji, and star count.")
async def panel_command(interaction: discord.Interaction) -> None:
    return await open_starboard_panel(interaction)


@starboard_group.command(name="channel", description="Set the starboard channel (server managers).")
@app_commands.describe(channel="Channel where starred messages are saved")
async def channel_command(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can pick the starboard channel.")
    settings = await _load_settings(interaction.guild.id)
    updated = replace(settings, channel_id=int(channel.id))
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that channel. Try again.")
    await _reply(interaction, f"✅ Starboard posts now go to {channel.mention}.", embed=_panel_embed(interaction.guild, updated))


@starboard_group.command(name="emoji", description="Set the starboard emoji (server managers).")
@app_commands.describe(emoji="Emoji that counts as a star, e.g. ⭐")
async def emoji_command(interaction: discord.Interaction, emoji: str) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can change starboard settings.")
    settings = await _load_settings(interaction.guild.id)
    updated = replace(settings, emoji=clean_emoji(emoji))
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that change. Try again.")
    await _reply(interaction, f"✅ Starboard now counts {updated.emoji} reactions.", embed=_panel_embed(interaction.guild, updated))


@starboard_group.command(name="threshold", description="Set how many stars a message needs (1–25, server managers).")
@app_commands.describe(count="Stars needed, 1 to 25")
async def threshold_command(interaction: discord.Interaction, count: app_commands.Range[int, MIN_THRESHOLD, MAX_THRESHOLD]) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can change starboard settings.")
    settings = await _load_settings(interaction.guild.id)
    updated = replace(settings, threshold=clamp_threshold(count))
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that change. Try again.")
    await _reply(interaction, f"✅ A message now needs **{updated.threshold}** {updated.emoji} to reach the starboard.", embed=_panel_embed(interaction.guild, updated))


def register_public_starboard(bot: Any, tree: Any) -> None:
    global _REGISTERED
    install_starboard_runtime(bot)
    if _REGISTERED:
        return
    try:
        dank_group.add_command(starboard_group)
    except Exception:
        pass  # already attached (reload)
    _REGISTERED = True


__all__ = ["open_starboard_panel", "register_public_starboard", "starboard_group"]
