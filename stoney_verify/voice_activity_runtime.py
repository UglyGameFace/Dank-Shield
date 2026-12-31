from __future__ import annotations

"""Voice activity runtime (deepening Slice 6, 2026-12-31).

One voice-state listener feeds the shared :class:`VoiceTracker`.
Every whole-minute credit the tracker produces fans out to both
consumers in the same pass:

* analytics — minutes accumulate into ``dank_analytics_voice_daily``
  (per guild/day/channel/member), and
* leveling — minutes earn voice XP (the guild's per-minute rate,
  scaled by the multiplier chain) through the cooldown-free voice
  award path; earned XP also lands in the weekly gains table, and a
  level-up syncs reward roles and announces like a message level-up.

A sweep task runs every minute (credits are whole minutes, so a
faster tick buys nothing) and, once an hour, checks whether last
week's leaderboard winners still need posting. Counting never
blocks voice handling: every failure is swallowed after a warning.
Sessions are seeded at install from whoever is already in voice;
a restart loses only the open sessions' un-credited partial minutes.
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import discord

from .analytics_service import AnalyticsUnavailable, add_voice_minutes
from .guild_config import get_guild_config, upsert_guild_config
from .leveling_runtime import sync_reward_roles
from .leveling_service import (
    SETTINGS_KEY,
    LevelingUnavailable,
    announce_message_for,
    award_voice_xp,
    claim_weekly_post,
    effective_multiplier,
    is_no_xp,
    record_weekly_gain,
    scaled_award_amount,
    settings_from_config,
    settings_payload,
    week_start_for,
    weekly_leaderboard,
    weekly_post_guilds,
)
from .voice_activity_service import VoiceCredit, VoiceTracker

logger = logging.getLogger(__name__)

_INSTALLED = False
_TASK: asyncio.Task[None] | None = None
TICK_SECONDS = 60
tracker = VoiceTracker()
_last_winners_check: float = 0.0
_BOT_REF: list[Any] = [None]


def _role_ids(member: Any) -> tuple[int, ...]:
    return tuple(int(role.id) for role in getattr(member, "roles", None) or ())


def _is_afk(guild: Any, channel: Any) -> bool:
    afk = getattr(guild, "afk_channel", None)
    return channel is not None and afk is not None and int(getattr(channel, "id", 0)) == int(getattr(afk, "id", 0))


async def _announce_voice_level_up(bot: Any, guild: Any, member: Any, settings: Any, result: Any, granted: list[str], voice_channel: Any) -> None:
    if settings.announce_mode == "off":
        return
    text, updated_settings = announce_message_for(
        settings, user_mention=member.mention, level=result.new_level,
        server_name=str(getattr(guild, "name", "this server")),
    )
    if updated_settings is not None:
        # Same pack-draw persistence as the message flow: save the
        # advanced shuffle-bag, best-effort, never at the cost of
        # the announcement itself.
        try:
            await upsert_guild_config(
                int(guild.id), {SETTINGS_KEY: settings_payload(updated_settings)},
            )
        except Exception as exc:
            logger.warning(
                "voice leveling announce pack save failed guild=%s: %s",
                guild.id, type(exc).__name__,
            )
    if granted:
        text += f" New role: **{', '.join(granted)}**."
    mentions = discord.AllowedMentions(users=[member])
    try:
        if settings.announce_mode == "dm":
            await member.send(text, allowed_mentions=mentions)
            return
        target = None
        if settings.announce_mode == "custom" and settings.announce_channel_id:
            target = guild.get_channel(int(settings.announce_channel_id))
        if target is None:
            target = voice_channel  # text-in-voice works for "channel" mode
        if target is not None:
            await target.send(text, allowed_mentions=mentions)
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("voice leveling announce failed guild=%s mode=%s", guild.id, settings.announce_mode)


async def _apply_credit(bot: Any, credit: VoiceCredit) -> None:
    """Fan one whole-minute credit out to analytics and leveling."""
    today = datetime.now(timezone.utc).date()
    try:
        await add_voice_minutes(credit.guild_id, today, credit.channel_id, credit.user_id, credit.minutes)
    except AnalyticsUnavailable:
        pass
    except Exception as exc:  # analytics must never break voice handling
        logger.warning("voice minutes record failed guild=%s: %s", credit.guild_id, type(exc).__name__)
    try:
        config = await get_guild_config(int(credit.guild_id))
        settings = settings_from_config(config)
        if not settings.enabled or int(settings.voice_xp_per_minute) <= 0:
            return
        if is_no_xp(settings, channel_id=credit.channel_id, role_ids=credit.role_ids):
            return
        multiplier = effective_multiplier(
            settings, channel_id=credit.channel_id, role_ids=credit.role_ids, now_ts=time.time(),
        )
        amount = scaled_award_amount(int(settings.voice_xp_per_minute) * int(credit.minutes), multiplier)
        if amount <= 0:
            return
        result = await award_voice_xp(int(credit.guild_id), int(credit.user_id), amount=amount)
    except LevelingUnavailable:
        return
    except Exception as exc:  # leveling must never break voice handling
        logger.warning("voice xp award failed guild=%s: %s", credit.guild_id, type(exc).__name__)
        return
    if not result.awarded:
        return
    try:
        await record_weekly_gain(int(credit.guild_id), int(credit.user_id), amount=int(result.amount), day=today)
    except Exception as exc:
        logger.warning("voice weekly gain failed guild=%s: %s", credit.guild_id, type(exc).__name__)
    if result.new_level <= result.old_level:
        return
    guild = bot.get_guild(int(credit.guild_id)) if bot is not None else None
    if guild is None:
        return
    member = guild.get_member(int(credit.user_id))
    if member is None:
        return
    granted, _removed = await sync_reward_roles(member, settings, result.new_level)
    voice_channel = guild.get_channel(int(credit.channel_id))
    await _announce_voice_level_up(bot, guild, member, settings, result, granted, voice_channel)


async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
    guild = getattr(member, "guild", None)
    if guild is None or bool(getattr(member, "bot", False)):
        return
    try:
        now = time.time()
        before_channel = getattr(before, "channel", None) if before is not None else None
        after_channel = getattr(after, "channel", None) if after is not None else None
        if before_channel is not None and _is_afk(guild, before_channel):
            before_channel = None
        if after_channel is not None and _is_afk(guild, after_channel):
            after_channel = None
        bot = _BOT_REF[0]
        if before_channel is None and after_channel is not None:
            tracker.join(guild.id, member.id, after_channel.id, now=now, role_ids=_role_ids(member))
        elif before_channel is not None and after_channel is None:
            credit = tracker.leave(guild.id, member.id, now=now)
            if credit is not None:
                await _apply_credit(bot, credit)
        elif before_channel is not None and after_channel is not None and int(before_channel.id) != int(after_channel.id):
            credit = tracker.switch(guild.id, member.id, after_channel.id, now=now, role_ids=_role_ids(member))
            if credit is not None:
                await _apply_credit(bot, credit)
        else:
            tracker.refresh_roles(guild.id, member.id, _role_ids(member))
    except Exception as exc:  # never let voice tracking break voice handling
        logger.warning("voice state tracking failed guild=%s: %s", getattr(guild, "id", "?"), type(exc).__name__)


async def _post_weekly_winners(bot: Any) -> None:
    """Post last week's top-3 gainers, exactly once per guild-week.

    Only guilds whose level-up messages go to a chosen channel can
    receive the post (there is no fixed channel otherwise); the
    levels panel always shows last week's winners either way."""
    today = datetime.now(timezone.utc).date()
    last_week = week_start_for(today) - timedelta(days=7)
    try:
        guild_ids = await weekly_post_guilds(last_week)
    except LevelingUnavailable:
        return
    for guild_id in guild_ids:
        guild = bot.get_guild(int(guild_id)) if bot is not None else None
        if guild is None:
            continue
        try:
            settings = settings_from_config(await get_guild_config(int(guild_id)))
            if not settings.enabled or settings.announce_mode != "custom" or not settings.announce_channel_id:
                continue
            channel = guild.get_channel(int(settings.announce_channel_id))
            if channel is None:
                continue
            rows = await weekly_leaderboard(int(guild_id), week_start=last_week, limit=3)
            if not rows:
                continue
            if not await claim_weekly_post(int(guild_id), last_week):
                continue
            lines = [f"🏆 **Last week's XP winners in {guild.name}:**"]
            for row in rows:
                # Mention markup renders as the winner's username,
                # tappable to their profile; the send below uses
                # AllowedMentions.none(), so winners are named,
                # never pinged.
                lines.append(f"**{row['rank']}.** <@{int(row['user_id'])}> — {row['xp_gained']} XP")
            await channel.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            logger.warning("weekly winners post failed guild=%s: %s", guild_id, type(exc).__name__)


