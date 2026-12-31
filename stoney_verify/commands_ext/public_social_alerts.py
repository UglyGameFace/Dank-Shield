from __future__ import annotations

"""Social / stream alerts inside /dank alerts (G3).

Panel path (depth <= 3 from /dank): /dank alerts panel -> buttons to
turn alerts on/off (server managers), follow a creator (paste box),
list follows, and check Twitch status. The alert channel is set with
/dank alerts channel (Discord's own channel picker). One source of
truth: social_alerts_settings_v1 in the canonical guild config for
on/off + channel; the follows themselves live in Postgres.

What a manager can paste: any RSS/Atom feed link, a YouTube channel
link or channel ID (key-free channel RSS), or a Twitch name written as
twitch:NAME. Twitch alerts stay dormant until the bot has Twitch API
credentials in its environment — the panel says so in plain words.
"""

from typing import Any

import discord
from discord import app_commands

from .public_owner_authority import interaction_has_manage_guild_authority
from .public_setup_group import dank_group
from stoney_verify.guild_config import get_guild_config, upsert_guild_config
from stoney_verify.social_alerts_service import (
    MAX_FOLLOWS_PER_GUILD,
    SETTINGS_KEY,
    FollowCapReached,
    SocialAlertsSettings,
    SocialAlertsUnavailable,
    add_follow,
    classify_input,
    list_follows,
    parse_settings,
    remove_follow,
    settings_from_config,
    settings_payload,
    twitch_configured,
)

_REGISTERED = False
alerts_group = app_commands.Group(name="alerts", description="Creator and stream alerts for new posts and streams.")


async def _reply(interaction: discord.Interaction, content: str, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _manager(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction_has_manage_guild_authority(interaction)


async def _load_settings(guild_id: int) -> SocialAlertsSettings:
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save_settings(guild_id: int, settings: SocialAlertsSettings) -> bool:
    try:
        await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})
        return await _load_settings(guild_id) == settings
    except Exception:
        return False


def _source_label(follow: dict[str, Any]) -> str:
    kind = {"rss": "Feed", "youtube": "YouTube", "twitch": "Twitch"}.get(str(follow["source_type"]), "Feed")
    return f"{kind}: {follow['display_name']}"


def _panel_embed(guild: discord.Guild, settings: SocialAlertsSettings, follows: list[dict[str, Any]] | None) -> discord.Embed:
    embed = discord.Embed(
        title="📣 Creator & Stream Alerts",
        description=(
            "Follow a creator and this server gets one post here when they "
            "publish something new or go live. Nothing is ever posted twice.\n"
            "Feeds are checked about every 10 minutes. The first check only "
            "marks what is already there — alerts start with the next new post."
        ),
        color=discord.Color.blurple(),
    )
    channel = guild.get_channel(int(settings.channel_id or 0))
    if follows is None:
        following = ("Following", "Alert storage is not ready yet, so follows can't be listed.")
    elif follows:
        lines = [f"• {_source_label(follow)}" for follow in follows[:MAX_FOLLOWS_PER_GUILD]]
        following = (f"Following ({len(follows)}/{MAX_FOLLOWS_PER_GUILD})", "\n".join(lines))
    else:
        following = ("Following", "Nobody yet. Use the Follow button below or `/dank alerts follow`.")
    fields = [
        ("Alerts are", "On ✅" if settings.enabled else "Off — a server manager can turn them on below."),
        (
            "Alerts go to",
            channel.mention if isinstance(channel, discord.TextChannel) else "No channel set yet. Managers: `/dank alerts channel`",
        ),
        following,
        (
            "Twitch",
            "Connected ✅ — Twitch follows alert when the streamer goes live."
            if twitch_configured() else
            "Not set up yet — Twitch needs its API credentials added to the bot before Twitch follows can alert. "
            "Feed and YouTube follows work without them.",
        ),
    ]
    for name, value in fields:
        embed.add_field(name=name, value=value, inline=False)
    embed.set_footer(text="Paste a feed link, a YouTube channel link or ID, or twitch:NAME to follow.")
    return embed


async def _panel_payload(interaction: discord.Interaction) -> tuple[discord.Embed, Any]:
    settings = await _load_settings(interaction.guild.id)
    try:
        follows = await list_follows(interaction.guild.id)
    except SocialAlertsUnavailable:
        follows = None
    return _panel_embed(interaction.guild, settings, follows), settings


async def _do_follow(interaction: discord.Interaction, raw: str) -> str:
    try:
        spec = classify_input(raw)
    except ValueError as exc:
        return str(exc)
    try:
        added = await add_follow(interaction.guild.id, spec, interaction.user.id)
    except FollowCapReached as exc:
        return str(exc)
    except SocialAlertsUnavailable:
        return "Alert storage is not ready yet. Nothing was saved."
    if not added:
        return "This server already follows that creator."
    if spec.source_type == "twitch" and not twitch_configured():
        return (
            f"✅ Following Twitch streamer **{spec.display_name}** — but Twitch is not set up on the bot yet, "
            "so live alerts start once its API credentials are added. Feed and YouTube follows alert right away."
        )
    return f"✅ Now following **{spec.display_name}**. New posts will be announced here (the first check just marks what's already posted)."


