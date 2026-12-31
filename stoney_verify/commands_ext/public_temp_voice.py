from __future__ import annotations

"""Temporary Voice Channels panel (G12) — reached from /dank home /
search only.

There is deliberately NO /dank slash child for this feature: the
public contract stays at 24 of 25 children with one slot in reserve,
so discoverability comes from the navigation registry + home/search
route delegating to :func:`open_temp_voice_panel` (the same shape
reaction roles used in PR #1024 and custom commands in PR #1025).

Panel path (depth <= 3 from /dank home): Home -> Temporary Voice
Channels -> Set Hub Channel (house channel picker) / Rename My
Channel / Set My Limit (short forms) / Lock or Unlock / Claim This
Channel.

How it works, in plain words: a server manager picks one voice
channel as the hub. When a member joins the hub, Dank Shield makes
them a personal voice channel and moves them into it. The channel
is deleted on its own when everyone leaves it. The member who owns
a temp channel can rename it, set how many people may join, and
lock it (nobody new can connect) or unlock it. If the owner has
left a channel that still has people in it, someone in it can claim
it and become the new owner.

Settings and the list of live temp channels live in the canonical
guild config under ``temp_voice_v1`` — one source of truth. Tracking
the channels there is what lets a restart clean up empty leftovers
instead of stranding them.
"""

from typing import Any, Optional

import discord

