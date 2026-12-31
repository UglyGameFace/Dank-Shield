from __future__ import annotations

"""Historical analytics inside /dank analytics (G5).

Panel path (depth <= 3 from /dank): /dank -> analytics -> panel.
Main view buttons (7, inside the 9-per-view mobile limit): Last 7 /
30 / 90 Days, Last Year, All Time, Busiest Times, and More Views —
which opens a second view with Top Channels, Top Members, Channel
History, Heatmap, Dead Channels, and Export CSV. Every press answers
with plain-English numbers — never a raw table dump in chat; the
raw daily aggregates are the CSV file.

Deepening Slice 5 (2026-12-31) added the 90/365/all windows (the
aggregates were always kept indefinitely), Top Members (per-member
daily aggregate; counting starts with this slice — the view says
so), Channel History (one channel over the last 30 days), and the
hour x weekday Heatmap.

Honest limits, stated in the panel itself: counting starts the day
this feature goes live (there is no backfill of old messages), times
are UTC. Voice time IS tracked since the deepening voice sweep
(Slice 6): whole minutes per channel and member, AFK channel
excluded, shown by the Voice Time view. A server with no counted days yet gets
"Not enough data yet — check back tomorrow." instead of zeros
presented as fact.
"""

import io
from datetime import date, datetime, timezone
from typing import Any

import discord
from discord import app_commands

from .public_setup_group import dank_group
from stoney_verify.analytics_runtime import install_analytics_runtime
from stoney_verify.analytics_service import (
    EMPTY_STATE_TEXT,
    AnalyticsUnavailable,
    channel_history,
    daily_csv,
    dead_channels,
    fetch_member_window,
    fetch_voice_window,
    fetch_window,
    format_hour,
    render_heatmap,
    rollup_recent,
    summarize,
    summarize_members,
    summarize_voice,
)
from stoney_verify.ui.picker import DankChannelSelect

_REGISTERED = False
analytics_group = app_commands.Group(name="analytics", description="Server history: activity, growth, busiest times, dead channels.")
DEAD_QUIET_DAYS = 7


