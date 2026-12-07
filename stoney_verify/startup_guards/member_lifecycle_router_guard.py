from __future__ import annotations

"""Authoritative public member lifecycle router.

Welcome Card Studio owns the member-facing welcome card, while the configured
join/leave route owns the operational member join/leave event log. Exit Card
Studio owns the member-facing leave card. Staff audit remains a separate route,
and staff audit/modlog listeners are never folded into these public lifecycle
cards.
"""

import asyncio
import time
from typing import Any, Optional

import discord
from discord import app_commands

from stoney_verify.exit_card_runtime import (
    resolve_exit_card_channel,
    send_live_exit_card,
)
from stoney_verify.welcome_card_runtime import (
    resolve_join_card_channel,
    send_live_welcome_card,
)

try:
    from stoney_verify.globals import bot
except Exception:  # pragma: no cover
    bot = None  # type: ignore

try:
    from stoney_verify.commands_ext.public_setup_group import dank_group
except Exception:  # pragma: no cover
    dank_group = None  # type: ignore

_INSTALLED = False

# Duplicate suppression for operational join/leave log posts. Discord can
# dispatch the same member event more than once, and this send path used to
# post every dispatch. Mirrors the proven welcome-card pattern
# (welcome_card_runtime): a per-key lock held across check + send, plus a
# recent-delivery timestamp map with a short TTL. A key is recorded only
# after a successful send, so a failed first send never suppresses a retry.
_LOG_DEDUPE_TTL_SECONDS = 45.0
_LOG_DELIVERY_LOCKS: dict[str, asyncio.Lock] = {}
_LOG_RECENT_DELIVERIES: dict[str, float] = {}


def _dedupe_now() -> float:
    return time.monotonic()


def _log_delivery_key(member: discord.Member, *, joined: bool) -> str:
    guild_id = _safe_int(getattr(getattr(member, "guild", None), "id", None))
    event_name = "join" if joined else "leave"
    return f"{guild_id}:{_safe_int(getattr(member, 'id', None))}:{event_name}"


def _log_delivery_lock(key: str) -> asyncio.Lock:
    lock = _LOG_DELIVERY_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOG_DELIVERY_LOCKS[key] = lock
    return lock


def _cleanup_log_deliveries(now: float) -> None:
    stale = [
        key
        for key, recorded_at in _LOG_RECENT_DELIVERIES.items()
        if now - recorded_at > _LOG_DEDUPE_TTL_SECONDS
    ]
    for key in stale:
        _LOG_RECENT_DELIVERIES.pop(key, None)
    for key in list(_LOG_DELIVERY_LOCKS):
        lock = _LOG_DELIVERY_LOCKS.get(key)
        if key not in _LOG_RECENT_DELIVERIES and lock is not None and not lock.locked():
            _LOG_DELIVERY_LOCKS.pop(key, None)


JOIN_LEAVE_KEYS = (
    "join_leave_log_channel_id",
    "join_leave_channel_id",
    "member_join_leave_log_channel_id",
    "member_lifecycle_log_channel_id",
    "member_log_channel_id",
    "member_logs_channel_id",
    "join_log_channel_id",
    "join_exit_log_channel_id",
    "joinlog_channel_id",
    "joinleave_channel_id",
    "leave_log_channel_id",
    "welcome_leave_channel_id",
    "welcome_exit_channel_id",
    "welcome_exit_log_channel_id",
    "leave_channel_id",
)

STAFF_AUDIT_KEYS = (
    "staff_join_audit_channel_id",
    "member_audit_log_channel_id",
    "staff_log_channel_id",
    "staff_logs_channel_id",
    "modlog_channel_id",
    "mod_log_channel_id",
    "audit_log_channel_id",
)


def _log(message: str) -> None:
    try:
        print(f"👋 member_lifecycle_router_guard {message}")
    except Exception:
        pass


def _safe_str(value: Any, default: str = "") -> str:
    try:
        text = str(value or "").strip()
        return text if text else default
    except Exception:
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        text = str(value).strip().strip("<#@!&>")
        return int(text) if text else int(default)
    except Exception:
        return int(default)