from .public_owner_authority import interaction_has_manage_guild_authority
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.temp_voice_runtime import install_temp_voice_runtime
from stoney_verify.temp_voice_service import (
    MAX_TEMP_CHANNELS_PER_GUILD,
    SETTINGS_KEY,
    TempChannel,
    TempVoiceSettings,
    claim_decision,
    clean_name,
    clean_user_limit,
    find_channel,
    find_owned,
    rename_channel,
    set_hub,
    set_locked,
    set_user_limit,
    settings_from_config,
    settings_payload,
    transfer_owner,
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


async def _load_settings(guild_id: int) -> TempVoiceSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: TempVoiceSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


def _voice_channel_of(interaction: discord.Interaction) -> Optional[Any]:
    voice = getattr(interaction.user, "voice", None)
    return getattr(voice, "channel", None) if voice is not None else None


def _can_control(interaction: discord.Interaction, tracked: TempChannel) -> bool:
    return int(interaction.user.id) == int(tracked.owner_id) or _manager(interaction)


async def _apply_lock(guild: discord.Guild, channel: Any, locked: bool) -> bool:
    """Lock = @everyone loses Connect on this channel; unlock restores it."""
    try:
        set_permissions = getattr(channel, "set_permissions", None)
        if set_permissions is not None:
            await set_permissions(guild.default_role, connect=not locked, reason="Dank Shield temp voice lock")
            return True
        overwrites = dict(getattr(channel, "overwrites", {}) or {})
        overwrite = overwrites.get(guild.default_role) or discord.PermissionOverwrite()
        overwrite.connect = not locked
        overwrites[guild.default_role] = overwrite
        await channel.edit(overwrites=overwrites, reason="Dank Shield temp voice lock")
        return True
    except Exception:
        return False


def _panel_embed(guild: discord.Guild, settings: TempVoiceSettings) -> discord.Embed:
    embed = discord.Embed(
        title="🔊 Temporary Voice Channels",
        description=(
            "Pick one voice channel as the **hub**. When a member joins the "
            "hub, Dank Shield makes them a personal voice channel and moves "
            "them into it. The channel is deleted on its own when everyone "
            "leaves it.\n\n"
            "The member who owns a temp channel can rename it, set how many "
            "people may join, and lock it so nobody new can connect. If the "
            "owner has left, someone still in the channel can claim it."
        ),
        color=discord.Color.blurple(),
    )
    hub = guild.get_channel(int(settings.hub_channel_id)) if settings.hub_channel_id and hasattr(guild, "get_channel") else None
    embed.add_field(
        name="Hub channel",
        value=(
            f"{hub.mention} — join it to get your own channel."
            if hub is not None
            else "No hub set yet. A server manager can pick one below — until then, joining voice creates nothing."
        ),
        inline=False,
    )
    if not settings.channels:
        channels_value = "None right now. Join the hub and yours will appear here."
    else:
        lines = []
        for tracked in settings.channels:
            limit = f"up to {tracked.user_limit} people" if tracked.user_limit else "no user limit"
            state = "locked 🔒" if tracked.locked else "open"
            lines.append(f"**{tracked.name or 'Voice channel'}** — owned by <@{int(tracked.owner_id)}>, {limit}, {state}")
        channels_value = "\n".join(lines)
    embed.add_field(
        name=f"Temp channels right now ({len(settings.channels)} of {MAX_TEMP_CHANNELS_PER_GUILD} max)",
        value=channels_value[:1024],
        inline=False,
    )
    embed.set_footer(text="Only server managers can set the hub. Channel controls belong to each channel's owner (managers can help).")
    return embed


class RenameModal(discord.ui.Modal, title="Rename my temp channel"):
    name = discord.ui.TextInput(label="New channel name", max_length=100, required=True, placeholder="e.g. Sam's hangout")

    def __init__(self, *, owner_id: int, channel_id: int, current: str) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.channel_id = int(channel_id)
        self.name.default = current

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        settings = await _load_settings(interaction.guild.id)
        tracked = find_channel(settings, self.channel_id)
        if tracked is None:
            return await _reply(interaction, "That channel is already gone.")
        if not _can_control(interaction, tracked):
            return await _reply(interaction, "Only that channel's owner (or a server manager) can rename it.")
        name = clean_name(str(self.name.value))
        if not name:
            return await _reply(interaction, "Give the channel a name first.")
        channel = interaction.guild.get_channel(int(self.channel_id))
        if channel is not None:
            try:
                await channel.edit(name=name, reason="Dank Shield temp voice rename")
            except Exception:
                return await _reply(interaction, "Couldn't rename that channel. Try again.")
        updated, changed = rename_channel(settings, self.channel_id, name)
        if not changed or not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that name. Try again.")
        await _reply(interaction, f"✅ Your channel is now called **{name}**.", embed=_panel_embed(interaction.guild, updated))


class LimitModal(discord.ui.Modal, title="Set my channel's user limit"):
    limit = discord.ui.TextInput(
        label="How many people may join? (0 = no limit, max 99)",
        max_length=2,
        required=True,
        placeholder="0",
    )

    def __init__(self, *, owner_id: int, channel_id: int, current: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.channel_id = int(channel_id)
        self.limit.default = str(int(current))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        settings = await _load_settings(interaction.guild.id)
        tracked = find_channel(settings, self.channel_id)
        if tracked is None:
            return await _reply(interaction, "That channel is already gone.")
        if not _can_control(interaction, tracked):
            return await _reply(interaction, "Only that channel's owner (or a server manager) can set its limit.")
        limit = clean_user_limit(str(self.limit.value))
        channel = interaction.guild.get_channel(int(self.channel_id))
        if channel is not None:
            try:
                await channel.edit(user_limit=limit, reason="Dank Shield temp voice user limit")
            except Exception:
                return await _reply(interaction, "Couldn't set that limit. Try again.")
        updated, changed = set_user_limit(settings, self.channel_id, limit)
        if not changed or not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that limit. Try again.")
        note = "no user limit" if limit == 0 else f"up to {limit} people"
        await _reply(interaction, f"✅ Your channel now has {note}.", embed=_panel_embed(interaction.guild, updated))


class HubPickView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

        async def _pick(interaction: discord.Interaction, channel: Any) -> None:
            if not isinstance(channel, discord.VoiceChannel):
                return await _reply(interaction, "Choose a voice channel from this server.")
            if not _manager(interaction):
                return await _reply(interaction, "Only server managers can set the hub channel.")
            settings = await _load_settings(interaction.guild.id)
            updated = set_hub(settings, int(channel.id))
            if not await _save_settings(interaction.guild.id, updated):
                return await _reply(interaction, "Couldn't save that hub channel. Try again.")
            await _reply(
                interaction,
                f"✅ The hub is now {channel.mention}. Joining it gives a member their own temp channel.",
                embed=_panel_embed(interaction.guild, updated),
            )

        self.add_item(DankChannelSelect(
            author_id=int(owner_id), on_pick=_pick,
            placeholder="Choose the hub voice channel…",
            channel_types=[discord.ChannelType.voice], row=0,
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


class TempVoicePanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Set Hub Channel", emoji="📍", style=discord.ButtonStyle.primary, row=0)
    async def hub_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can set the hub channel.")
        await _reply(interaction, "Pick the voice channel members join to get their own temp channel:", view=HubPickView(owner_id=self.owner_id))

    @discord.ui.button(label="Rename My Channel", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def rename_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        owned = find_owned(settings, int(interaction.user.id))
        if owned is None:
            return await _reply(interaction, "You don't have a temp channel right now. Join the hub channel first and one will be made for you.")
        await interaction.response.send_modal(RenameModal(owner_id=self.owner_id, channel_id=int(owned.channel_id), current=owned.name))

    @discord.ui.button(label="Set My Limit", emoji="👥", style=discord.ButtonStyle.primary, row=0)
    async def limit_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        settings = await _load_settings(interaction.guild.id)
        owned = find_owned(settings, int(interaction.user.id))
        if owned is None:
            return await _reply(interaction, "You don't have a temp channel right now. Join the hub channel first and one will be made for you.")
        await interaction.response.send_modal(LimitModal(owner_id=self.owner_id, channel_id=int(owned.channel_id), current=int(owned.user_limit)))

    @discord.ui.button(label="Lock / Unlock", emoji="🔒", style=discord.ButtonStyle.secondary, row=1)
    async def lock_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        settings = await _load_settings(interaction.guild.id)
        owned = find_owned(settings, int(interaction.user.id))
        if owned is None:
            return await _reply(interaction, "You don't have a temp channel right now. Join the hub channel first and one will be made for you.")
        channel = interaction.guild.get_channel(int(owned.channel_id))
        if channel is None:
            return await _reply(interaction, "That channel is already gone.")
        locked = not owned.locked
        if not await _apply_lock(interaction.guild, channel, locked):
            return await _reply(interaction, "Couldn't change that channel's lock. Try again.")
        updated, changed = set_locked(settings, int(owned.channel_id), locked)
        if not changed or not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that lock change. Try again.")
        await _reply(
            interaction,
            "✅ Your channel is now **locked** — nobody new can connect." if locked else "✅ Your channel is now **unlocked** — anyone can join.",
            embed=_panel_embed(interaction.guild, updated),
        )

    @discord.ui.button(label="Claim This Channel", emoji="🙋", style=discord.ButtonStyle.secondary, row=1)
    async def claim_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        current = _voice_channel_of(interaction)
        if current is None:
            return await _reply(interaction, "Join the temp channel you want to claim first, then press Claim.")
        settings = await _load_settings(interaction.guild.id)
        tracked = find_channel(settings, int(current.id))
        if tracked is None:
            return await _reply(interaction, "The channel you're in isn't a temp channel, so there's nothing to claim.")
        occupant_ids = [int(getattr(m, "id", 0) or 0) for m in (getattr(current, "members", []) or [])]
        decision = claim_decision(tracked, claimant_id=int(interaction.user.id), occupant_ids=occupant_ids)
        if decision == "own":
            return await _reply(interaction, "This channel is already yours.")
        if decision == "owner_present":
            return await _reply(interaction, "The owner is still in this channel, so it can't be claimed. A channel can only be claimed once its owner has left.")
        if decision == "not_inside":
            return await _reply(interaction, "Join the temp channel you want to claim first, then press Claim.")
        updated, changed = transfer_owner(settings, int(tracked.channel_id), int(interaction.user.id))
        if not changed or not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that claim. Try again.")
        await _reply(interaction, "✅ This channel is yours now — rename it, set its limit, or lock it from this panel.", embed=_panel_embed(interaction.guild, updated))

    @discord.ui.button(label="Refresh", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        settings = await _load_settings(interaction.guild.id)
        await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings))


async def open_temp_voice_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    Anything routing to this panel must call this coroutine, never a
    group-decorated command object (the 2026-12-30 "/dank levels did
    not respond" bug, PR #1019). This feature has no slash command of
    its own by design — see the module docstring.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    await _reply(interaction, None, embed=_panel_embed(interaction.guild, settings), view=TempVoicePanelView(owner_id=interaction.user.id))


def register_public_temp_voice(bot: Any, tree: Any) -> None:
    """Install the voice-state runtime. No slash group is attached:
    the panel is reached through the navigation registry route only,
    keeping the /dank contract at 24 of 25 children."""
    global _REGISTERED
    install_temp_voice_runtime(bot)
    _REGISTERED = True


__all__ = ["open_temp_voice_panel", "register_public_temp_voice"]
