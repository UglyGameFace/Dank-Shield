from __future__ import annotations

"""VC Callouts runtime: the one send path every trigger uses, plus
the background worker behind the two automatic nudges.

Send path — :func:`fire_callout` is the ONLY way a callout is
posted, so the rules can never drift between triggers:

* the message is drawn from the shuffle-bag and the advanced bag is
  saved through the guild-config write path, so rotation survives
  restarts;
* the post lands in the configured callout channel, or the server's
  mod-log channel when none is configured, or nowhere (outcome
  "no_channel") when neither exists;
* ping discipline is structural: ``AllowedMentions`` allows nobody
  — no @everyone, no @here, no user pings — except the single
  opt-in role a server manager picked, which is both prefixed to
  the message and the only role the mentions object allows. Member
  and channel mentions still DISPLAY as names, they just never
  ping.

Worker — a 60-second pass in the codebase's existing worker shape
(see ``temp_voice_runtime``):

* Dead-VC nudge (toggle, default OFF): tracks how long every voice
  channel in the server has been empty; when the service's rule
  says post, it fires one general callout.
* Alone-in-VC nudge (toggle, default OFF): tracks each member
  sitting alone in a voice channel; when the service's rule says
  post, it fires one {member}-subset callout naming them and
  pointing at their channel.

The tracking clocks live in memory on purpose: they are "how long
has this been true right now" state, and a restart simply restarts
the clocks. The cooldowns that protect members from repeat nudges
live in the guild config and DO survive restarts.

Every failure is swallowed after a warning: callouts must never
break other voice handling.
"""

import asyncio
import logging
import time
from dataclasses import replace
from typing import Any, Mapping, Optional

import discord

from .guild_config import get_guild_config, get_modlog_channel_id, upsert_guild_config
from .security_stats import SECURITY_STATS_CHANNEL_IDS_KEY
from .vc_callouts_service import (
    SETTINGS_KEY,
    VcCalloutSettings,
    alone_should_post,
    dead_vc_should_post,
    draw_callout,
    record_alone_post,
    record_dead_post,
    render_callout,
    settings_from_config,
    settings_payload,
)

logger = logging.getLogger(__name__)

_INSTALLED = False
_TASK: asyncio.Task[None] | None = None
_BOT: Any = None
TICK_SECONDS = 60

# guild_id -> epoch when every voice channel was first seen empty
_DEAD_SINCE: dict[int, int] = {}
# (guild_id, member_id) -> {"since": epoch, "channel_id": int, "nudged": bool}
_ALONE_SITTINGS: dict[tuple[int, int], dict[str, Any]] = {}

# ---------------------------------------------------------------------------
# Draw serialization (concurrency fix, 2026-12-31).
#
# A callout's bags live inside the settings payload, so a fire is
# load -> draw -> save of the whole payload. Two fires landing in
# the same moment used to start from the same snapshot: both drew
# the same message and each save overwrote the other's advance
# (stress test S5: 10 concurrent fires -> 3 distinct messages, the
# stored bag advanced by 2). Fires for one guild now serialize on
# a per-guild lock and re-read the settings fresh inside it —
# never the shared cache snapshot — while fires in different
# guilds never block each other. If a save fails, the fired state
# is remembered in-process (_PENDING_FIRE) and laid over the next
# read, so a failed save can never hand the same message out
# twice — or re-arm a cooldown — within this process.
# ---------------------------------------------------------------------------

_DRAW_LOCKS: dict[int, asyncio.Lock] = {}
# guild_id -> the newest settings this process fired with but has
# not confirmed saved.
_PENDING_FIRE: dict[int, VcCalloutSettings] = {}


def _draw_lock_for(guild_id: int) -> asyncio.Lock:
    lock = _DRAW_LOCKS.get(int(guild_id))
    if lock is None:
        lock = _DRAW_LOCKS[int(guild_id)] = asyncio.Lock()
    return lock


def _fire_fields(settings: VcCalloutSettings) -> tuple:
    """The fields one fire mutates: both bags and both cooldowns."""
    return (
        tuple(settings.bag), int(settings.bag_last),
        tuple(settings.alone_bag), int(settings.alone_bag_last),
        int(settings.last_dead_post_at), tuple(settings.last_alone_post_at),
    )