async def _reply(interaction: discord.Interaction, content: str | None = None, **kwargs: Any) -> None:
    payload = dict(content=content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
    if interaction.response.is_done():
        await interaction.followup.send(**payload)
    else:
        await interaction.response.send_message(**payload)


def _channel_name(guild: discord.Guild, channel_id: int) -> str:
    channel = guild.get_channel(int(channel_id))
    return f"#{channel.name}" if channel is not None else f"channel {channel_id}"


async def _load(interaction: discord.Interaction, days: int):
    """Roll up fresh, then fetch the window. None = storage not ready."""
    try:
        await rollup_recent(interaction.guild.id)
        return await fetch_window(interaction.guild.id, days=days)
    except AnalyticsUnavailable:
        return None


async def _load_members(interaction: discord.Interaction, days: int):
    """Roll up fresh, then fetch per-member rows. None = not ready."""
    try:
        await rollup_recent(interaction.guild.id)
        return await fetch_member_window(interaction.guild.id, days=days)
    except AnalyticsUnavailable:
        return None


async def _load_voice(interaction: discord.Interaction, days: int):
    """Fetch per-channel/per-member voice rows. None = not ready."""
    try:
        return await fetch_voice_window(interaction.guild.id, days=days)
    except AnalyticsUnavailable:
        return None


def _voice_minutes_text(minutes: int) -> str:
    minutes = int(minutes)
    hours, rest = divmod(minutes, 60)
    if hours:
        return f"{hours}h {rest}m" if rest else f"{hours}h"
    return f"{minutes}m"


ALL_TIME_DAYS = 3650  # the "all" window: aggregates are kept indefinitely


def _base_embed(guild: discord.Guild) -> discord.Embed:
    embed = discord.Embed(title="📊 Server Analytics", color=discord.Color.blurple())
    embed.set_footer(
        text="Counting started when this feature went live — older messages are not backfilled. "
             "Times are UTC. Voice time is counted in whole minutes from the voice update onward."
    )
    return embed


def _empty_embed(guild: discord.Guild) -> discord.Embed:
    embed = _base_embed(guild)
    embed.description = (
        f"**{EMPTY_STATE_TEXT}**\n"
        "Analytics count messages, joins, and leaves from today onward. "
        "Once a day or two of activity is counted, this panel shows busiest times, "
        "growth, top channels, and quiet channels."
    )
    return embed


def _not_ready_embed(guild: discord.Guild) -> discord.Embed:
    embed = _base_embed(guild)
    embed.description = "Analytics storage is not ready yet, so nothing is being counted right now."
    return embed


def _overview_embed(guild: discord.Guild, daily: list, hourly: list, days: int) -> discord.Embed:
    summary = summarize(daily, hourly)
    if not summary.has_data:
        return _empty_embed(guild)
    embed = _base_embed(guild)
    net = summary.net_growth
    embed.description = (
        "Everything counted so far, in plain numbers."
        if days >= ALL_TIME_DAYS
        else f"Your server's last **{days} days**, in plain numbers."
    )
    embed.add_field(name="Messages", value=f"{summary.total_messages:,}", inline=True)
    embed.add_field(name="Members joined", value=f"{summary.joins:,}", inline=True)
    embed.add_field(name="Members left", value=f"{summary.leaves:,}", inline=True)
    embed.add_field(
        name="Growth",
        value=f"{'Up' if net > 0 else 'Down' if net < 0 else 'Flat'} by {abs(net):,} member{'s' if abs(net) != 1 else ''}",
        inline=False,
    )
    if summary.top_channels:
        top_id, top_count = summary.top_channels[0]
        embed.add_field(
            name="Busiest channel",
            value=f"{_channel_name(guild, top_id)} — {top_count:,} messages",
            inline=False,
        )
    return embed


def _busiest_embed(guild: discord.Guild, daily: list, hourly: list) -> discord.Embed:
    summary = summarize(daily, hourly)
    if not summary.has_data:
        return _empty_embed(guild)
    embed = _base_embed(guild)
    lines = []
    if summary.busiest_hour is not None:
        lines.append(f"**Busiest hour:** around {format_hour(summary.busiest_hour)} UTC")
    if summary.busiest_weekday:
        lines.append(f"**Busiest day:** {summary.busiest_weekday}")
    embed.description = "When this server is most active (last 30 days):\n" + "\n".join(lines) if lines else f"**{EMPTY_STATE_TEXT}**"
    return embed


def _top_channels_embed(guild: discord.Guild, daily: list, hourly: list) -> discord.Embed:
    summary = summarize(daily, hourly)
    if not summary.has_data:
        return _empty_embed(guild)
    embed = _base_embed(guild)
    if not summary.top_channels:
        embed.description = "No messages counted yet in the last 30 days."
        return embed
    lines = [
        f"{rank}. {_channel_name(guild, channel_id)} — {count:,} messages"
        for rank, (channel_id, count) in enumerate(summary.top_channels, start=1)
    ]
    embed.description = "**Top channels (last 30 days)**\n" + "\n".join(lines)
    return embed


def _top_members_embed(guild: discord.Guild, member_rows: list) -> discord.Embed:
    embed = _base_embed(guild)
    top = summarize_members(member_rows, limit=10)
    if not top:
        embed.description = (
            "No member message counts yet. Member counting started with the latest "
            "analytics update, so this fills in as people post — it is never backfilled."
        )
        return embed
    lines = [
        f"{rank}. <@{user_id}> — {count:,} messages"
        for rank, (user_id, count) in enumerate(top, start=1)
    ]
    embed.description = "**Top members (last 30 days)**\n" + "\n".join(lines)
    return embed


def _voice_embed(guild: discord.Guild, voice_rows: list) -> discord.Embed:
    embed = _base_embed(guild)
    summary = summarize_voice(voice_rows)
    if not summary["total_minutes"]:
        embed.description = (
            "No voice time counted yet in the last 30 days. Voice time is counted in "
            "whole minutes from when the voice update shipped — time in the AFK "
            "channel does not count."
        )
        return embed
    lines = [
        f"**Total voice time (last 30 days):** {_voice_minutes_text(summary['total_minutes'])} "
        f"across {summary['active_members']} member(s)."
    ]
    if summary["top_channel"]:
        channel_id, minutes = summary["top_channel"]
        lines.append(f"Busiest voice channel: {_channel_name(guild, channel_id)} — {_voice_minutes_text(minutes)}")
    if summary["top_member"]:
        user_id, minutes = summary["top_member"]
        lines.append(f"Most time in voice: <@{user_id}> — {_voice_minutes_text(minutes)}")
    lines.append("Time in the AFK channel does not count.")
    embed.description = "\n".join(lines)
    return embed


def _heatmap_embed(guild: discord.Guild, daily: list, hourly: list) -> discord.Embed:
    summary = summarize(daily, hourly)
    if not summary.has_data:
        return _empty_embed(guild)
    embed = _base_embed(guild)
    embed.description = (
        "**When this server talks (last 90 days)** — each row is a day of the week, "
        "each column an hour (UTC). Fuller blocks mean more messages.\n"
        f"```\n{render_heatmap(hourly)}\n```"
    )
    return embed


def _channel_history_embed(guild: discord.Guild, daily: list, channel_id: int) -> discord.Embed:
    embed = _base_embed(guild)
    history = channel_history(daily, int(channel_id), today=datetime.now(timezone.utc).date())
    name = _channel_name(guild, int(channel_id))
    if not history["total"]:
        embed.description = f"**{name}** has no counted messages in the last 30 days."
        return embed
    lines = [f"**{name}** — {history['total']:,} messages over the last 30 days, on {history['active_days']} active day(s)."]
    if history["best_day"] is not None:
        lines.append(f"Busiest day: **{history['best_day'].strftime('%b %d')}** with {history['best_count']:,} messages.")
    lines.append("\nLast 7 days:")
    for day, count in history["recent"]:
        lines.append(f"• {day.strftime('%a %b %d')}: {count:,}")
    embed.description = "\n".join(lines)
    return embed


def _dead_channels_embed(guild: discord.Guild, daily: list) -> discord.Embed:
    summary = summarize(daily, [])
    if not summary.has_data:
        return _empty_embed(guild)
    embed = _base_embed(guild)
    text_channels = [c for c in guild.channels if isinstance(c, discord.TextChannel)]
    dead = dead_channels(
        [c.id for c in text_channels], daily,
        today=datetime.now(timezone.utc).date(), quiet_days=DEAD_QUIET_DAYS,
    )
    if not dead:
        embed.description = f"Good news — every text channel has had a message in the last {DEAD_QUIET_DAYS} days."
        return embed
    names = [f"• {_channel_name(guild, channel_id)}" for channel_id in dead[:20]]
    extra = f"\n…and {len(dead) - 20} more." if len(dead) > 20 else ""
    embed.description = (
        f"**Quiet channels** — no messages in the last {DEAD_QUIET_DAYS} days "
        "(counting only goes back to when analytics went live):\n" + "\n".join(names) + extra
    )
    return embed


class _OwnerGate:
    owner_id: int

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _reply(interaction, "Only the member who opened this panel can use it.")
            return False
        return True


class AnalyticsPanelView(_OwnerGate, discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def _show(self, interaction: discord.Interaction, days: int, builder: Any) -> None:
        loaded = await _load(interaction, days)
        if loaded is None:
            return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
        daily, hourly = loaded
        await _reply(interaction, None, embed=builder(interaction.guild, daily, hourly))

    @discord.ui.button(label="Last 7 Days", emoji="📅", style=discord.ButtonStyle.primary, row=0)
    async def seven_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, 7, lambda g, d, h: _overview_embed(g, d, h, 7))

    @discord.ui.button(label="Last 30 Days", emoji="🗓️", style=discord.ButtonStyle.primary, row=0)
    async def thirty_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, 30, lambda g, d, h: _overview_embed(g, d, h, 30))

    @discord.ui.button(label="Last 90 Days", emoji="📆", style=discord.ButtonStyle.primary, row=0)
    async def ninety_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, 90, lambda g, d, h: _overview_embed(g, d, h, 90))

    @discord.ui.button(label="Last Year", emoji="🗓️", style=discord.ButtonStyle.secondary, row=1)
    async def year_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, 365, lambda g, d, h: _overview_embed(g, d, h, 365))

    @discord.ui.button(label="All Time", emoji="♾️", style=discord.ButtonStyle.secondary, row=1)
    async def all_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, ALL_TIME_DAYS, lambda g, d, h: _overview_embed(g, d, h, ALL_TIME_DAYS))

    @discord.ui.button(label="Busiest Times", emoji="🔥", style=discord.ButtonStyle.secondary, row=1)
    async def busiest_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, 30, _busiest_embed)

    @discord.ui.button(label="More Views", emoji="🔎", style=discord.ButtonStyle.success, row=2)
    async def more_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = _base_embed(interaction.guild)
        embed.description = (
            "More ways to look at the counted days: top channels, top members, "
            "one channel's history, the busy-hours heatmap, quiet channels, "
            "and the full CSV export."
        )
        await _reply(interaction, None, embed=embed, view=AnalyticsMoreView(owner_id=interaction.user.id))


