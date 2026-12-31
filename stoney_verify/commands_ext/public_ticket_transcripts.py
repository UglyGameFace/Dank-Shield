from __future__ import annotations

"""Ticket Transcripts panel (G13) — reached from /dank home / search
only.

There is deliberately NO /dank slash child for this feature: the
public contract stays at 24 of 25 children with one slot in reserve,
so discoverability comes from the navigation registry + home/search
route delegating to :func:`open_ticket_transcripts_panel` (the same
shape reaction roles used in PR #1024, custom commands in PR #1025,
and temporary voice channels in PR #1026).

Panel path (depth <= 3 from /dank home): Home -> Ticket Transcripts
-> Turn On or Off / Set Log Channel (house channel picker) / Clear
Log Channel / Refresh.

How it works, in plain words: a server manager turns transcripts on
here. From then on, whenever a ticket is closed, Dank Shield saves a
transcript of the ticket on its own — a readable HTML copy and a
plain text copy, kept on the bot — and, if a log channel is picked,
posts the files in that channel too. The log channel is the server's
existing transcript channel setting (``transcripts_channel_id``, the
same one ticket setup uses) — one source of truth, not a second copy.
Saving is best-effort: a transcript problem never blocks a ticket
from closing.
"""

from typing import Any

import discord

from .public_owner_authority import interaction_has_manage_guild_authority
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.ticket_transcripts_service import (
    LOG_CHANNEL_CONFIG_KEY,
    SETTINGS_KEY,
    TranscriptSettings,
    settings_from_config,
    settings_payload,
)
from stoney_verify.ui.picker import DankChannelSelect

_REGISTERED = False


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> TranscriptSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_enabled(guild_id: int, enabled: bool) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(TranscriptSettings(enabled=bool(enabled)))})
        return bool((await _load_settings(guild_id)).enabled) == bool(enabled)
    except Exception:
        return False


async def _save_log_channel(guild_id: int, channel_id: int) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {LOG_CHANNEL_CONFIG_KEY: int(channel_id)})
        return int((await _load_settings(guild_id)).log_channel_id) == int(channel_id)
    except Exception:
        return False


def _panel_embed(guild: discord.Guild, settings: TranscriptSettings) -> discord.Embed:
    embed = discord.Embed(
        title="🧾 Ticket Transcripts",
        description=(
            "When this is **on**, closing a ticket saves a transcript of it "
            "all by itself — nobody has to press anything. Dank Shield keeps "
            "a readable HTML copy and a plain text copy on the bot, and posts "
            "the files in the log channel below when one is picked.\n\n"
            "Saving a transcript never blocks a ticket from closing: if "
            "anything goes wrong with the transcript, the ticket still closes."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="Save a transcript when a ticket closes",
        value="**On** — closed tickets are saved automatically." if settings.enabled else "**Off** — nothing is saved when tickets close. A server manager can turn it on below.",
        inline=False,
    )
    log_channel = guild.get_channel(int(settings.log_channel_id)) if settings.log_channel_id and hasattr(guild, "get_channel") else None
    embed.add_field(
        name="Log channel (where transcripts are posted)",
        value=(
            f"{log_channel.mention} — transcripts are posted there as files when tickets close."
            if log_channel is not None
            else "No log channel picked yet. Transcripts are still saved on the bot; pick a channel below if you also want them posted in Discord. This is the same transcript channel ticket setup uses."
        ),
        inline=False,
    )
    embed.set_footer(text="Only server managers can change these settings.")
    return embed


class LogChannelPickView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

        async def _pick(interaction: discord.Interaction, channel: Any) -> None:
            if not isinstance(channel, discord.TextChannel):
                return await _reply(interaction, "Choose a text channel from this server.")
            if not _manager(interaction):
                return await _reply(interaction, "Only server managers can pick the log channel.")
            if not await _save_log_channel(interaction.guild.id, int(channel.id)):
                return await _reply(interaction, "Couldn't save that log channel. Try again.")
            settings = await _load_settings(interaction.guild.id)
            await _reply(
                interaction,
                f"✅ Transcripts will be posted in {channel.mention} when tickets close.",
                embed=_panel_embed(interaction.guild, settings),
            )

        self.add_item(DankChannelSelect(
            author_id=int(owner_id), on_pick=_pick,
            placeholder="Choose the transcript log channel…",
            channel_types=[discord.ChannelType.text], row=0,
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


class TicketTranscriptsPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Turn On or Off", emoji="🧾", style=discord.ButtonStyle.primary, row=0)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change transcript settings.")
        settings = await _load_settings(interaction.guild.id)
        new_state = not settings.enabled
        if not await _save_enabled(interaction.guild.id, new_state):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        updated = await _load_settings(interaction.guild.id)
        await _reply(
            interaction,
            "✅ Transcripts are **on** — closing a ticket now saves its transcript." if new_state else "✅ Transcripts are **off** — closing a ticket no longer saves a transcript.",
            embed=_panel_embed(interaction.guild, updated),
        )

    @discord.ui.button(label="Set Log Channel", emoji="📍", style=discord.ButtonStyle.primary, row=0)
    async def log_channel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can pick the log channel.")
        await _reply(interaction, "Pick the text channel transcripts should be posted in when tickets close:", view=LogChannelPickView(owner_id=self.owner_id))

    @discord.ui.button(label="Clear Log Channel", emoji="🧹", style=discord.ButtonStyle.secondary, row=1)
    async def clear_log_channel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change transcript settings.")
        settings = await _load_settings(interaction.guild.id)
        if not settings.log_channel_id:
            return await _reply(interaction, "No log channel is picked, so there's nothing to clear. Transcripts are still saved on the bot.")
        if not await _save_log_channel(interaction.guild.id, 0):
            return await _reply(interaction, "Couldn't clear that log channel. Try again.")
        updated = await _load_settings(interaction.guild.id)
        await _reply(interaction, "✅ Log channel cleared. Transcripts are still saved on the bot when tickets close.", embed=_panel_embed(interaction.guild, updated))

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
        except Exception:
            pass
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings))


async def open_ticket_transcripts_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    Anything routing to this panel must call this coroutine, never a
    group-decorated command object (the 2026-12-30 "/dank levels did
    not respond" bug, PR #1019). This feature has no slash command of
    its own by design — see the module docstring.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings), view=TicketTranscriptsPanelView(owner_id=interaction.user.id))


def register_public_ticket_transcripts(bot: Any, tree: Any) -> None:
    """No slash group is attached and no worker is needed: the panel
    is reached through the navigation registry route only, keeping
    the /dank contract at 24 of 25 children, and the close-time
    transcript hook lives in the canonical ticket close flow."""
    global _REGISTERED
    _REGISTERED = True


__all__ = ["open_ticket_transcripts_panel", "register_public_ticket_transcripts"]
