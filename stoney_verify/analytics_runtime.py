from __future__ import annotations

"""Historical analytics runtime: event listeners + rollup worker (G5).

Three additive listeners record events into the analytics ledger:
messages (bots and DMs ignored), member joins, and member leaves.
Counting never blocks or breaks message handling — every failure is
swallowed after a warning, and a missing analytics table simply
counts nothing.

A background worker follows the codebase's existing worker pattern
(see ``social_alerts_runtime``): guilds that recorded an event are
marked dirty, and every few minutes the worker rolls up today and
yesterday (UTC) for each dirty guild. The panel also rolls up on
press, so what a manager sees is never waiting on the worker.

Voice is intentionally not tracked: there is no generic
voice-activity hook in the codebase, and no parallel voice tracker
is built here (see ``analytics_service``).
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import discord

from .analytics_service import (
    AnalyticsUnavailable,
    daily_csv,
    fetch_member_window,
    fetch_voice_window,
    fetch_window,
    heatmap_grid,
    event_from_member,
    event_from_message,
    record_event,
    rollup_recent,
    summarize,
    summarize_members,
    summarize_voice,
)

logger = logging.getLogger(__name__)

_INSTALLED = False
_TASK: asyncio.Task[None] | None = None
TICK_SECONDS = 60
ROLLS_EVERY_TICKS = 5  # roll up dirty guilds about every 5 minutes
_dirty_guilds: set[int] = set()


def mark_dirty(guild_id: int) -> None:
    _dirty_guilds.add(int(guild_id))


async def _record(event: Any, guild_id: int) -> None:
    try:
        if await record_event(event):
            mark_dirty(guild_id)
    except AnalyticsUnavailable:
        return
    except Exception as exc:  # never let analytics break event handling
        logger.warning("analytics record failed guild=%s: %s", guild_id, type(exc).__name__)


async def on_message(message: discord.Message) -> None:
    guild = getattr(message, "guild", None)
    author = getattr(message, "author", None)
    channel = getattr(message, "channel", None)
    if guild is None or author is None or bool(getattr(author, "bot", False)):
        return
    when = getattr(message, "created_at", None) or datetime.now(timezone.utc)
    await _record(
        event_from_message(message.id, guild.id, getattr(channel, "id", 0), when, user_id=getattr(author, "id", 0)),
        int(guild.id),
    )


async def on_member_join(member: discord.Member) -> None:
    guild = getattr(member, "guild", None)
    if guild is None or bool(getattr(member, "bot", False)):
        return
    await _record(
        event_from_member("join", guild.id, member.id, datetime.now(timezone.utc)),
        int(guild.id),
    )


async def on_member_remove(member: discord.Member) -> None:
    guild = getattr(member, "guild", None)
    if guild is None or bool(getattr(member, "bot", False)):
        return
    await _record(
        event_from_member("leave", guild.id, member.id, datetime.now(timezone.utc)),
        int(guild.id),
    )


ANALYTICS_WINDOWS = (7, 30, 90, 365)
_WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _channel_name(guild: Any, channel_id: int) -> str | None:
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    name = str(getattr(channel, "name", "") or "").strip() if channel is not None else ""
    return name or None


async def _member_name(guild: Any, user_id: int) -> str | None:
    member = guild.get_member(int(user_id)) if hasattr(guild, "get_member") else None
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(int(user_id))
        except Exception:
            member = None
    if member is None:
        return None
    name = str(getattr(member, "display_name", "") or getattr(member, "name", "") or "").strip()
    return name or None


async def build_analytics_snapshot(guild: Any, days: Any = 30) -> dict[str, Any]:
    """Dashboard snapshot for one guild + window (bot-command path).

    The analytics aggregates live in the bot's own Postgres
    (``dank_analytics_*``), unreachable from the dashboard's Supabase
    reads — so the dashboard queues an ``analytics_snapshot`` command
    and the bot returns the window's numbers, with channel/member
    names resolved here, where the guild is in hand. Mirrors the
    /dank analytics panel's own math (analytics_service.summarize et
    al.) exactly; nothing is recomputed differently for the web.
    """
    try:
        window = int(days)
    except (TypeError, ValueError):
        window = 30
    if window not in ANALYTICS_WINDOWS:
        window = 30
    guild_id = int(guild.id)
    try:
        await rollup_recent(guild_id)
        daily, hourly = await fetch_window(guild_id, days=window)
        member_rows = await fetch_member_window(guild_id, days=window)
        voice_rows = await fetch_voice_window(guild_id, days=window)
    except AnalyticsUnavailable:
        return {"status": "storage_unavailable", "window_days": window}

    summary = summarize(daily, hourly)
    voice = summarize_voice(voice_rows)

    # Per-day series across the whole window (zero-filled so the
    # dashboard's volume chart shows quiet days as quiet, not missing).
    today = datetime.now(timezone.utc).date()
    per_day: dict[Any, dict[str, int]] = {}
    for row in daily:
        day = row.get("day")
        if day is None:
            continue
        entry = per_day.setdefault(day, {"messages": 0, "joins": 0, "leaves": 0})
        if int(row.get("channel_id") or 0) == 0:
            entry["joins"] += int(row.get("joins") or 0)
            entry["leaves"] += int(row.get("leaves") or 0)
        else:
            entry["messages"] += int(row.get("messages") or 0)
    series = []
    for offset in range(window - 1, -1, -1):
        day = today - timedelta(days=offset)
        entry = per_day.get(day, {"messages": 0, "joins": 0, "leaves": 0})
        series.append(
            {"day": day.isoformat(), "messages": entry["messages"], "joins": entry["joins"], "leaves": entry["leaves"]}
        )

    # Active members: posted a counted message OR spent voice minutes.
    active_ids = {
        int(row.get("user_id") or 0)
        for row in list(member_rows) + list(voice_rows)
        if int(row.get("user_id") or 0)
    }

    # Top channels: message counts from the summary, voice minutes
    # merged in per channel, names resolved from the live guild.
    voice_per_channel: dict[int, int] = {}
    for row in voice_rows:
        channel_id = int(row.get("channel_id") or 0)
        if channel_id:
            voice_per_channel[channel_id] = voice_per_channel.get(channel_id, 0) + int(row.get("minutes") or 0)
    channel_ids = [channel_id for channel_id, _ in summary.top_channels]
    for channel_id in sorted(voice_per_channel, key=lambda cid: -voice_per_channel[cid]):
        if channel_id not in channel_ids:
            channel_ids.append(channel_id)
    message_by_channel = dict(summary.top_channels)
    top_channels = [
        {
            "channel_id": str(channel_id),
            "name": _channel_name(guild, channel_id),
            "messages": int(message_by_channel.get(channel_id, 0)),
            "voice_minutes": int(voice_per_channel.get(channel_id, 0)),
        }
        for channel_id in channel_ids[:5]
    ]
    # The mockup's Top channels mixes the busiest voice channel in with
    # the message leaders. If the top voice channel didn't make the
    # message list, it takes the last slot — a server whose life is in
    # voice (the Lobby: 699 voice minutes vs 67 messages in the first
    # live snapshot) shouldn't have voice invisible on its own page.
    if voice["top_channel"]:
        voice_id, voice_minutes = voice["top_channel"]
        if str(voice_id) not in {row["channel_id"] for row in top_channels}:
            voice_entry = {
                "channel_id": str(voice_id),
                "name": _channel_name(guild, int(voice_id)),
                "messages": int(message_by_channel.get(int(voice_id), 0)),
                "voice_minutes": int(voice_minutes),
            }
            if len(top_channels) >= 5:
                top_channels[-1] = voice_entry
            else:
                top_channels.append(voice_entry)

    top_members = []
    for user_id, messages in summarize_members(member_rows, limit=5):
        top_members.append(
            {"user_id": str(user_id), "name": await _member_name(guild, user_id), "messages": int(messages)}
        )

    grid = heatmap_grid(hourly)
    has_data = bool(summary.has_data or voice["total_minutes"])
    return {
        "status": "ok" if has_data else "empty",
        "window_days": window,
        "days_with_data": int(summary.days_with_data),
        "kpis": {
            "messages": int(summary.total_messages),
            "joins": int(summary.joins),
            "leaves": int(summary.leaves),
            "net_growth": int(summary.net_growth),
            "voice_minutes": int(voice["total_minutes"]),
            "active_members": len(active_ids),
        },
        "series": series,
        "heatmap": grid,
        "weekdays": list(_WEEKDAY_NAMES),
        "top_channels": top_channels,
        "top_members": top_members,
        "csv": daily_csv(daily),
    }


async def rollup_dirty_guilds() -> int:
    """One worker pass: roll up every dirty guild, return how many."""
    guilds = list(_dirty_guilds)
    _dirty_guilds.clear()
    done = 0
    for guild_id in guilds:
        try:
            await rollup_recent(guild_id)
            done += 1
        except AnalyticsUnavailable:
            continue
        except Exception as exc:
            logger.warning("analytics rollup failed guild=%s: %s", guild_id, type(exc).__name__)
    return done


async def _worker() -> None:
    ticks = 0
    while True:
        await asyncio.sleep(TICK_SECONDS)
        ticks += 1
        if ticks % ROLLS_EVERY_TICKS == 0 and _dirty_guilds:
            await rollup_dirty_guilds()


def start_analytics_worker(bot: Any) -> bool:
    global _TASK
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker())
    except RuntimeError:
        return False
    return True


def install_analytics_runtime(bot: Any) -> bool:
    global _INSTALLED
    if _INSTALLED or bool(getattr(bot, "_dank_analytics_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_message, "on_message")
    bot.add_listener(on_member_join, "on_member_join")
    bot.add_listener(on_member_remove, "on_member_remove")
    bot._dank_analytics_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "ANALYTICS_WINDOWS", "build_analytics_snapshot",
    "install_analytics_runtime", "mark_dirty", "on_member_join",
    "on_member_remove", "on_message", "rollup_dirty_guilds",
    "start_analytics_worker",
]