def _apply_pending_fire(guild_id: int, settings: VcCalloutSettings) -> VcCalloutSettings:
    """Lay this process's newest unsaved fire state over a fresh
    read. No pending record — or a store that has caught up —
    returns the read untouched."""
    pending = _PENDING_FIRE.get(int(guild_id))
    if pending is None:
        return settings
    if _fire_fields(settings) == _fire_fields(pending):
        _PENDING_FIRE.pop(int(guild_id), None)  # the store caught up
        return settings
    return replace(
        settings,
        bag=tuple(pending.bag), bag_last=int(pending.bag_last),
        alone_bag=tuple(pending.alone_bag), alone_bag_last=int(pending.alone_bag_last),
        last_dead_post_at=int(pending.last_dead_post_at),
        last_alone_post_at=tuple(pending.last_alone_post_at),
    )


async def _load_settings(guild_id: int) -> VcCalloutSettings:
    settings = settings_from_config(await get_guild_config(int(guild_id)))
    return _apply_pending_fire(guild_id, settings)


async def _save_settings(guild_id: int, settings: VcCalloutSettings) -> None:
    await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})


def allowed_mentions_for(settings: VcCalloutSettings) -> discord.AllowedMentions:
    """The ping discipline in one place: everyone off, users off,
    and roles restricted to the single configured opt-in role (or
    fully off when none is picked)."""
    roles: Any = False
    if settings.ping_role_id:
        roles = [discord.Object(id=int(settings.ping_role_id))]
    return discord.AllowedMentions(
        everyone=False, users=False, roles=roles, replied_user=False,
    )


async def resolve_callout_channel(guild: Any, settings: VcCalloutSettings) -> Any:
    """The channel a callout would post to right now: the
    configured callout channel first, then the server's mod-log
    channel, else None."""
    target_id = int(settings.channel_id)
    if not target_id:
        try:
            target_id = int(await get_modlog_channel_id(int(guild.id)))
        except Exception:
            target_id = 0
    if not target_id or not hasattr(guild, "get_channel"):
        return None
    return guild.get_channel(int(target_id))


async def fire_callout(
    guild: Any, *, kind: str,
    member: Any = None, voice_channel: Any = None, now: Optional[int] = None,
) -> str:
    """Post one callout. ``kind`` is "manual", "dead" or "alone";
    only "alone" draws from the {member} subset. Returns "posted",
    "no_channel" or "send_failed". Never raises."""
    guild_id = int(getattr(guild, "id", 0) or 0)
    if not guild_id:
        return "send_failed"
    # The whole load -> draw -> send -> record -> save sequence is
    # serialized per guild (see the note at _DRAW_LOCKS): inside the
    # lock the settings are re-read fresh, so two fires in the same
    # moment each draw the NEXT message in the rotation.
    async with _draw_lock_for(guild_id):
        try:
            config = await get_guild_config(guild_id, force_refresh=True)
        except Exception:
            return "send_failed"
        # A read that returns no stored payload is not a safe base
        # for a whole-payload save; the fire still posts from it,
        # but the advance is then kept in-process only.
        authoritative = isinstance(config, Mapping) and isinstance(
            config.get(SETTINGS_KEY), Mapping,
        )
        settings = _apply_pending_fire(guild_id, settings_from_config(config))
        channel = await resolve_callout_channel(guild, settings)
        if channel is None:
            return "no_channel"
        template, updated = draw_callout(settings, alone=(kind == "alone"))
        text = render_callout(
            template,
            server_name=str(getattr(guild, "name", "") or "this server"),
            channel_mention=getattr(voice_channel, "mention", None),
            member_mention=getattr(member, "mention", None),
        )
        if updated.ping_role_id:
            text = f"<@&{int(updated.ping_role_id)}> {text}"
        try:
            await channel.send(text, allowed_mentions=allowed_mentions_for(updated))
        except Exception as exc:
            logger.warning("vc callout send failed guild=%s: %s", guild_id, type(exc).__name__)
            return "send_failed"
        stamp = int(now if now is not None else time.time())
        if kind == "dead":
            updated = record_dead_post(updated, now=stamp)
        elif kind == "alone" and member is not None:
            updated = record_alone_post(updated, member_id=int(getattr(member, "id", 0) or 0), now=stamp)
        _PENDING_FIRE[guild_id] = updated
        if authoritative:
            try:
                await _save_settings(guild_id, updated)
            except Exception as exc:
                logger.warning("vc callout save failed guild=%s: %s", guild_id, type(exc).__name__)
            else:
                _PENDING_FIRE.pop(guild_id, None)
        return "posted"


