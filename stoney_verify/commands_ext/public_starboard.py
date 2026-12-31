from __future__ import annotations

"""Starboard inside /dank starboard (G6).

Panel path (depth <= 3 from /dank): /dank starboard panel -> buttons
to turn the starboard on/off (server managers), pick the starboard
channel (house channel picker), and set the emoji + threshold
(a short form). The same settings are also settable with
/dank starboard channel, /dank starboard emoji, and
/dank starboard threshold. One source of truth:
starboard_settings_v1 in the canonical guild config.

Plain words throughout: an unconfigured server is told exactly what
is missing ("Pick a channel first") instead of a silent nothing.
"""

from typing import Any

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.starboard_runtime import install_starboard_runtime
from stoney_verify.starboard_service import (
    MAX_THRESHOLD,
    MIN_THRESHOLD,
    SETTINGS_KEY,
    StarboardSettings,
    clamp_threshold,
    clean_emoji,
    settings_from_config,
    settings_payload,
)
from stoney_verify.ui.picker import DankChannelSelect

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
    missing = _missing(settings)
    if missing:
        embed.add_field(name="Still needed", value=" • ".join(missing), inline=False)
    embed.set_footer(text="Messages from NSFW channels are only saved to an NSFW starboard channel.")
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
        updated = StarboardSettings(
            enabled=settings.enabled,
            channel_id=settings.channel_id,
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
            updated = StarboardSettings(
                enabled=settings.enabled, channel_id=int(channel.id),
                emoji=settings.emoji, threshold=settings.threshold,
            )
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
        updated = StarboardSettings(
            enabled=not settings.enabled, channel_id=settings.channel_id,
            emoji=settings.emoji, threshold=settings.threshold,
        )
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
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings))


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
    updated = StarboardSettings(enabled=settings.enabled, channel_id=int(channel.id), emoji=settings.emoji, threshold=settings.threshold)
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that channel. Try again.")
    await _reply(interaction, f"✅ Starboard posts now go to {channel.mention}.", embed=_panel_embed(interaction.guild, updated))


@starboard_group.command(name="emoji", description="Set the starboard emoji (server managers).")
@app_commands.describe(emoji="Emoji that counts as a star, e.g. ⭐")
async def emoji_command(interaction: discord.Interaction, emoji: str) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can change starboard settings.")
    settings = await _load_settings(interaction.guild.id)
    updated = StarboardSettings(enabled=settings.enabled, channel_id=settings.channel_id, emoji=clean_emoji(emoji), threshold=settings.threshold)
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that change. Try again.")
    await _reply(interaction, f"✅ Starboard now counts {updated.emoji} reactions.", embed=_panel_embed(interaction.guild, updated))


@starboard_group.command(name="threshold", description="Set how many stars a message needs (1–25, server managers).")
@app_commands.describe(count="Stars needed, 1 to 25")
async def threshold_command(interaction: discord.Interaction, count: app_commands.Range[int, MIN_THRESHOLD, MAX_THRESHOLD]) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can change starboard settings.")
    settings = await _load_settings(interaction.guild.id)
    updated = StarboardSettings(enabled=settings.enabled, channel_id=settings.channel_id, emoji=settings.emoji, threshold=clamp_threshold(count))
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