def _cfg_value(cfg: Any, key: str, default: Any = None) -> Any:
    try:
        value = getattr(cfg, key, None)
        if value is not None:
            return value
    except Exception:
        pass
    try:
        if hasattr(cfg, "get"):
            value = cfg.get(key)
            if value is not None:
                return value
    except Exception:
        pass
    for bucket in ("settings", "config", "metadata", "meta"):
        try:
            nested = getattr(cfg, bucket, None)
            if isinstance(nested, dict) and nested.get(key) is not None:
                return nested.get(key)
        except Exception:
            pass
        try:
            if hasattr(cfg, "get"):
                nested = cfg.get(bucket)
                if isinstance(nested, dict) and nested.get(key) is not None:
                    return nested.get(key)
        except Exception:
            pass
    return default


async def _load_config(guild_id: int) -> Any:
    try:
        from stoney_verify.guild_config import get_guild_config

        return await get_guild_config(int(guild_id), refresh=True)
    except Exception:
        return None


def _resolve_channel(
    guild: discord.Guild,
    cfg: Any,
    keys: tuple[str, ...],
) -> Optional[discord.TextChannel]:
    for key in keys:
        cid = _safe_int(_cfg_value(cfg, key, None), 0)
        if cid <= 0:
            continue
        channel = guild.get_channel(cid)
        if isinstance(channel, discord.TextChannel):
            return channel
    return None


def _bot_can_read_invites(guild: discord.Guild) -> bool:
    try:
        me = guild.me
        if not isinstance(me, discord.Member):
            return False
        perms = me.guild_permissions
        return bool(
            getattr(perms, "manage_guild", False)
            or getattr(perms, "administrator", False)
        )
    except Exception:
        return False


def _discord_time(value: Any, style: str = "F") -> str:
    try:
        if value is None:
            return "Unknown"
        return discord.utils.format_dt(value, style=style)
    except Exception:
        return "Unknown"


def _account_age_days(member: discord.Member) -> int:
    try:
        created_at = getattr(member, "created_at", None)
        if created_at is None:
            return 0
        return max(
            0,
            int(
                (discord.utils.utcnow() - created_at).total_seconds()
                // 86400
            ),
        )
    except Exception:
        return 0


def _membership_days(member: discord.Member) -> int:
    try:
        joined_at = getattr(member, "joined_at", None)
        if joined_at is None:
            return 0
        return max(
            0,
            int(
                (discord.utils.utcnow() - joined_at).total_seconds()
                // 86400
            ),
        )
    except Exception:
        return 0


def _lifecycle_channel_health(
    guild: discord.Guild,
    channel: Optional[discord.TextChannel],
) -> tuple[bool, str]:
    if not isinstance(channel, discord.TextChannel):
        return False, "❌ Operational join/leave log is not configured or no longer exists."

    me = guild.me
    if not isinstance(me, discord.Member):
        return False, "❌ Dank Shield member state is unavailable."

    try:
        perms = channel.permissions_for(me)
        missing = [
            label
            for label, allowed in (
                ("View Channel", getattr(perms, "view_channel", False)),
                ("Send Messages", getattr(perms, "send_messages", False)),
                ("Embed Links", getattr(perms, "embed_links", False)),
            )
            if not bool(allowed)
        ]
    except Exception:
        return False, f"❌ Could not evaluate access to {channel.mention}."

    if missing:
        return (
            False,
            f"❌ {channel.mention} is missing: " + ", ".join(missing),
        )
    return True, f"✅ {channel.mention} is writable for lifecycle embeds."


def _router_listener_installed(event_name: str, callback: Any) -> bool:
    if bot is None:
        return False
    try:
        listeners = list(
            (getattr(bot, "extra_events", {}) or {}).get(event_name) or []
        )
        return any(
            candidate is callback
            or (
                getattr(candidate, "__name__", "") == getattr(callback, "__name__", "")
                and getattr(candidate, "__module__", "") == __name__
            )
            for candidate in listeners
        )
    except Exception:
        return False


