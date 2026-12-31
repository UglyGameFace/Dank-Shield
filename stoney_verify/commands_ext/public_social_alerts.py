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
    TEMPLATE_VARIABLES,
    TWITCH_END_MODES,
    FollowCapReached,
    SocialAlertsSettings,
    SocialAlertsUnavailable,
    add_follow,
    classify_input,
    list_follows,
    parse_keywords,
    parse_settings,
    remove_follow,
    settings_from_config,
    settings_payload,
    twitch_configured,
    update_follow_settings,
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
    kind = {"rss": "Feed", "youtube": "YouTube", "twitch": "Twitch", "bluesky": "Bluesky"}.get(str(follow["source_type"]), "Feed")
    extras = []
    if str(follow.get("alert_template") or "").strip():
        extras.append("custom message")
    if int(follow.get("ping_role_id") or 0) > 0:
        extras.append("role ping")
    if parse_keywords(follow.get("keywords")):
        extras.append("keywords")
    suffix = f" ({', '.join(extras)})" if extras else ""
    return f"{kind}: {follow['display_name']}{suffix}"


def _follow_summary(follow: dict[str, Any]) -> str:
    template = str(follow.get("alert_template") or "").strip()
    keywords = parse_keywords(follow.get("keywords"))
    ping = int(follow.get("ping_role_id") or 0)
    lines = [
        f"**{_source_label(follow)}**",
        f"Custom message: {template if template else 'the standard alert'}",
        f"Ping role: <@&{ping}>" if ping else "Ping role: none",
        f"Keywords: {', '.join(keywords) if keywords else 'all posts alert'}",
    ]
    if str(follow.get("source_type")) == "twitch":
        mode = str(follow.get("twitch_end_mode") or "summary")
        lines.append(f"When the stream ends: {mode}")
    return "\n".join(lines)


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
            "Make an alert your own",
            "Use **Edit a Follow** to give any follow a custom message "
            f"({' '.join(TEMPLATE_VARIABLES)} are filled in for you), a role to ping "
            "(never @everyone), and keywords so only matching posts alert. "
            "Bluesky handles work too: paste bluesky:NAME or a bsky.app profile link.",
        ),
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
    embed.set_footer(text="Paste a feed link, a YouTube channel link or ID, twitch:NAME, or bluesky:NAME to follow.")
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


class _FollowTextModal(discord.ui.Modal):
    """One text setting for one follow (custom message or keywords)."""

    value = discord.ui.TextInput(label="Value", max_length=500, required=False)

    def __init__(self, *, owner_id: int, follow: dict[str, Any], field: str, title: str, label: str, current: str) -> None:
        super().__init__(title=title)
        self.owner_id = int(owner_id)
        self.follow = follow
        self.field = field
        self.value.label = label
        self.value.default = current

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await _reply(interaction, "Only the member who opened this panel can use it.")
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change follow settings.")
        try:
            saved = await update_follow_settings(
                interaction.guild.id, str(self.follow["source_type"]),
                str(self.follow["source_key"]), **{self.field: str(self.value.value or "")},
            )
        except SocialAlertsUnavailable:
            return await _reply(interaction, "Alert storage is not ready yet. Nothing was saved.")
        if not saved:
            return await _reply(interaction, "That follow is gone. Nothing was saved.")
        await _reply(interaction, f"✅ Saved. {_follow_summary({**self.follow, self.field: str(self.value.value or '')})}")