async def _worker(bot: Any) -> None:
    global _last_winners_check
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            for credit in tracker.sweep(now=time.time()):
                await _apply_credit(bot, credit)
        except Exception as exc:
            logger.warning("voice sweep failed: %s", type(exc).__name__)
        if time.time() - _last_winners_check >= 3600:
            _last_winners_check = time.time()
            try:
                await _post_weekly_winners(bot)
            except Exception as exc:
                logger.warning("weekly winners check failed: %s", type(exc).__name__)


def _seed_sessions(bot: Any) -> None:
    now = time.time()
    for guild in getattr(bot, "guilds", None) or ():
        for channel in getattr(guild, "voice_channels", None) or ():
            if _is_afk(guild, channel):
                continue
            for member in getattr(channel, "members", None) or ():
                if bool(getattr(member, "bot", False)):
                    continue
                tracker.join(guild.id, member.id, channel.id, now=now, role_ids=_role_ids(member))


def start_voice_activity_worker(bot: Any) -> bool:
    global _TASK
    _BOT_REF[0] = bot
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker(bot))
    except RuntimeError:
        return False
    return True


def install_voice_activity_runtime(bot: Any) -> bool:
    global _INSTALLED
    _BOT_REF[0] = bot
    if _INSTALLED or bool(getattr(bot, "_dank_voice_activity_installed", False)):
        _INSTALLED = True
        return True
    bot.add_listener(on_voice_state_update, "on_voice_state_update")
    bot._dank_voice_activity_installed = True
    _INSTALLED = True
    _seed_sessions(bot)
    return True


__all__ = [
    "install_voice_activity_runtime", "on_voice_state_update",
    "start_voice_activity_worker", "tracker",
]