def _member_lifecycle_embed(
    member: discord.Member,
    *,
    joined: bool,
) -> discord.Embed:
    action = "joined" if joined else "left"
    profile_url = f"https://discord.com/users/{int(member.id)}"
    embed = discord.Embed(
        title="🌿 Member Joined" if joined else "🍂 Member Left",
        url=profile_url,
        description=(
            f"{discord.utils.escape_markdown(_safe_str(member))} {action} the server.\n"
            f"`{_safe_str(member)}` • `{member.id}`"
        ),
        color=discord.Color.green() if joined else discord.Color.dark_grey(),
        timestamp=discord.utils.utcnow(),
    )

    created_at = getattr(member, "created_at", None)
    embed.add_field(
        name="Account Created",
        value=(
            f"{_discord_time(created_at, 'F')}\n"
            f"{_discord_time(created_at, 'R')} • "
            f"`{_account_age_days(member)}` day(s) old"
        ),
        inline=False,
    )

    if not joined:
        joined_at = getattr(member, "joined_at", None)
        embed.add_field(
            name="Server Membership",
            value=(
                f"Joined: {_discord_time(joined_at, 'F')} "
                f"({_discord_time(joined_at, 'R')})\n"
                f"Time in server: `{_membership_days(member)}` day(s)"
            ),
            inline=False,
        )

    try:
        display_name = _safe_str(
            getattr(member, "display_name", None)
            or getattr(member, "name", None),
            str(member.id),
        )
        embed.add_field(
            name="Profile",
            value=(
                f"Display name: `{display_name[:180]}`\n"
                f"Bot account: `{'yes' if bool(getattr(member, 'bot', False)) else 'no'}`"
            ),
            inline=False,
        )
    except Exception:
        pass

    try:
        embed.add_field(
            name="Members",
            value=f"`{member.guild.member_count or 'unknown'}`",
            inline=True,
        )
    except Exception:
        pass
    try:
        embed.set_thumbnail(url=str(member.display_avatar.url))
    except Exception:
        pass
    try:
        embed.set_footer(
            text=(
                "Member lifecycle log"
            )
        )
    except Exception:
        pass
    return embed


def _append_detail_fields(
    embed: discord.Embed,
    detail_fields,
) -> None:
    """Append shared detail fields to a lifecycle embed (25-field cap)."""
    for name, value, inline in detail_fields:
        try:
            if len(embed.fields) >= 25:
                break
            embed.add_field(
                name=str(name),
                value=str(value)[:1024],
                inline=bool(inline),
            )
        except Exception:
            continue


async def _enrich_leave_embed(
    member: discord.Member,
    embed: discord.Embed,
) -> None:
    """Fold the detailed staff leave record into the lifecycle leave post.

    The lifecycle log is the single staff home for leave records, so its
    leave post also carries the exit classification, roles at exit, and
    stored member context (risk assessment, entry method/source, prior
    warnings) that used to live only in the separate mod log leave post.
    Best-effort: a detail failure never blocks the operational post.
    """
    try:
        from stoney_verify.modlog import build_member_leave_detail_fields

        detail_fields = await build_member_leave_detail_fields(
            member.guild,
            member,
        )
    except Exception as exc:
        _log(
            f"member leave detail enrichment failed "
            f"guild={getattr(member.guild, 'id', 'unknown')} "
            f"member={getattr(member, 'id', 'unknown')}: "
            f"{type(exc).__name__}: {exc}"
        )
        return
    _append_detail_fields(embed, detail_fields)


async def _enrich_join_embed(
    member: discord.Member,
    embed: discord.Embed,
) -> None:
    """Fold the detailed staff join record into the lifecycle join post.

    The lifecycle log is the single staff home for routine join records,
    and the risk picture matters most when a member arrives — so the
    join post carries the same shared member context (risk assessment,
    entry method/source, prior warnings, identity links when present)
    plus the member's roles at join, instead of leaving the join post
    thinner than the leave post. Best-effort: a detail failure never
    blocks the operational post.
    """
    try:
        from stoney_verify.modlog import build_member_join_detail_fields

        detail_fields = await build_member_join_detail_fields(
            member.guild,
            member,
        )
    except Exception as exc:
        _log(
            f"member join detail enrichment failed "
            f"guild={getattr(member.guild, 'id', 'unknown')} "
            f"member={getattr(member, 'id', 'unknown')}: "
            f"{type(exc).__name__}: {exc}"
        )
        return
    _append_detail_fields(embed, detail_fields)


