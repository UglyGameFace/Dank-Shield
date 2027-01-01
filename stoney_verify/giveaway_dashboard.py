from __future__ import annotations

"""Giveaway snapshot + actions for the dashboard (revamp Slice 5).

Giveaways and entries live in the bot's own Postgres
(``dank_giveaways`` / ``dank_giveaway_entries`` — see
:mod:`stoney_verify.giveaway_service`), which the dashboard cannot
read, so everything here runs through the bot-command queue, like
the analytics snapshot (Slice 3) and the leveling page (Slice 4).

There is deliberately NO guild-level "giveaway settings" object:
the bot has none — every rule (required role, bonus entries, ignored
roles, minimum level, winner role, winner DM) is a per-giveaway
field set at creation. So this module exposes:

- ``build_giveaways_snapshot`` — active / scheduled / recently ended
  giveaways with entry counts and resolved names.
- ``end_giveaway_early`` / ``reroll_giveaway_action`` — the exact
  runtime functions the Discord panel's buttons call
  (:func:`giveaway_runtime.draw_giveaway` /
  :func:`giveaway_runtime.reroll_giveaway`), so a dashboard press and
  a Discord press are the same action, announcement included. Each
  returns the giveaway RE-READ after the action, so the dashboard
  reports the state the bot actually holds, never the hoped-for one.
- ``create_giveaway_from_dashboard`` — the panel's create path is
  fully parameterized (``create_giveaway`` takes every field, and
  posting the entry message is the same embed + view + message-id
  recording the scheduled-start worker performs), so creation works
  through the queue too. A scheduled create (start delay > 0) only
  writes the row; the bot's own worker posts it when its start
  arrives, exactly like a panel-created scheduled giveaway.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

import discord

from .giveaway_runtime import GiveawayEnterView, build_giveaway_embed, draw_giveaway, reroll_giveaway
from .giveaway_service import (
    MAX_DURATION_MINUTES,
    MIN_DURATION_MINUTES,
    STATUS_ACTIVE,
    STATUS_ENDED,
    STATUS_SCHEDULED,
    Giveaway,
    GiveawayUnavailable,
    clean_bonus_entries,
    clean_prize,
    clean_role_ids,
    clamp_min_level,
    clamp_winner_count,
    count_entries,
    create_giveaway,
    get_giveaway,
    list_giveaways,
    set_message_id,
)

LIST_LIMIT_MAX = 25


def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 10
    return max(1, min(LIST_LIMIT_MAX, value))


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


def _channel_name(guild: Any, channel_id: int) -> str | None:
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    if channel is None:
        return None
    name = str(getattr(channel, "name", "") or "").strip()
    return name or None


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


async def _giveaway_block(guild: Any, giveaway: Giveaway, entries: int) -> dict[str, Any]:
    winners = []
    for winner_id in giveaway.winners:
        winners.append(
            {
                "user_id": str(int(winner_id)),
                "name": await _member_name(guild, int(winner_id)),
            }
        )
    return {
        "giveaway_id": str(int(giveaway.giveaway_id)),
        "channel_id": str(int(giveaway.channel_id or 0)),
        "channel_name": _channel_name(guild, int(giveaway.channel_id or 0)) if giveaway.channel_id else None,
        "message_id": str(int(giveaway.message_id or 0)),
        "host_id": str(int(giveaway.host_id or 0)),
        "host_name": await _member_name(guild, int(giveaway.host_id)) if giveaway.host_id else None,
        "prize": str(giveaway.prize or ""),
        "winner_count": int(giveaway.winner_count),
        "required_role_id": str(int(giveaway.required_role_id or 0)),
        "ignored_role_ids": [str(int(r)) for r in giveaway.ignored_role_ids],
        "bonus_entries": {str(int(k)): int(v) for k, v in dict(giveaway.bonus_entries or {}).items()},
        "winner_role_id": str(int(giveaway.winner_role_id or 0)),
        "dm_winners": bool(giveaway.dm_winners),
        "min_level": int(giveaway.min_level or 0),
        "status": str(giveaway.status or ""),
        "entries": int(entries),
        "winners": winners,
        "starts_at": _iso(giveaway.starts_at),
        "ends_at": _iso(giveaway.ends_at),
        "created_at": _iso(giveaway.created_at),
        "ended_at": _iso(giveaway.ended_at),
        "edit_history": [
            {
                "editor_id": str(int(item.get("editor_id") or 0)),
                "edited_at": str(item.get("edited_at") or ""),
                "changes": [str(c) for c in (item.get("changes") or [])],
            }
            for item in giveaway.edit_history
        ],
    }


async def _block_with_entries(guild: Any, giveaway: Giveaway) -> dict[str, Any]:
    try:
        entries = await count_entries(giveaway.giveaway_id)
    except GiveawayUnavailable:
        entries = 0
    return await _giveaway_block(guild, giveaway, entries)


async def build_giveaways_snapshot(guild: Any, limit: Any = 10) -> dict[str, Any]:
    """Dashboard snapshot for one guild's giveaways (bot-command path)."""
    guild_id = int(guild.id)
    cap = _clamp_limit(limit)
    try:
        active = await list_giveaways(guild_id, status=STATUS_ACTIVE, limit=cap)
        scheduled = await list_giveaways(guild_id, status=STATUS_SCHEDULED, limit=cap)
        ended = await list_giveaways(guild_id, status=STATUS_ENDED, limit=cap)
    except GiveawayUnavailable:
        return {"status": "storage_unavailable"}
    return {
        "status": "ok",
        "active": [await _block_with_entries(guild, g) for g in active],
        "scheduled": [await _block_with_entries(guild, g) for g in scheduled],
        "ended": [await _block_with_entries(guild, g) for g in ended],
    }