def _human_members(channel: Any) -> list[Any]:
    out = []
    for member in getattr(channel, "members", []) or []:
        if bool(getattr(member, "bot", False)):
            continue
        out.append(member)
    return out


def _online_count(guild: Any) -> int:
    count = 0
    for member in getattr(guild, "members", []) or []:
        if bool(getattr(member, "bot", False)):
            continue
        if str(getattr(member, "status", "online")) == "offline":
            continue
        count += 1
    return count


def most_populated_voice_channel(guild: Any) -> Any:
    """The voice channel with the most people in it right now, or
    None when every voice channel is empty."""
    best = None
    best_count = 0
    for channel in getattr(guild, "voice_channels", []) or []:
        count = len(_human_members(channel))
        if count > best_count:
            best = channel
            best_count = count
    return best


def _member_can_connect(guild: Any, channel: Any) -> bool:
    """Whether a regular member (@everyone) can join ``channel``.

    Display/board voice channels — the server-stats boards above
    all — are created view-only with Connect denied for @everyone
    (security_stats.py), so this one effective-permission read is
    what separates a room members can actually gather in from a
    board that only LOOKS like one. When the permission cannot be
    determined (a partial object, a read error), the channel is
    treated as joinable: a callout may never be silenced by a
    guess, and the stored-ID exclusion in the picker still applies
    on its own evidence."""
    role = getattr(guild, "default_role", None)
    if role is None:
        return True
    try:
        perms = channel.permissions_for(role)
    except Exception:
        return True
    connect = getattr(perms, "connect", None)
    return True if connect is None else bool(connect)


def pick_callout_voice_channel(guild: Any, excluded_ids: Any = ()) -> Any:
    """The voice channel a dead-VC callout points at: the first
    channel in the server's order that regular members can
    actually join and that is not an excluded display channel, or
    None (the render then falls back to the plain words "voice
    chat"). Fix 2027-01-02: the pass used to take
    ``voice_channels[0]`` blindly — in The 420 Lobby that is the
    first server-stats board ("SpamGuard: ONLINE"), so callouts
    spent the night inviting members into a locked stats board
    nobody can join."""
    excluded = {int(x) for x in (excluded_ids or ())}
    for channel in getattr(guild, "voice_channels", []) or []:
        if int(getattr(channel, "id", 0) or 0) in excluded:
            continue
        if not _member_can_connect(guild, channel):
            continue
        return channel
    return None


async def _stat_channel_ids(guild_id: int) -> set[int]:
    """The guild's stored server-stats display channel IDs (the
    security-stats feature keeps the list in the guild config).
    Any read problem means "no stored list" — the permission test
    in the picker still excludes the boards on its own."""
    try:
        config = await get_guild_config(int(guild_id))
    except Exception:
        return set()
    if not isinstance(config, Mapping):
        return set()
    raw = config.get(SECURITY_STATS_CHANNEL_IDS_KEY)
    if not isinstance(raw, (list, tuple)):
        return set()
    out: set[int] = set()
    for value in raw:
        try:
            out.add(int(value))
        except (TypeError, ValueError):
            continue
    return out


async def _dead_pass(guild: Any, settings: VcCalloutSettings, now: int) -> str:
    guild_id = int(guild.id)
    voice_channels = list(getattr(guild, "voice_channels", []) or [])
    all_empty = all(not _human_members(channel) for channel in voice_channels)
    if not all_empty:
        _DEAD_SINCE.pop(guild_id, None)
        return "skip:occupied"
    empty_since = _DEAD_SINCE.setdefault(guild_id, int(now))
    if not dead_vc_should_post(
        settings,
        empty_for_seconds=int(now) - int(empty_since),
        online_count=_online_count(guild),
        now=int(now),
    ):
        return "skip:rule"
    context = pick_callout_voice_channel(guild, await _stat_channel_ids(guild_id))
    return await fire_callout(guild, kind="dead", voice_channel=context, now=int(now))