async def _send_member_log_event(
    member: discord.Member,
    channel: Optional[discord.TextChannel],
    *,
    joined: bool,
) -> bool:
    """Send an operational member lifecycle event, suppressing duplicates.

    A second dispatch of the same join/leave event for the same member
    within the TTL returns False without posting again. The per-key lock is
    held across the check and the send so concurrent duplicate dispatches
    cannot both pass the check. The delivery is recorded only after a
    successful send, so a failed send does not suppress a legitimate retry.
    """

    if not isinstance(channel, discord.TextChannel):
        return False

    event_name = "join" if joined else "leave"
    key = _log_delivery_key(member, joined=joined)
    lock = _log_delivery_lock(key)
    async with lock:
        now = _dedupe_now()
        _cleanup_log_deliveries(now)
        last = _LOG_RECENT_DELIVERIES.get(key)
        if last is not None and now - last <= _LOG_DEDUPE_TTL_SECONDS:
            _log(
                f"member {event_name} event duplicate suppressed "
                f"guild={getattr(getattr(member, 'guild', None), 'id', 'unknown')} "
                f"member={getattr(member, 'id', 'unknown')} "
                f"channel={getattr(channel, 'id', 'unknown')}"
            )
            return False

        sent = await _send_member_log_event_once(member, channel, joined=joined)
        if sent:
            _LOG_RECENT_DELIVERIES[key] = _dedupe_now()
        return sent


async def _send_member_log_event_once(
    member: discord.Member,
    channel: Optional[discord.TextChannel],
    *,
    joined: bool,
) -> bool:
    """Send an operational member lifecycle event independent of card studios."""

    if not isinstance(channel, discord.TextChannel):
        return False

    event_name = "join" if joined else "leave"

    try:
        me = channel.guild.me
        if not isinstance(me, discord.Member):
            _log(
                f"member {event_name} event skipped guild={member.guild.id} "
                f"member={member.id} channel={channel.id}: bot member unavailable"
            )
            return False
        perms = channel.permissions_for(me)
        missing = []
        if not bool(getattr(perms, "view_channel", False)):
            missing.append("View Channel")
        if not bool(getattr(perms, "send_messages", False)):
            missing.append("Send Messages")
        if not bool(getattr(perms, "embed_links", False)):
            missing.append("Embed Links")
        if missing:
            _log(
                f"member {event_name} event skipped guild={member.guild.id} "
                f"member={member.id} channel={channel.id}: "
                f"missing {', '.join(missing)}"
            )
            return False

        embed = _member_lifecycle_embed(member, joined=joined)
        if joined:
            await _enrich_join_embed(member, embed)
        else:
            await _enrich_leave_embed(member, embed)
        await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        _log(
            f"member {event_name} event delivered guild={member.guild.id} "
            f"member={member.id} channel={channel.id}"
        )
        return True
    except Exception as exc:
        _log(
            f"member {event_name} event failed "
            f"guild={getattr(member.guild, 'id', 'unknown')} "
            f"member={getattr(member, 'id', 'unknown')} "
            f"channel={getattr(channel, 'id', 'unknown')}: "
            f"{type(exc).__name__}: {exc}"
        )
        return False


async def _send_join_log_event(
    member: discord.Member,
    channel: Optional[discord.TextChannel],
) -> bool:
    """Send the operational join event independently of invite attribution.

    A member joining through a normal invite, vanity URL, redirect/hyperlink, or
    a source Discord cannot attribute must still produce a join/leave log entry.
    Invite-source evidence remains owned by the separate staff-audit path.
    """

    return await _send_member_log_event(member, channel, joined=True)


async def _send_leave_log_event(
    member: discord.Member,
    channel: Optional[discord.TextChannel],
) -> bool:
    """Send the operational leave event independently of Exit Card Studio."""

    return await _send_member_log_event(member, channel, joined=False)


async def _join_listener(member: discord.Member) -> None:
    delivery = None
    try:
        delivery = await send_live_welcome_card(member)
        _log(
            f"canonical join result guild={member.guild.id} member={member.id} "
            f"sent={delivery.sent} code={delivery.code} "
            f"channel={delivery.channel_id or '-'} image={delivery.used_image}"
        )
    except Exception as exc:
        _log(
            f"canonical join failed guild={getattr(member.guild, 'id', 'unknown')} "
            f"member={getattr(member, 'id', 'unknown')}: "
            f"{type(exc).__name__}: {exc}"
        )

    # A successfully delivered welcome card already announces this join.
    # Preserve the operational log in a different channel, or when card
    # delivery failed; never post two public messages in the same channel.
    try:
        cfg = await _load_config(int(member.guild.id))
        join_log_channel = _resolve_channel(member.guild, cfg, JOIN_LEAVE_KEYS)
        if not isinstance(join_log_channel, discord.TextChannel):
            _log(
                f"member join event skipped guild={member.guild.id} member={member.id}: "
                "no configured join/leave log channel"
            )
            return

        if (
            delivery is not None
            and bool(getattr(delivery, "sent", False))
            and _safe_int(getattr(delivery, "channel_id", None)) == int(join_log_channel.id)
        ):
            _log(
                f"member join log skipped guild={member.guild.id} "
                f"member={member.id} channel={join_log_channel.id}: "
                "card already delivered to same channel"
            )
            return

        await _send_join_log_event(member, join_log_channel)
    except Exception as exc:
        _log(
            f"member join event routing failed guild={getattr(member.guild, 'id', 'unknown')} "
            f"member={getattr(member, 'id', 'unknown')}: "
            f"{type(exc).__name__}: {exc}"
        )