async def _load_for_guild(guild: Any, giveaway_id: Any) -> Optional[Giveaway]:
    try:
        target = int(giveaway_id)
    except (TypeError, ValueError):
        return None
    if target <= 0:
        return None
    giveaway = await get_giveaway(target)
    if giveaway is None or int(giveaway.guild_id) != int(guild.id):
        return None  # never act on another guild's giveaway
    return giveaway


async def end_giveaway_early(bot: Any, guild: Any, giveaway_id: Any) -> dict[str, Any]:
    """End one active giveaway now — the panel's End-early press.

    The draw is the runtime's own atomic claim, so this can never
    double-draw against the timed worker. The returned giveaway is
    re-read after the draw."""
    try:
        giveaway = await _load_for_guild(guild, giveaway_id)
        if giveaway is None:
            return {"status": "not_found"}
        if giveaway.status != STATUS_ACTIVE:
            return {"status": "not_active", "giveaway": await _block_with_entries(guild, giveaway)}
        finished = await draw_giveaway(bot, giveaway.giveaway_id)
        if finished is None:
            # Lost the claim (the timed worker drew it first) or the
            # draw failed — report the state the bot actually holds.
            current = await get_giveaway(giveaway.giveaway_id)
            if current is not None and current.status == STATUS_ENDED:
                return {"status": "ok", "giveaway": await _block_with_entries(guild, current)}
            return {"status": "unavailable"}
        return {"status": "ok", "giveaway": await _block_with_entries(guild, finished)}
    except GiveawayUnavailable:
        return {"status": "storage_unavailable"}


async def reroll_giveaway_action(bot: Any, guild: Any, giveaway_id: Any) -> dict[str, Any]:
    """Draw fresh winners for one ended giveaway — the panel's
    Reroll press, with its previous-winner rule. The returned
    giveaway is re-read after the reroll."""
    try:
        giveaway = await _load_for_guild(guild, giveaway_id)
        if giveaway is None:
            return {"status": "not_found"}
        if giveaway.status != STATUS_ENDED:
            return {"status": "not_ended", "giveaway": await _block_with_entries(guild, giveaway)}
        entries = await count_entries(giveaway.giveaway_id)
        if entries <= 0:
            return {"status": "no_entries", "giveaway": await _block_with_entries(guild, giveaway)}
        updated = await reroll_giveaway(bot, giveaway.giveaway_id)
        if updated is None:
            return {"status": "unavailable"}
        return {"status": "ok", "giveaway": await _block_with_entries(guild, updated)}
    except GiveawayUnavailable:
        return {"status": "storage_unavailable"}


