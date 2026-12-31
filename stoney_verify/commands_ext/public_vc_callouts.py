from __future__ import annotations

"""VC Callouts panel — reached from /dank home / search only.

There is deliberately NO /dank slash child for this feature: the
public contract stays at 24 of 25 children with one slot in
reserve, so discoverability comes from the navigation registry +
home/search route delegating to :func:`open_vc_callouts_panel`
(the same shape temp voice used in PR #1026).

Owner clearance for this feature (2026-12-31): "Yes — go ahead
with processing the content in
~/workspace/dank-vc-callouts-20261231/repo despite this newest
flag".

Panel path (depth <= 3 from /dank home): Home -> Voice &
Accessibility -> VC Callouts.

What it does, in plain words: Dank Shield keeps a pack of
ready-made encouragement messages for voice chat — the owner's
themes: be the first one in, you joining IS the party starting,
hermit crabs welcome, mic on or off, nobody here is a stranger.
A server manager can post the next one right away with **Call the
Crew**, or switch on two automatic nudges (both OFF until a
manager turns them on):

* Dead-VC nudge — posts a callout when every voice channel has
  been empty for 2 hours straight while at least 5 members are
  online, at most once every 6 hours.
* Alone-in-VC nudge — when someone has been alone in a voice
  channel for 5 minutes, posts a warm shout-out naming them and
  their channel, at most once per person every 3 hours.

The pack rotates like a shuffled deck: every message is used once
before any repeats. Callouts never ping @everyone or any member; a
manager may pick ONE role that gets pinged, and that is the only
ping a callout can ever make.

Every press on this panel acknowledges FIRST and only then does
its work, and settings presses re-render this same panel in place
with the new values — no press can time out or strand the member
on a dead panel (the panel-trap lesson).

Settings and rotation state live in the canonical guild config
under ``vc_callouts_v1`` — one source of truth.
"""

from typing import Any, Optional

import discord

from .public_owner_authority import interaction_has_manage_guild_authority
from stoney_verify.guild_config import get_guild_config, get_modlog_channel_id, upsert_guild_config
from stoney_verify.ui.picker import DankChannelSelect, DankRoleSelect
from stoney_verify.vc_callouts_packs import ALONE_MESSAGES, CALLOUT_MESSAGES
from stoney_verify.vc_callouts_runtime import (
    fire_callout,
    install_vc_callouts_runtime,
    most_populated_voice_channel,
)
from stoney_verify.vc_callouts_service import (
    SETTINGS_KEY,
    VcCalloutSettings,
    preview_callouts,
    set_alone_enabled,
    set_channel,
    set_dead_enabled,
    set_ping_role,
    settings_from_config,
    settings_payload,
)

_REGISTERED = False

DEAD_RULE_TEXT = (
    "posts a callout when every voice channel has been empty for "
    "2 hours straight while at least 5 members are online — at "
    "most once every 6 hours."
)
ALONE_RULE_TEXT = (
    "when someone has been alone in a voice channel for 5 minutes, "
    "posts a warm shout-out naming them and pointing at their "
    "channel — at most once per person every 3 hours."
)


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


async def _ack(interaction: discord.Interaction) -> None:
    """Acknowledge FIRST, before any slow work — the panel-trap
    rule. After this, replies go through followup / original-
    response edits."""
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> VcCalloutSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: VcCalloutSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


async def _modlog_channel_id(guild_id: int) -> int:
    try:
        return int(await get_modlog_channel_id(int(guild_id)))
    except Exception:
        return 0


def _channel_label(guild: Any, channel_id: int) -> str:
    if not channel_id:
        return ""
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    if channel is not None:
        return str(getattr(channel, "mention", "") or f"<#{int(channel_id)}>")
    return f"<#{int(channel_id)}>"