async def _leave_listener(member: discord.Member) -> None:
    delivery = None
    try:
        delivery = await send_live_exit_card(member)
        _log(
            f"canonical exit result guild={member.guild.id} member={member.id} "
            f"sent={delivery.sent} code={delivery.code} "
            f"channel={delivery.channel_id or '-'} image={delivery.used_image}"
        )
    except Exception as exc:
        _log(
            f"canonical exit failed guild={getattr(member.guild, 'id', 'unknown')} "
            f"member={getattr(member, 'id', 'unknown')}: "
            f"{type(exc).__name__}: {exc}"
        )

    # A successfully delivered exit card already announces this departure.
    # Preserve operational logging elsewhere or as a fallback on card failure.
    try:
        cfg = await _load_config(int(member.guild.id))
        leave_log_channel = _resolve_channel(member.guild, cfg, JOIN_LEAVE_KEYS)
        if not isinstance(leave_log_channel, discord.TextChannel):
            _log(
                f"member leave event skipped guild={member.guild.id} member={member.id}: "
                "no configured join/leave log channel"
            )
            return

        if (
            delivery is not None
            and bool(getattr(delivery, "sent", False))
            and _safe_int(getattr(delivery, "channel_id", None)) == int(leave_log_channel.id)
        ):
            _log(
                f"member leave log skipped guild={member.guild.id} "
                f"member={member.id} channel={leave_log_channel.id}: "
                "card already delivered to same channel"
            )
            return

        await _send_leave_log_event(member, leave_log_channel)
    except Exception as exc:
        _log(
            f"member leave event routing failed guild={getattr(member.guild, 'id', 'unknown')} "
            f"member={getattr(member, 'id', 'unknown')}: "
            f"{type(exc).__name__}: {exc}"
        )


async def _ready_listener() -> None:
    try:
        if bot is None:
            return
        intents = getattr(bot, "intents", None)
        if not bool(getattr(intents, "members", False)):
            _log("members intent is disabled in code; join/leave events will not fire")
        for guild in list(getattr(bot, "guilds", []) or []):
            try:
                cfg = await _load_config(int(guild.id))
                join_channel, join_reason = resolve_join_card_channel(guild, cfg)
                join_log_channel = _resolve_channel(guild, cfg, JOIN_LEAVE_KEYS)
                join_log_ready, join_log_health = _lifecycle_channel_health(
                    guild,
                    join_log_channel,
                )
                exit_channel, exit_reason = resolve_exit_card_channel(guild, cfg)
                staff_channel = _resolve_channel(guild, cfg, STAFF_AUDIT_KEYS)
                _log(
                    "member lifecycle routes ready "
                    f"guild={guild.id} "
                    f"join_card={getattr(join_channel, 'id', None) or '-'} "
                    f"join_reason={join_reason!r} "
                    f"join_log={getattr(join_log_channel, 'id', None) or '-'} "
                    f"join_log_ready={join_log_ready} "
                    f"join_log_health={join_log_health!r} "
                    f"exit={getattr(exit_channel, 'id', None) or '-'} "
                    f"exit_reason={exit_reason!r} "
                    f"staff={getattr(staff_channel, 'id', None) or '-'}"
                )
            except Exception:
                pass
    except Exception as exc:
        _log(f"ready warm failed: {type(exc).__name__}: {exc}")