class FollowModal(discord.ui.Modal, title="Follow a creator"):
    link = discord.ui.TextInput(
        label="Feed link, YouTube channel, or twitch:NAME",
        placeholder="https://example.com/feed.xml  ·  UC... channel ID  ·  twitch:someone",
        max_length=300,
    )

    def __init__(self, *, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add follows.")
        await _reply(interaction, await _do_follow(interaction, str(self.link.value)))


class SocialAlertsPanelView(discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    @discord.ui.button(label="Follow a Creator", emoji="➕", style=discord.ButtonStyle.primary, row=0)
    async def follow_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can add follows.")
        await interaction.response.send_modal(FollowModal(owner_id=self.owner_id))

    @discord.ui.button(label="List Follows", emoji="📋", style=discord.ButtonStyle.secondary, row=0)
    async def list_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed, _settings = await _panel_payload(interaction)
        await _reply(interaction, None, embed=embed)

    @discord.ui.button(label="Turn On / Off", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can turn alerts on or off.")
        settings = await _load_settings(interaction.guild.id)
        updated = SocialAlertsSettings(enabled=not settings.enabled, channel_id=settings.channel_id)
        if not await _save_settings(interaction.guild.id, updated):
            return await _reply(interaction, "Couldn't save that change. Try again.")
        note = ""
        if updated.enabled and not updated.channel_id:
            note = " Set the alert channel with `/dank alerts channel` so alerts have somewhere to go."
        embed, _ = await _panel_payload(interaction)
        await _reply(interaction, f"Creator alerts are now **{'on' if updated.enabled else 'off'}** for this server.{note}", embed=embed)


async def open_social_alerts_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    ``panel_command`` below is a discord.py ``Command`` object once the
    group decorator wraps it, so it is NOT callable as a plain function;
    anything routing to this panel must call this coroutine instead.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    embed, _settings = await _panel_payload(interaction)
    await _reply(interaction, None, embed=embed, view=SocialAlertsPanelView(owner_id=interaction.user.id))


@alerts_group.command(name="panel", description="Open the creator alerts panel: follows, on/off, and status.")
async def panel_command(interaction: discord.Interaction) -> None:
    return await open_social_alerts_panel(interaction)


@alerts_group.command(name="follow", description="Follow a creator: feed link, YouTube channel, or twitch:NAME (managers).")
@app_commands.describe(link="Feed URL, YouTube channel URL/ID, or twitch:USERNAME")
async def follow_command(interaction: discord.Interaction, link: str) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can add follows.")
    await _reply(interaction, await _do_follow(interaction, link))


@alerts_group.command(name="unfollow", description="Stop following a creator (managers).")
@app_commands.describe(name="The name shown in the follows list")
async def unfollow_command(interaction: discord.Interaction, name: str) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can remove follows.")
    try:
        follows = await list_follows(interaction.guild.id)
    except SocialAlertsUnavailable:
        return await _reply(interaction, "Alert storage is not ready yet.")
    wanted = name.strip().lower()
    match = next(
        (f for f in follows if wanted in {str(f["source_key"]).lower(), str(f["display_name"]).lower()}),
        None,
    )
    if match is None:
        return await _reply(interaction, f"This server is not following “{name}”. Check `/dank alerts list` for exact names.")
    try:
        removed = await remove_follow(interaction.guild.id, str(match["source_type"]), str(match["source_key"]))
    except SocialAlertsUnavailable:
        return await _reply(interaction, "Alert storage is not ready yet.")
    await _reply(
        interaction,
        f"✅ Stopped following **{match['display_name']}**." if removed else "That follow was already gone.",
    )


@alerts_group.command(name="list", description="List the creators this server follows.")
async def list_command(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    embed, _settings = await _panel_payload(interaction)
    await _reply(interaction, None, embed=embed)


@alerts_group.command(name="channel", description="Choose where creator alerts are posted (managers).")
@app_commands.describe(channel="Channel for new-post and live alerts")
async def channel_command(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    if interaction.guild is None or not _manager(interaction):
        return await _reply(interaction, "Only server managers can set the alert channel.")
    settings = await _load_settings(interaction.guild.id)
    updated = SocialAlertsSettings(enabled=settings.enabled, channel_id=int(channel.id))
    if not await _save_settings(interaction.guild.id, updated):
        return await _reply(interaction, "Couldn't save that channel. Try again.")
    await _reply(interaction, f"✅ Creator alerts will be posted in {channel.mention}.")


def register_public_social_alerts(bot: Any, tree: Any) -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        dank_group.add_command(alerts_group)
    except Exception:
        pass  # already attached (reload)
    _REGISTERED = True


__all__ = ["alerts_group", "open_social_alerts_panel", "register_public_social_alerts"]