def _panel_embed(guild: Any, settings: VcCalloutSettings, *, modlog_channel_id: int = 0) -> discord.Embed:
    embed = discord.Embed(
        title="📣 VC Callouts",
        description=(
            "Ready-made encouragement for voice chat, written so nobody has to "
            "be the brave first join alone. The pack rotates like a shuffled "
            "deck — every message is used once before any repeats.\n\n"
            "A server manager can post the next callout right away with **Call "
            "the Crew**, or switch on the automatic nudges below. Both nudges "
            "start off."
        ),
        color=discord.Color.blurple(),
    )
    if settings.channel_id:
        where = f"Callouts post in {_channel_label(guild, settings.channel_id)}."
    elif modlog_channel_id:
        where = (
            f"No callout channel picked yet — callouts will post in the mod-log "
            f"channel ({_channel_label(guild, modlog_channel_id)}) until a manager picks one below."
        )
    else:
        where = (
            "Nowhere yet — no callout channel is picked and this server has no "
            "mod-log channel set, so nothing can post until a manager picks a "
            "channel below."
        )
    embed.add_field(name="Where callouts post", value=where, inline=False)
    embed.add_field(
        name="The pack",
        value=(
            f"{len(CALLOUT_MESSAGES)} callouts ready, plus {len(ALONE_MESSAGES)} "
            "messages saved just for the alone-in-VC nudge."
        ),
        inline=False,
    )
    embed.add_field(
        name="Dead-VC nudge",
        value=("On — " + DEAD_RULE_TEXT) if settings.dead_enabled else "Off. When on, it " + DEAD_RULE_TEXT,
        inline=False,
    )
    embed.add_field(
        name="Alone-in-VC nudge",
        value=("On — " + ALONE_RULE_TEXT) if settings.alone_enabled else "Off. When on, it fires " + ALONE_RULE_TEXT,
        inline=False,
    )
    embed.add_field(
        name="Role ping",
        value=(
            f"<@&{int(settings.ping_role_id)}> is pinged with each callout. Nobody else is "
            "ever pinged — callouts never use @everyone and never ping members."
            if settings.ping_role_id
            else "Callouts never ping anyone — not @everyone, not members, nobody. A manager can pick one role to ping below."
        ),
        inline=False,
    )
    embed.set_footer(text="Only server managers can press Call the Crew or change these settings.")
    return embed


async def _render_panel_in_place(interaction: discord.Interaction, settings: VcCalloutSettings) -> None:
    """Re-render THIS panel message with fresh values, so the
    member is always looking at a live panel after a press."""
    modlog_id = await _modlog_channel_id(interaction.guild.id)
    await interaction.edit_original_response(
        embed=_panel_embed(interaction.guild, settings, modlog_channel_id=modlog_id),
        view=VcCalloutsPanelView(owner_id=interaction.user.id, settings=settings),
    )


async def _save_channel(interaction: discord.Interaction, channel_id: int) -> None:
    """Save a picked callout channel. Split from the picker
    callback so the save path is testable without Discord's
    select plumbing."""
    if not _manager(interaction):
        return await _reply(interaction, "Only server managers can pick the callout channel.")
    settings = await _load_settings(interaction.guild.id)
    updated = set_channel(settings, int(channel_id))
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that channel. Try again.")
    modlog_id = await _modlog_channel_id(interaction.guild.id)
    await _reply(
        interaction,
        f"✅ Callouts will post in {_channel_label(interaction.guild, int(channel_id))}.",
        embed=_panel_embed(interaction.guild, updated, modlog_channel_id=modlog_id),
        view=VcCalloutsPanelView(owner_id=interaction.user.id, settings=updated),
    )


async def _save_ping_role(interaction: discord.Interaction, role_id: int) -> None:
    """Save (or clear, with role_id 0) the one ping role."""
    if not _manager(interaction):
        return await _reply(interaction, "Only server managers can pick the ping role.")
    settings = await _load_settings(interaction.guild.id)
    updated = set_ping_role(settings, int(role_id))
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that ping role. Try again.")
    modlog_id = await _modlog_channel_id(interaction.guild.id)
    note = (
        f"✅ <@&{int(role_id)}> will be pinged with each callout — and nobody else, ever."
        if role_id
        else "✅ Callouts will ping nobody. Names still show; they just never ping."
    )
    await _reply(
        interaction,
        note,
        embed=_panel_embed(interaction.guild, updated, modlog_channel_id=modlog_id),
        view=VcCalloutsPanelView(owner_id=interaction.user.id, settings=updated),
    )