def _remove_old_welcome_listeners() -> None:
    if bot is None:
        return
    try:
        extra = getattr(bot, "extra_events", {}) or {}
        for event_name in ("on_member_join", "on_member_remove"):
            listeners = list(extra.get(event_name) or [])
            kept = []
            removed = 0
            for fn in listeners:
                module = _safe_str(getattr(fn, "__module__", ""))
                name = _safe_str(getattr(fn, "__name__", ""))
                if "welcome_member_events_guard" in module:
                    removed += 1
                    continue
                if (
                    "member_lifecycle_verify_runtime_hardening" in module
                    and name in {"_patched_join_listener", "_patched_leave_listener"}
                ):
                    removed += 1
                    continue
                kept.append(fn)
            extra[event_name] = kept
            if removed:
                _log(
                    "removed old/conflicting member lifecycle listeners "
                    f"event={event_name} count={removed}"
                )
    except Exception as exc:
        _log(f"old listener removal failed: {type(exc).__name__}: {exc}")


def _install_listener(fn: Any, event_name: str) -> None:
    if bot is None:
        return
    existing = list(
        (getattr(bot, "extra_events", {}) or {}).get(event_name) or []
    )
    if any(
        getattr(x, "__name__", "") == getattr(fn, "__name__", "")
        and getattr(x, "__module__", "") == __name__
        for x in existing
    ):
        return
    bot.add_listener(fn, event_name)