async def _alone_pass(guild: Any, settings: VcCalloutSettings, now: int) -> list[str]:
    guild_id = int(guild.id)
    outcomes: list[str] = []
    seen: set[tuple[int, int]] = set()
    stat_ids = await _stat_channel_ids(guild_id)
    for channel in getattr(guild, "voice_channels", []) or []:
        humans = _human_members(channel)
        if len(humans) != 1:
            continue
        # A lone sitter in a display board or a room members
        # cannot join is not a gathering to invite anyone to
        # (fix 2027-01-02, the same defect as the dead pass).
        if int(getattr(channel, "id", 0) or 0) in stat_ids or not _member_can_connect(guild, channel):
            outcomes.append("skip:target")
            continue
        member = humans[0]
        member_id = int(getattr(member, "id", 0) or 0)
        if not member_id:
            continue
        key = (guild_id, member_id)
        seen.add(key)
        sitting = _ALONE_SITTINGS.get(key)
        if sitting is None or int(sitting.get("channel_id", 0)) != int(getattr(channel, "id", 0) or 0):
            sitting = {
                "since": int(now),
                "channel_id": int(getattr(channel, "id", 0) or 0),
                "nudged": False,
            }
            _ALONE_SITTINGS[key] = sitting
        if not alone_should_post(
            settings,
            member_id=member_id,
            sat_for_seconds=int(now) - int(sitting["since"]),
            already_nudged=bool(sitting.get("nudged")),
            now=int(now),
        ):
            outcomes.append("skip:rule")
            continue
        outcome = await fire_callout(
            guild, kind="alone", member=member, voice_channel=channel, now=int(now),
        )
        if outcome == "posted":
            sitting["nudged"] = True
        outcomes.append(outcome)
    for key in list(_ALONE_SITTINGS):
        if key[0] == guild_id and key not in seen:
            del _ALONE_SITTINGS[key]
    return outcomes


async def run_callout_pass(bot: Any, *, now: Optional[int] = None) -> dict[int, str]:
    """One worker pass over every guild the bot can see. Guilds
    with both nudges off are skipped entirely. Returns a per-guild
    outcome string for tests and logs. Never raises."""
    stamp = int(now if now is not None else time.time())
    outcomes: dict[int, str] = {}
    for guild in list(getattr(bot, "guilds", []) or []):
        guild_id = int(getattr(guild, "id", 0) or 0)
        if not guild_id:
            continue
        try:
            settings = await _load_settings(guild_id)
        except Exception:
            continue
        if not settings.dead_enabled and not settings.alone_enabled:
            continue
        parts: list[str] = []
        try:
            if settings.dead_enabled:
                parts.append(f"dead:{await _dead_pass(guild, settings, stamp)}")
            if settings.alone_enabled:
                # Reload so the alone rule sees any cooldown the
                # dead pass just recorded (different fields, but the
                # freshest copy is the honest one).
                settings = await _load_settings(guild_id)
                parts.extend(
                    f"alone:{outcome}"
                    for outcome in await _alone_pass(guild, settings, stamp)
                )
        except Exception as exc:  # one guild must never stop the pass
            logger.warning("vc callout pass failed guild=%s: %s", guild_id, type(exc).__name__)
            continue
        outcomes[guild_id] = ",".join(parts) if parts else "skip:idle"
    return outcomes


async def _worker(bot: Any) -> None:
    while True:
        try:
            await run_callout_pass(bot)
        except Exception as exc:  # the loop must never die silently
            logger.warning("vc callout worker pass failed: %s", type(exc).__name__)
        await asyncio.sleep(TICK_SECONDS)


def start_vc_callouts_worker(bot: Any) -> bool:
    global _TASK, _BOT
    _BOT = bot
    if _TASK is not None and not _TASK.done():
        return True
    try:
        _TASK = asyncio.get_running_loop().create_task(_worker(bot))
    except RuntimeError:
        return False
    return True


def install_vc_callouts_runtime(bot: Any) -> bool:
    """Mark the runtime installed. VC Callouts needs no gateway
    listener — both nudges are decided by the worker's periodic
    pass — so installing is just bookkeeping, mirroring the other
    runtimes' install shape."""
    global _INSTALLED, _BOT
    _BOT = bot
    if _INSTALLED or bool(getattr(bot, "_dank_vc_callouts_installed", False)):
        _INSTALLED = True
        return True
    bot._dank_vc_callouts_installed = True
    _INSTALLED = True
    return True


__all__ = [
    "allowed_mentions_for",
    "fire_callout",
    "install_vc_callouts_runtime",
    "most_populated_voice_channel",
    "resolve_callout_channel",
    "run_callout_pass",
    "start_vc_callouts_worker",
]