class AnalyticsMoreView(_OwnerGate, discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

    async def _show(self, interaction: discord.Interaction, days: int, builder: Any) -> None:
        loaded = await _load(interaction, days)
        if loaded is None:
            return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
        daily, hourly = loaded
        await _reply(interaction, None, embed=builder(interaction.guild, daily, hourly))

    @discord.ui.button(label="Top Channels", emoji="🏆", style=discord.ButtonStyle.secondary, row=0)
    async def top_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, 30, _top_channels_embed)

    @discord.ui.button(label="Top Members", emoji="⭐", style=discord.ButtonStyle.secondary, row=0)
    async def members_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        rows = await _load_members(interaction, 30)
        if rows is None:
            return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
        await _reply(interaction, None, embed=_top_members_embed(interaction.guild, rows))

    @discord.ui.button(label="Channel History", emoji="📜", style=discord.ButtonStyle.secondary, row=0)
    async def channel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reply(
            interaction, "Pick a channel to see its last 30 days.",
            view=ChannelHistoryPickView(owner_id=interaction.user.id),
        )

    @discord.ui.button(label="Heatmap", emoji="🗺️", style=discord.ButtonStyle.secondary, row=1)
    async def heatmap_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, 90, _heatmap_embed)

    @discord.ui.button(label="Voice Time", emoji="🎙️", style=discord.ButtonStyle.secondary, row=1)
    async def voice_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        rows = await _load_voice(interaction, 30)
        if rows is None:
            return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
        await _reply(interaction, None, embed=_voice_embed(interaction.guild, rows))

    @discord.ui.button(label="Dead Channels", emoji="🕸️", style=discord.ButtonStyle.secondary, row=1)
    async def dead_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        loaded = await _load(interaction, 30)
        if loaded is None:
            return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
        daily, _hourly = loaded
        await _reply(interaction, None, embed=_dead_channels_embed(interaction.guild, daily))

    @discord.ui.button(label="Export CSV", emoji="⬇️", style=discord.ButtonStyle.secondary, row=1)
    async def csv_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        loaded = await _load(interaction, ALL_TIME_DAYS)
        if loaded is None:
            return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
        daily, _hourly = loaded
        if not daily:
            return await _reply(interaction, None, embed=_empty_embed(interaction.guild))
        handle = discord.File(io.BytesIO(daily_csv(daily).encode("utf-8")), filename="server-analytics-daily.csv")
        await _reply(
            interaction,
            "Here is the daily analytics export (one row per day per channel; channel 0 is the server-wide joins/leaves row).",
            file=handle,
        )