async def _member_logs_command(
    interaction: discord.Interaction,
    public_welcome: Optional[discord.TextChannel] = None,
    join_leave_log: Optional[discord.TextChannel] = None,
    staff_audit_log: Optional[discord.TextChannel] = None,
) -> None:
    try:
        if interaction.guild is None:
            return await interaction.response.send_message(
                "❌ This must be used inside a server.",
                ephemeral=True,
            )
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (
            getattr(perms, "administrator", False)
            or getattr(perms, "manage_guild", False)
            or getattr(perms, "manage_channels", False)
        ):
            return await interaction.response.send_message(
                "❌ You need **Manage Server** or **Manage Channels** to configure member logs.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        guild = interaction.guild
        payload: dict[str, Any] = {}
        if public_welcome is not None:
            payload["public_welcome_channel_id"] = str(public_welcome.id)
            payload["welcome_channel_id"] = str(public_welcome.id)
        if join_leave_log is not None:
            for key in JOIN_LEAVE_KEYS:
                payload[key] = str(join_leave_log.id)
            # Exit Card Studio owns its own route. Configuring the operational
            # join/leave log must not silently retarget the member-facing card.
        if staff_audit_log is not None:
            payload["staff_join_audit_channel_id"] = str(staff_audit_log.id)
            payload["member_audit_log_channel_id"] = str(staff_audit_log.id)
            payload["modlog_channel_id"] = str(staff_audit_log.id)
        if payload:
            from stoney_verify.commands_ext.public_setup_config_writer import (
                upsert_guild_config,
            )
            from stoney_verify.guild_config import invalidate_guild_config

            payload.update(
                {
                    "__config_write_mode": "setup_builder",
                    "__config_write_source": "/dank member-logs",
                    "configured_by_id": str(interaction.user.id),
                    "configured_by_name": str(interaction.user),
                    "configured_at": discord.utils.utcnow().isoformat(),
                }
            )
            await upsert_guild_config(int(guild.id), payload)
            invalidate_guild_config(int(guild.id))

        cfg = await _load_config(int(guild.id))
        join_channel, join_reason = resolve_join_card_channel(guild, cfg)
        join_log_channel = _resolve_channel(guild, cfg, JOIN_LEAVE_KEYS)
        exit_channel, exit_reason = resolve_exit_card_channel(guild, cfg)
        staff_channel = _resolve_channel(guild, cfg, STAFF_AUDIT_KEYS)

        embed = discord.Embed(
            title="👋 Member Lifecycle Routing",
            description=(
                "Welcome Card Studio owns the member-facing join card. The "
                "join/leave log independently records every member join and "
                "leave. Exit Card Studio owns the member-facing leave card. "
                "Staff audit remains a separate route."
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Live welcome card",
            value=(
                join_channel.mention
                if isinstance(join_channel, discord.TextChannel)
                else f"`Unavailable: {join_reason}`"
            ),
            inline=False,
        )
        lifecycle_ready, lifecycle_health = _lifecycle_channel_health(
            guild,
            join_log_channel,
        )
        members_intent = bool(
            getattr(getattr(bot, "intents", None), "members", False)
        )
        join_listener_ready = _router_listener_installed(
            "on_member_join",
            _join_listener,
        )
        leave_listener_ready = _router_listener_installed(
            "on_member_remove",
            _leave_listener,
        )
        embed.add_field(
            name="Join/leave event log",
            value=(
                join_log_channel.mention
                if isinstance(join_log_channel, discord.TextChannel)
                else "`Not configured`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Join/leave runtime health",
            value=(
                f"{lifecycle_health}\n"
                f"{'✅' if members_intent else '❌'} Server Members intent requested by this bot process\n"
                f"{'✅' if join_listener_ready else '❌'} Join listener registered\n"
                f"{'✅' if leave_listener_ready else '❌'} Leave listener registered"
            )[:1024],
            inline=False,
        )
        if not lifecycle_ready:
            embed.color = discord.Color.orange()
        embed.add_field(
            name="Live exit card",
            value=(
                exit_channel.mention
                if isinstance(exit_channel, discord.TextChannel)
                else f"`Unavailable: {exit_reason}`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Staff audit / invite source",
            value=(
                staff_channel.mention
                if staff_channel
                else "`Not set — detailed audit will not be posted publicly`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Legacy duplicate senders",
            value=(
                "Retired. Operational join/leave logging is owned by this router, "
                "while the old internal v3/v4 marker senders remain disabled."
            ),
            inline=False,
        )
        invite_status = (
            "Can read invites ✅"
            if _bot_can_read_invites(guild)
            else "Missing Manage Server permission ⚠️ invite source may stay unknown"
        )
        embed.add_field(name="Invite tracking", value=invite_status, inline=False)
        if payload:
            embed.add_field(
                name="Saved",
                value="Updated canonical member lifecycle routes.",
                inline=False,
            )
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            from stoney_verify.commands_ext.public_logging_contextual_permission_repair import (
                attach_member_logs_contextual_repair,
            )

            await attach_member_logs_contextual_repair(interaction)
        except Exception as exc:
            _log(
                "member-logs contextual repair decoration failed: "
                f"{type(exc).__name__}: {exc}"
            )
    except Exception as exc:
        try:
            await interaction.response.send_message(
                f"❌ Could not update member logs: `{type(exc).__name__}: {exc}`",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            pass


def _install_command() -> bool:
    if dank_group is None:
        _log("dank_group unavailable; /dank member-logs not installed")
        return False
    try:
        existing = {
            getattr(command, "name", "")
            for command in getattr(dank_group, "commands", []) or []
        }
        if "member-logs" in existing:
            return True
        decorated = app_commands.describe(
            public_welcome=(
                "Static welcome/start-here channel and fallback live join-card channel."
            ),
            join_leave_log=(
                "Operational member join/leave log. Exit Card Studio keeps its own route."
            ),
            staff_audit_log="Staff-only channel for detailed join audit and invite source.",
        )(_member_logs_command)
        try:
            decorated = app_commands.default_permissions(manage_guild=True)(decorated)
        except Exception:
            pass
        dank_group.command(
            name="member-logs",
            description="Configure welcome, join/leave event, exit-card, and staff-audit routes.",
        )(decorated)
        return True
    except Exception as exc:
        _log(f"command install failed: {type(exc).__name__}: {exc}")
        return False


def install() -> bool:
    global _INSTALLED
    _install_command()
    if _INSTALLED:
        return True
    if bot is None:
        _log("bot unavailable; listeners not installed")
        return False
    try:
        _remove_old_welcome_listeners()
        _install_listener(_join_listener, "on_member_join")
        _install_listener(_leave_listener, "on_member_remove")
        _install_listener(_ready_listener, "on_ready")
        _INSTALLED = True
        try:
            extra_events = getattr(bot, "extra_events", {}) or {}
            join_listener_count = len(extra_events.get("on_member_join") or [])
            leave_listener_count = len(extra_events.get("on_member_remove") or [])
            _log(
                "member lifecycle listeners registered "
                f"on_member_join={join_listener_count} "
                f"on_member_remove={leave_listener_count}"
            )
        except Exception:
            pass
        _log(
            "active; Welcome Card Studio owns member-facing joins, the join/leave "
            "route owns operational join/leave logs, Exit Card Studio owns "
            "member-facing exits, and legacy duplicate lifecycle senders are retired"
        )
        return True
    except Exception as exc:
        _log(f"install failed: {type(exc).__name__}: {exc}")
        return False


install()

__all__ = ["install"]