def _clean_id(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


async def create_giveaway_from_dashboard(
    bot: Any, guild: Any, params: Mapping[str, Any], host_id: Any
) -> dict[str, Any]:
    """Create one giveaway from dashboard parameters.

    Every field is cleaned/clamped by the giveaway service's own
    helpers. An immediate start posts the entry message exactly like
    the scheduled-start worker does (same embed, same view, message
    id recorded, persistent view registered); a delayed start only
    writes the row and the bot's worker posts it when due.
    """
    guild_id = int(guild.id)
    prize = clean_prize(params.get("prize"))
    if not prize:
        return {"status": "invalid", "error": "Give the giveaway a prize first — the prize can't be blank."}
    channel_id = _clean_id(params.get("channel_id"))
    channel = guild.get_channel(channel_id) if channel_id and hasattr(guild, "get_channel") else None
    if channel is None:
        return {"status": "invalid", "error": "Pick the channel the giveaway is posted in."}
    try:
        duration = int(params.get("duration_minutes"))
    except (TypeError, ValueError):
        duration = 0
    if duration < MIN_DURATION_MINUTES or duration > MAX_DURATION_MINUTES:
        return {"status": "invalid", "error": "The duration must be between 1 minute and 30 days."}
    try:
        start_delay = int(params.get("start_delay_minutes") or 0)
    except (TypeError, ValueError):
        start_delay = 0
    start_delay = max(0, min(MAX_DURATION_MINUTES, start_delay))

    now = datetime.now(timezone.utc)
    starts_at: Optional[datetime] = now + timedelta(minutes=start_delay) if start_delay > 0 else None
    ends_at = (starts_at or now) + timedelta(minutes=duration)
    try:
        giveaway = await create_giveaway(
            guild_id,
            channel_id,
            _clean_id(host_id),
            prize,
            clamp_winner_count(params.get("winner_count")),
            _clean_id(params.get("required_role_id")),
            ends_at,
            ignored_role_ids=clean_role_ids(params.get("ignored_role_ids")),
            bonus_entries=clean_bonus_entries(params.get("bonus_entries")),
            winner_role_id=_clean_id(params.get("winner_role_id")),
            dm_winners=params.get("dm_winners") is not False,
            starts_at=starts_at,
            min_level=clamp_min_level(params.get("min_level")),
        )
    except GiveawayUnavailable:
        return {"status": "storage_unavailable"}

    posted = False
    if starts_at is None:
        try:
            message = await channel.send(
                embed=build_giveaway_embed(giveaway, 0),
                view=GiveawayEnterView(giveaway.giveaway_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await set_message_id(giveaway.giveaway_id, int(message.id))
            if bot is not None and hasattr(bot, "add_view"):
                bot.add_view(GiveawayEnterView(giveaway.giveaway_id), message_id=int(message.id))
            posted = True
        except Exception:
            # The row exists and is active; say so plainly rather
            # than claiming a clean create. The giveaway worker does
            # not repost entry messages, so staff should end it from
            # Discord and start a fresh one.
            current = await get_giveaway(giveaway.giveaway_id)
            block = await _block_with_entries(guild, current or giveaway)
            return {"status": "post_failed", "giveaway": block}

    current = await get_giveaway(giveaway.giveaway_id)
    block = await _block_with_entries(guild, current or giveaway)
    verified = bool(
        current is not None
        and current.prize == giveaway.prize
        and current.status == giveaway.status
        and int(current.channel_id) == channel_id
    )
    return {"status": "ok", "posted": posted, "verified": verified, "giveaway": block}


__all__ = [
    "build_giveaways_snapshot",
    "create_giveaway_from_dashboard",
    "end_giveaway_early",
    "reroll_giveaway_action",
]