class ChannelHistoryPickView(_OwnerGate, discord.ui.View):
    def __init__(self, *, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)

        async def _picked(interaction: discord.Interaction, channel_id: int) -> None:
            loaded = await _load(interaction, 30)
            if loaded is None:
                return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
            daily, _hourly = loaded
            await _reply(interaction, None, embed=_channel_history_embed(interaction.guild, daily, channel_id))

        self.add_item(DankChannelSelect(on_pick=_picked, placeholder="Pick a channel…"))


async def open_analytics_panel(interaction: discord.Interaction) -> None:
    """Plain panel opener — callable from other surfaces (e.g. /dank home routes).

    ``panel_command`` below is a discord.py ``Command`` object once the
    group decorator wraps it, so it is NOT callable as a plain function;
    anything routing to this panel must call this coroutine instead.
    """
    if interaction.guild is None:
        return await _reply(interaction, "Open this inside a server.")
    loaded = await _load(interaction, 30)
    if loaded is None:
        return await _reply(interaction, None, embed=_not_ready_embed(interaction.guild))
    daily, hourly = loaded
    await _reply(
        interaction, None,
        embed=_overview_embed(interaction.guild, daily, hourly, 30),
        view=AnalyticsPanelView(owner_id=interaction.user.id),
    )


@analytics_group.command(name="panel", description="Open server analytics: activity, growth, busiest times, dead channels.")
async def panel_command(interaction: discord.Interaction) -> None:
    return await open_analytics_panel(interaction)


def register_public_analytics(bot: Any, tree: Any) -> None:
    global _REGISTERED
    install_analytics_runtime(bot)
    from stoney_verify.voice_activity_runtime import install_voice_activity_runtime

    install_voice_activity_runtime(bot)
    if _REGISTERED:
        return
    try:
        dank_group.add_command(analytics_group)
    except Exception:
        pass  # already attached (reload)
    _REGISTERED = True


__all__ = ["analytics_group", "open_analytics_panel", "register_public_analytics"]