class FollowSettingsView(discord.ui.View):
    """Per-follow extras: custom message, keywords, ping role, and (for
    Twitch) what happens to the alert when the stream ends."""

    def __init__(self, *, owner_id: int, follow: dict[str, Any]) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.follow = follow
        if str(follow.get("source_type")) != "twitch":
            self.remove_item(self.end_mode_button)
        else:
            mode = str(follow.get("twitch_end_mode") or "summary")
            self.end_mode_button.label = f"Stream Ends: {mode.title()}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    async def _save(self, interaction: discord.Interaction, **fields: Any) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change follow settings.")
        try:
            saved = await update_follow_settings(
                interaction.guild.id, str(self.follow["source_type"]),
                str(self.follow["source_key"]), **fields,
            )
        except SocialAlertsUnavailable:
            return await _reply(interaction, "Alert storage is not ready yet. Nothing was saved.")
        if not saved:
            return await _reply(interaction, "That follow is gone. Nothing was saved.")
        self.follow = {**self.follow, **fields}
        await _reply(interaction, f"✅ Saved.\n{_follow_summary(self.follow)}")

    @discord.ui.button(label="Set Custom Message", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def message_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change follow settings.")
        await interaction.response.send_modal(_FollowTextModal(
            owner_id=self.owner_id, follow=self.follow, field="alert_template",
            title="Custom alert message",
            label=f"Message — variables: {' '.join(TEMPLATE_VARIABLES)}",
            current=str(self.follow.get("alert_template") or ""),
        ))

    @discord.ui.button(label="Set Keywords", emoji="🔎", style=discord.ButtonStyle.secondary, row=0)
    async def keywords_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change follow settings.")
        await interaction.response.send_modal(_FollowTextModal(
            owner_id=self.owner_id, follow=self.follow, field="keywords",
            title="Alert keywords",
            label="Only alert when a post mentions (comma-separated, blank = all)",
            current=str(self.follow.get("keywords") or ""),
        ))

    @discord.ui.button(label="Stream Ends: Summary", emoji="📴", style=discord.ButtonStyle.secondary, row=1)
    async def end_mode_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        current = str(self.follow.get("twitch_end_mode") or "summary")
        nxt = TWITCH_END_MODES[(TWITCH_END_MODES.index(current) + 1) % len(TWITCH_END_MODES)] \
            if current in TWITCH_END_MODES else "summary"
        button.label = f"Stream Ends: {nxt.title()}"
        await self._save(interaction, twitch_end_mode=nxt)

    @discord.ui.button(label="Clear Extras", emoji="🧹", style=discord.ButtonStyle.secondary, row=1)
    async def clear_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._save(interaction, alert_template="", ping_role_id=0, keywords="")

    @discord.ui.select(
        cls=discord.ui.RoleSelect, placeholder="Ping this role on alerts (pick none to clear)",
        min_values=0, max_values=1, row=2,
    )
    async def ping_role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        role_id = int(select.values[0].id) if select.values else 0
        await self._save(interaction, ping_role_id=role_id)


class FollowPickerView(discord.ui.View):
    def __init__(self, *, owner_id: int, follows: list[dict[str, Any]]) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.follows = {f"{f['source_type']}|{f['source_key']}": f for f in follows}
        options = [
            discord.SelectOption(label=_source_label(f)[:100], value=key)
            for key, f in list(self.follows.items())[:25]
        ]
        select = discord.ui.Select(placeholder="Which follow do you want to edit?", options=options, row=0)
        select.callback = self._picked
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True

    async def _picked(self, interaction: discord.Interaction) -> None:
        select = self.children[0]
        key = str(select.values[0]) if getattr(select, "values", None) else ""
        follow = self.follows.get(key)
        if follow is None:
            return await _reply(interaction, "That follow is gone. Open the panel again.")
        await _reply(
            interaction, _follow_summary(follow),
            view=FollowSettingsView(owner_id=self.owner_id, follow=follow),
        )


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

    @discord.ui.button(label="Edit a Follow", emoji="🎛️", style=discord.ButtonStyle.secondary, row=0)
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _manager(interaction):
            return await _reply(interaction, "Only server managers can change follow settings.")
        try:
            follows = await list_follows(interaction.guild.id)
        except SocialAlertsUnavailable:
            return await _reply(interaction, "Alert storage is not ready yet.")
        if not follows:
            return await _reply(interaction, "This server is not following anyone yet. Use Follow a Creator first.")
        await _reply(
            interaction, "Pick the follow to edit — custom message, ping role, keywords, and more.",
            view=FollowPickerView(owner_id=self.owner_id, follows=follows),
        )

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