class ChannelPickView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

        async def _pick(interaction: discord.Interaction, channel: Any) -> None:
            if not isinstance(channel, discord.TextChannel):
                return await _reply(interaction, "Choose a text channel from this server.")
            await _save_channel(interaction, int(channel.id))

        self.add_item(DankChannelSelect(
            author_id=int(owner_id), on_pick=_pick,
            placeholder="Choose the callout text channel…",
            channel_types=[discord.ChannelType.text], row=0,
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


class RolePickView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

        async def _pick(interaction: discord.Interaction, role: Any) -> None:
            await _save_ping_role(interaction, int(role.id))

        self.add_item(DankRoleSelect(
            author_id=int(owner_id), on_pick=_pick,
            placeholder="Choose the one role callouts may ping…",
            row=0,
        ))

        clear = discord.ui.Button(
            label="No Ping Role", emoji="🔕", style=discord.ButtonStyle.secondary, row=1,
        )

        async def _clear(interaction: discord.Interaction) -> None:
            await _save_ping_role(interaction, 0)

        clear.callback = _clear  # type: ignore[method-assign]
        self.add_item(clear)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


class VcCalloutsPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int, settings: VcCalloutSettings) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.settings = settings

        call = discord.ui.Button(
            label="Call the Crew", emoji="📣", style=discord.ButtonStyle.primary, row=0,
        )
        call.callback = self._call_the_crew  # type: ignore[method-assign]
        self.add_item(call)

        preview = discord.ui.Button(
            label="Preview a Few", emoji="👀", style=discord.ButtonStyle.secondary, row=0,
        )
        preview.callback = self._preview  # type: ignore[method-assign]
        self.add_item(preview)

        dead = discord.ui.Button(
            label=f"Dead-VC Nudge: {'On' if settings.dead_enabled else 'Off'}",
            emoji="🌙", style=discord.ButtonStyle.secondary, row=1,
        )
        dead.callback = self._toggle_dead  # type: ignore[method-assign]
        self.add_item(dead)

        alone = discord.ui.Button(
            label=f"Alone-in-VC Nudge: {'On' if settings.alone_enabled else 'Off'}",
            emoji="🦀", style=discord.ButtonStyle.secondary, row=1,
        )
        alone.callback = self._toggle_alone  # type: ignore[method-assign]
        self.add_item(alone)

        channel = discord.ui.Button(
            label="Set Callout Channel", emoji="📍", style=discord.ButtonStyle.secondary, row=2,
        )
        channel.callback = self._pick_channel  # type: ignore[method-assign]
        self.add_item(channel)

        role = discord.ui.Button(
            label="Set Ping Role", emoji="🔔", style=discord.ButtonStyle.secondary, row=2,
        )
        role.callback = self._pick_role  # type: ignore[method-assign]
        self.add_item(role)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    async def _call_the_crew(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can call the crew.")
        await _ack(interaction)
        settings = await _load_settings(interaction.guild.id)
        if not settings.channel_id and not await _modlog_channel_id(interaction.guild.id):
            return await _reply(
                interaction,
                "There's nowhere to post yet. Pick a callout channel with **Set Callout Channel** first — nothing was posted.",
            )
        outcome = await fire_callout(
            interaction.guild,
            kind="manual",
            voice_channel=most_populated_voice_channel(interaction.guild),
        )
        if outcome == "posted":
            note = "✅ Callout posted! The next one in the pack is already lined up — the pack never repeats until every message has been used."
        elif outcome == "no_channel":
            note = "That channel is gone. Pick a callout channel with **Set Callout Channel** — nothing was posted."
        else:
            note = "Couldn't post that callout. Try again in a moment."
        await _reply(interaction, note)

    async def _preview(self, interaction: discord.Interaction) -> None:
        voice = most_populated_voice_channel(interaction.guild)
        samples = preview_callouts(
            server_name=str(getattr(interaction.guild, "name", "") or "this server"),
            channel_mention=getattr(voice, "mention", None),
        )
        body = "\n".join(f"• {sample}" for sample in samples)
        await _reply(
            interaction,
            f"👀 **A few from the pack:**\n{body}\n\nA preview is just a look — it does not use up any messages in the rotation.",
        )

    async def _toggle_dead(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change the nudges.")
        await _ack(interaction)
        settings = await _load_settings(interaction.guild.id)
        updated = set_dead_enabled(settings, not settings.dead_enabled)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        await _render_panel_in_place(interaction, updated)

    async def _toggle_alone(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change the nudges.")
        await _ack(interaction)
        settings = await _load_settings(interaction.guild.id)
        updated = set_alone_enabled(settings, not settings.alone_enabled)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        await _render_panel_in_place(interaction, updated)

    async def _pick_channel(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can pick the callout channel.")
        await _reply(interaction, "Pick the text channel callouts should post in:", view=ChannelPickView(owner_id=self.owner_id))

    async def _pick_role(self, interaction: discord.Interaction) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can pick the ping role.")
        await _reply(
            interaction,
            "Pick the ONE role callouts may ping — or press **No Ping Role** so callouts ping nobody:",
            view=RolePickView(owner_id=self.owner_id),
        )


async def open_vc_callouts_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    Anything routing to this panel must call this coroutine, never a
    group-decorated command object (the 2026-12-30 "/dank levels did
    not respond" bug, PR #1019). This feature has no slash command of
    its own by design — see the module docstring.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    settings = await _load_settings(interaction.guild.id)
    modlog_id = await _modlog_channel_id(interaction.guild.id)
    await _reply(
        interaction,
        None,
        embed=_panel_embed(interaction.guild, settings, modlog_channel_id=modlog_id),
        view=VcCalloutsPanelView(owner_id=interaction.user.id, settings=settings),
    )


def register_public_vc_callouts(bot: Any, tree: Any) -> None:
    """Install the callouts runtime. No slash group is attached:
    the panel is reached through the navigation registry route only,
    keeping the /dank contract at 24 of 25 children."""
    global _REGISTERED
    install_vc_callouts_runtime(bot)
    _REGISTERED = True


__all__ = ["open_vc_callouts_panel", "register_public_vc_callouts"]
