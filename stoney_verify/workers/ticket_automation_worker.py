from __future__ import annotations

import asyncio
import os
import random
import time
from weakref import WeakValueDictionary
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import discord

from ..globals import (
    bot,
    get_supabase,
    reset_supabase,
    claim_startup_flag,
    now_utc,
)
from ..guild_sweep import run_bounded_guild_sweep
from ..commands_ext.common import TICKET_LAST_ACTIVITY

try:
    from ..tickets_new.service import mark_ticket_closed as service_mark_ticket_closed
except Exception:
    service_mark_ticket_closed = None  # type: ignore

try:
    from ..tickets_new.transcript_service import (
        post_transcript_to_channel as transcript_post_to_channel,
    )
except Exception:
    transcript_post_to_channel = None  # type: ignore


AUTOMATION_POLL_SECONDS = 120
DB_MAX_ATTEMPTS = 5

_TICKET_AUTOMATION_TASK: asyncio.Task | None = None
_LAST_AUTOMATION_SUMMARY: Dict[int, Dict[str, Any]] = {}
_LAST_AUTOMATION_RUN_AT: Optional[datetime] = None

# Overlapping manual and scheduled passes must never run the same guild's
# reminder/close actions simultaneously. Weak values avoid retaining an
# unbounded lock per guild across guild leaves.
_AUTOMATION_GUILD_LOCKS: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def _automation_guild_lock(guild_id: int) -> asyncio.Lock:
    gid = int(guild_id)
    lock = _AUTOMATION_GUILD_LOCKS.get(gid)
    if lock is None:
        lock = asyncio.Lock()
        _AUTOMATION_GUILD_LOCKS[gid] = lock
    return lock


def _ticket_sweep_concurrency() -> int:
    try:
        requested = int(os.getenv("DANK_TICKET_SWEEP_GUILD_CONCURRENCY", "3"))
    except (ValueError, TypeError):
        requested = 3
    # Ticket sweep includes Discord REST mutations. Keep this lower than
    # DB-only maintenance workers.
    return max(1, min(requested, 8))


_DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": False,
    "sla_breach_alerts_enabled": True,
    "inactivity_reminders_enabled": True,
    "auto_close_enabled": False,
    "close_on_opener_leave_enabled": False,
    "inactivity_reminder_minutes": 240,
    "auto_close_minutes": 1440,
    "staff_alert_channel_id": None,
}


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    try:
        if isinstance(value, bool):
            return value
        raw = str(value or "").strip().lower()
        if raw in {"1", "true", "yes", "y", "on"}:
            return True
        if raw in {"0", "false", "no", "n", "off"}:
            return False
        return default
    except Exception:
        return default


def _safe_str(value: Any, default: str = "") -> str:
    try:
        text = str(value or "").strip()
        return text if text else default
    except Exception:
        return default


def _parse_iso(value: Any) -> Optional[datetime]:
    try:
        raw = _safe_str(value)
        if not raw:
            return None
        raw = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _discord_ts(dt: Optional[datetime]) -> str:
    try:
        if dt is None:
            return "unknown"
        return f"<t:{int(dt.timestamp())}:F>"
    except Exception:
        return "unknown"


def _is_retryable_db_error(error: Exception) -> bool:
    text = repr(error).lower()
    markers = (
        "remoteprotocolerror",
        "server disconnected",
        "connection reset",
        "connection aborted",
        "temporarily unavailable",
        "timeout",
        "timed out",
        "eof",
        "network",
        "closed connection",
        "connection refused",
        "httpcore",
        "httpx",
        "broken pipe",
        "connection pool",
        "stream closed",
    )
    return any(marker in text for marker in markers)


def _sleep_backoff(attempt: int) -> None:
    base = min(0.35 * (2 ** max(0, attempt - 1)), 3.0)
    jitter = random.uniform(0.05, 0.25)
    time.sleep(base + jitter)


def _execute_db(op_name: str, executor, max_attempts: int = DB_MAX_ATTEMPTS):
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            return executor()
        except Exception as e:
            last_error = e
            if _is_retryable_db_error(e) and attempt < max_attempts:
                try:
                    reset_supabase()
                except Exception:
                    pass
                print(f"⚠️ {op_name}: transient DB error on attempt {attempt}/{max_attempts}: {repr(e)}")
                _sleep_backoff(attempt)
                continue
            raise
    raise last_error


def _settings_table():
    sb = get_supabase(force_new=False)
    if sb is None:
        raise RuntimeError("Supabase is not configured.")
    return sb.table("ticket_automation_settings")


def _state_table():
    sb = get_supabase(force_new=False)
    if sb is None:
        raise RuntimeError("Supabase is not configured.")
    return sb.table("ticket_automation_state")


def _normalize_settings(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    src = dict(row or {})
    out = dict(_DEFAULT_SETTINGS)

    out["enabled"] = _safe_bool(src.get("enabled"), _DEFAULT_SETTINGS["enabled"])
    out["sla_breach_alerts_enabled"] = _safe_bool(
        src.get("sla_breach_alerts_enabled"),
        _DEFAULT_SETTINGS["sla_breach_alerts_enabled"],
    )
    out["inactivity_reminders_enabled"] = _safe_bool(
        src.get("inactivity_reminders_enabled"),
        _DEFAULT_SETTINGS["inactivity_reminders_enabled"],
    )
    out["auto_close_enabled"] = _safe_bool(
        src.get("auto_close_enabled"),
        _DEFAULT_SETTINGS["auto_close_enabled"],
    )
    out["close_on_opener_leave_enabled"] = _safe_bool(
        src.get("close_on_opener_leave_enabled"),
        _DEFAULT_SETTINGS["close_on_opener_leave_enabled"],
    )

    reminder_minutes = max(
        1,
        _safe_int(
            src.get("inactivity_reminder_minutes"),
            _DEFAULT_SETTINGS["inactivity_reminder_minutes"],
        ),
    )
    auto_close_minutes = max(
        5,
        _safe_int(
            src.get("auto_close_minutes"),
            _DEFAULT_SETTINGS["auto_close_minutes"],
        ),
    )

    if auto_close_minutes <= reminder_minutes:
        auto_close_minutes = reminder_minutes + 1

    out["inactivity_reminder_minutes"] = reminder_minutes
    out["auto_close_minutes"] = auto_close_minutes
    out["staff_alert_channel_id"] = _safe_str(src.get("staff_alert_channel_id")) or None
    return out


def _get_automation_settings_sync(guild_id: int) -> Dict[str, Any]:
    def _read():
        res = (
            _settings_table()
            .select("*")
            .eq("guild_id", str(int(guild_id)))
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        return dict(rows[0]) if rows else {}

    try:
        return _normalize_settings(_execute_db(f"ticket automation settings read ({guild_id})", _read) or {})
    except Exception:
        return dict(_DEFAULT_SETTINGS)


def _list_enabled_ticket_automation_guild_ids_sync() -> set[int]:
    """Use the existing indexed enabled flag instead of one read per guild.

    PostgREST paginates results; do not silently omit an enabled guild after
    the default 1,000-row limit. Failure aborts the whole scheduled pass,
    leaving ticket state untouched until the next healthy poll.
    """
    enabled: set[int] = set()
    page_size = 1000
    for page in range(100):
        start = page * page_size

        def _read_page():
            response = (
                _settings_table()
                .select("guild_id")
                .eq("enabled", True)
                .order("guild_id")
                .range(start, start + page_size - 1)
                .execute()
            )
            return getattr(response, "data", None) or []

        rows = _execute_db("ticket automation enabled-guild scan", _read_page)
        for row in rows:
            gid = _safe_int(row.get("guild_id"), 0)
            if gid > 0:
                enabled.add(gid)
        if len(rows) < page_size:
            return enabled
    raise RuntimeError("ticket enabled-guild scan exceeded 100 pages")


async def get_ticket_automation_settings(guild_id: int) -> Dict[str, Any]:
    return await asyncio.to_thread(_get_automation_settings_sync, guild_id)


def _upsert_automation_settings_sync(guild_id: int, patch: Dict[str, Any]) -> bool:
    payload = {
        "guild_id": str(int(guild_id)),
        **patch,
        "updated_at": now_utc().isoformat(),
    }

    def _write():
        _settings_table().upsert(payload, on_conflict="guild_id").execute()

    try:
        _execute_db(f"ticket automation settings upsert ({guild_id})", _write)
        return True
    except Exception as e:
        print("⚠️ Failed writing ticket automation settings:", repr(e))
        return False


async def upsert_ticket_automation_settings(guild_id: int, patch: Dict[str, Any]) -> bool:
    return await asyncio.to_thread(_upsert_automation_settings_sync, guild_id, patch)


def _get_ticket_state_sync(guild_id: int, channel_id: int) -> Dict[str, Any]:
    def _read():
        res = (
            _state_table()
            .select("*")
            .eq("guild_id", str(int(guild_id)))
            .eq("channel_id", str(int(channel_id)))
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        return dict(rows[0]) if rows else {}

    try:
        return _execute_db(f"ticket automation state read ({guild_id}/{channel_id})", _read) or {}
    except Exception:
        return {}


def _upsert_ticket_state_sync(guild_id: int, channel_id: int, patch: Dict[str, Any]) -> bool:
    payload = {
        "guild_id": str(int(guild_id)),
        "channel_id": str(int(channel_id)),
        **patch,
        "updated_at": now_utc().isoformat(),
    }

    def _write():
        _state_table().upsert(payload, on_conflict="guild_id,channel_id").execute()

    try:
        _execute_db(f"ticket automation state upsert ({guild_id}/{channel_id})", _write)
        return True
    except Exception as e:
        print("⚠️ Failed writing ticket automation state:", repr(e))
        return False


def _list_active_tickets_sync(guild_id: int) -> List[Dict[str, Any]]:
    def _read():
        sb = get_supabase(force_new=False)
        if sb is None:
            return []
        res = (
            sb.table("tickets")
            .select("*")
            .eq("guild_id", str(int(guild_id)))
            .or_("status.eq.open,status.eq.claimed")
            .order("created_at", desc=False)
            .execute()
        )
        return getattr(res, "data", None) or []

    try:
        rows = _execute_db(f"ticket automation active tickets read ({guild_id})", _read) or []
        return [dict(x) for x in rows if isinstance(x, dict)]
    except Exception as e:
        print("⚠️ Failed listing active tickets:", repr(e))
        return []


def _row_status(row: Dict[str, Any]) -> str:
    try:
        raw = _safe_str(row.get("status")).lower()
        if raw in {"open", "claimed", "closed", "deleted"}:
            return raw
        if raw in {"active", "reopened"}:
            return "open"
    except Exception:
        pass
    return "unknown"


def _ticket_archive_category_id() -> int:
    for key in (
        "TICKET_ARCHIVE_CATEGORY_ID",
        "TICKET_ARCHIVED_CATEGORY_ID",
        "ARCHIVED_TICKET_CATEGORY_ID",
        "ARCHIVE_TICKET_CATEGORY_ID",
    ):
        try:
            value = int(globals().get(key, 0) or 0)
            if value > 0:
                return value
        except Exception:
            continue
    return 0


def _looks_like_archive_category_name(name: str) -> bool:
    text = _safe_str(name).lower()
    if not text:
        return False
    markers = (
        "archive",
        "archived",
        "ticket archive",
        "tickets archive",
        "archived tickets",
        "closed tickets",
    )
    return any(marker in text for marker in markers)


def _resolve_archive_category(guild: discord.Guild) -> Optional[discord.CategoryChannel]:
    explicit_id = _ticket_archive_category_id()
    if explicit_id > 0:
        try:
            maybe = guild.get_channel(explicit_id)
            if isinstance(maybe, discord.CategoryChannel):
                return maybe
        except Exception:
            pass

    try:
        for category in guild.categories:
            if _looks_like_archive_category_name(category.name):
                return category
    except Exception:
        pass

    return None


def _channel_looks_closed(channel: discord.abc.GuildChannel) -> bool:
    try:
        return _safe_str(getattr(channel, "name", "")).lower().startswith("closed-")
    except Exception:
        return False


def _channel_is_in_archive_category(channel: discord.abc.GuildChannel) -> bool:
    try:
        guild = getattr(channel, "guild", None)
        category = getattr(channel, "category", None)
        if guild is None or category is None or not isinstance(category, discord.CategoryChannel):
            return False

        archive = _resolve_archive_category(guild)
        if archive is not None and int(category.id) == int(archive.id):
            return True

        return _looks_like_archive_category_name(category.name)
    except Exception:
        return False


def _ticket_effectively_closed(channel: discord.abc.GuildChannel, row: Dict[str, Any]) -> bool:
    status = _row_status(row)
    if status in {"closed", "deleted"}:
        return True
    if _channel_looks_closed(channel):
        return True
    if _channel_is_in_archive_category(channel):
        return True
    return False


def _ticket_has_transcript(row: Dict[str, Any]) -> bool:
    try:
        return bool(
            _safe_str(row.get("transcript_url"))
            or _safe_str(row.get("transcript_message_id"))
            or _safe_str(row.get("transcript_channel_id"))
        )
    except Exception:
        return False


async def _resolve_ticket_channel(guild: discord.Guild, row: Dict[str, Any]) -> Optional[discord.abc.GuildChannel]:
    channel_id = _safe_int(row.get("channel_id") or row.get("discord_thread_id"), 0)
    if channel_id <= 0:
        return None

    try:
        ch = guild.get_channel(channel_id)
        if ch is not None:
            return ch
    except Exception:
        pass

    try:
        fetched = await guild.fetch_channel(channel_id)
        return fetched
    except Exception:
        return None


async def _resolve_owner(guild: discord.Guild, row: Dict[str, Any]) -> Optional[discord.Member]:
    owner_id = _safe_int(row.get("owner_id") or row.get("user_id"), 0)
    if owner_id <= 0:
        return None

    try:
        member = guild.get_member(owner_id)
        if member is not None:
            return member
    except Exception:
        pass

    try:
        fetched = await guild.fetch_member(owner_id)
        if isinstance(fetched, discord.Member):
            return fetched
    except Exception:
        pass

    return None


async def _opener_has_left(guild: discord.Guild, row: Dict[str, Any]) -> bool:
    """True only on positive evidence the ticket opener left the guild.

    Positive evidence = an owner id on the ticket row, no cached member,
    and Discord answering NotFound to a member fetch. A missing owner id,
    a successful lookup, or any other fetch error (rate limit, outage)
    is NOT evidence of leaving, so the ticket is left alone.
    """
    owner_id = _safe_int(row.get("owner_id") or row.get("user_id"), 0)
    if owner_id <= 0:
        return False

    try:
        if guild.get_member(owner_id) is not None:
            return False
    except Exception:
        return False

    try:
        fetched = await guild.fetch_member(owner_id)
    except discord.NotFound:
        return True
    except Exception:
        return False

    return fetched is None


async def _resolve_assignee(guild: discord.Guild, row: Dict[str, Any]) -> Optional[discord.Member]:
    assignee_id = _safe_int(row.get("assigned_to") or row.get("claimed_by"), 0)
    if assignee_id <= 0:
        return None

    try:
        member = guild.get_member(assignee_id)
        if member is not None:
            return member
    except Exception:
        pass

    try:
        fetched = await guild.fetch_member(assignee_id)
        if isinstance(fetched, discord.Member):
            return fetched
    except Exception:
        pass

    return None


def _effective_last_activity(row: Dict[str, Any]) -> Optional[datetime]:
    candidates: List[datetime] = []

    try:
        cid = _safe_int(row.get("channel_id") or row.get("discord_thread_id"), 0)
        if cid > 0:
            runtime_dt = TICKET_LAST_ACTIVITY.get(int(cid))
            if isinstance(runtime_dt, datetime):
                if runtime_dt.tzinfo is None:
                    runtime_dt = runtime_dt.replace(tzinfo=timezone.utc)
                candidates.append(runtime_dt.astimezone(timezone.utc))
    except Exception:
        pass

    for field in ("last_activity_at", "last_message_at", "updated_at", "created_at"):
        dt = _parse_iso(row.get(field))
        if dt is not None:
            candidates.append(dt)

    if not candidates:
        return None
    return max(candidates)


async def _safe_send_message(channel: discord.abc.Messageable, content: str) -> bool:
    try:
        await channel.send(
            content,
            allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
        )
        return True
    except Exception as e:
        print("⚠️ Ticket automation send failed:", repr(e))
        return False


async def _send_staff_alert(guild: discord.Guild, settings: Dict[str, Any], content: str) -> bool:
    channel_id = _safe_int(settings.get("staff_alert_channel_id"), 0)
    if channel_id <= 0:
        return False

    try:
        ch = guild.get_channel(channel_id)
        if ch is None:
            try:
                ch = await guild.fetch_channel(channel_id)
            except Exception:
                ch = None
        if ch is None or not hasattr(ch, "send"):
            return False
        return await _safe_send_message(ch, content)  # type: ignore[arg-type]
    except Exception:
        return False


async def _send_sla_breach_alert(
    guild: discord.Guild,
    channel: discord.abc.GuildChannel,
    row: Dict[str, Any],
    settings: Dict[str, Any],
) -> bool:
    owner = await _resolve_owner(guild, row)
    assignee = await _resolve_assignee(guild, row)
    due = _parse_iso(row.get("sla_deadline"))
    channel_ref = getattr(channel, "mention", f"`{getattr(channel, 'id', 'unknown')}`")
    msg = (
        f"🚨 **SLA BREACH** for {channel_ref} "
        f"(ticket #{_safe_str(row.get('ticket_number'), 'unknown')}).\n"
        f"Owner: {owner.mention if owner else 'unknown'}\n"
        f"Assignee: {assignee.mention if assignee else 'unassigned'}\n"
        f"Due: {_discord_ts(due)}"
    )

    sent_main = False
    if isinstance(channel, (discord.TextChannel, discord.Thread)):
        sent_main = await _safe_send_message(channel, msg)

    sent_staff = await _send_staff_alert(guild, settings, msg)
    return sent_main or sent_staff


async def _send_inactivity_reminder(
    guild: discord.Guild,
    channel: discord.abc.GuildChannel,
    row: Dict[str, Any],
    minutes_idle: int,
    settings: Dict[str, Any],
) -> bool:
    owner = await _resolve_owner(guild, row)
    assignee = await _resolve_assignee(guild, row)

    mentions = []
    if owner is not None:
        mentions.append(owner.mention)
    if assignee is not None and (owner is None or assignee.id != owner.id):
        mentions.append(assignee.mention)

    prefix = " ".join(mentions).strip()
    if prefix:
        prefix += " "

    msg = (
        f"{prefix}⏰ This ticket has been inactive for about **{minutes_idle} minute(s)**.\n"
        f"Please respond before it is auto-closed."
    )

    sent_main = False
    if isinstance(channel, (discord.TextChannel, discord.Thread)):
        sent_main = await _safe_send_message(channel, msg)

    channel_ref = getattr(channel, "mention", f"`{getattr(channel, 'id', 'unknown')}`")
    sent_staff = await _send_staff_alert(
        guild,
        settings,
        f"⏰ Inactivity reminder sent for {channel_ref} "
        f"(ticket #{_safe_str(row.get('ticket_number'), 'unknown')}).",
    )
    return sent_main or sent_staff


async def _repair_stale_closed_drift(
    guild: discord.Guild,
    channel: discord.abc.GuildChannel,
    row: Dict[str, Any],
) -> bool:
    if not isinstance(channel, discord.TextChannel):
        return False
    if service_mark_ticket_closed is None:
        return False
    if not _ticket_effectively_closed(channel, row):
        return False
    if _row_status(row) not in {"open", "claimed", "unknown"}:
        return False

    try:
        await service_mark_ticket_closed(
            channel=channel,
            closed_by=guild.me if getattr(guild, "me", None) else None,
            reason="State repaired by ticket automation worker",
        )
        return True
    except Exception as e:
        print("⚠️ Ticket automation state repair failed:", repr(e))
        return False


async def _move_ticket_to_archive_if_configured(channel: discord.TextChannel) -> bool:
    archive_category = _resolve_archive_category(channel.guild)
    if archive_category is None:
        return False

    try:
        if channel.category and int(channel.category.id) == int(archive_category.id):
            return True
    except Exception:
        pass

    try:
        await channel.edit(
            category=archive_category,
            sync_permissions=False,
            reason="Ticket auto-closed -> move to archive category",
        )
        return True
    except Exception as e:
        print("⚠️ Ticket automation archive move failed:", repr(e))
        return False


async def _auto_close_ticket(
    guild: discord.Guild,
    channel: discord.abc.GuildChannel,
    row: Dict[str, Any],
    minutes_idle: int,
    settings: Dict[str, Any],
    *,
    reason_override: Optional[str] = None,
) -> bool:
    if not isinstance(channel, discord.TextChannel):
        return False
    if not callable(service_mark_ticket_closed):
        return False

    reason = reason_override or f"Auto-closed after {minutes_idle} minute(s) of inactivity."
    owner = await _resolve_owner(guild, row)
    actor = guild.me if getattr(guild, "me", None) else None

    transcript_url: Optional[str] = None
    if callable(transcript_post_to_channel) and not _ticket_has_transcript(row):
        try:
            _msg, transcript_url = await transcript_post_to_channel(
                ticket_channel=channel,
                deleted_by=actor,
                reason=reason,
            )
        except Exception as e:
            print("⚠️ Ticket automation transcript failed:", repr(e))

    try:
        closed_ok = await service_mark_ticket_closed(
            channel=channel,
            closed_by=actor,
            reason=reason,
        )
    except Exception as e:
        print("⚠️ Ticket automation DB close failed:", repr(e))
        return False

    if not closed_ok:
        return False

    moved_to_archive = await _move_ticket_to_archive_if_configured(channel)

    try:
        transcript_line = f"\n🧾 Transcript: {transcript_url}" if transcript_url else ""
        archive_line = (
            f"\n📦 Moved to archive category: **{channel.category.name}**"
            if moved_to_archive and channel.category is not None
            else ""
        )
        owner_line = f"{owner.mention} " if owner is not None else ""
        await _safe_send_message(channel, f"🧹 {owner_line}{reason}{archive_line}{transcript_line}")
    except Exception:
        pass

    channel_ref = getattr(channel, "mention", f"`{getattr(channel, 'id', 'unknown')}`")
    try:
        if reason_override:
            alert_text = (
                f"🧹 Auto-closed {channel_ref} "
                f"(ticket #{_safe_str(row.get('ticket_number'), 'unknown')}): {reason}"
            )
        else:
            alert_text = (
                f"🧹 Auto-closed {channel_ref} "
                f"(ticket #{_safe_str(row.get('ticket_number'), 'unknown')}) after {minutes_idle} minute(s) of inactivity."
            )
        await _send_staff_alert(guild, settings, alert_text)
    except Exception:
        pass

    return True


async def _process_ticket(guild: discord.Guild, row: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, int]:
    summary = {
        "checked": 1,
        "sla_breach_alerts": 0,
        "inactivity_reminders": 0,
        "auto_closed": 0,
        "opener_left_closed": 0,
        "state_repairs": 0,
        "missing_channels": 0,
        "skipped_closed_drift": 0,
    }

    if _row_status(row) not in {"open", "claimed"}:
        return summary

    channel = await _resolve_ticket_channel(guild, row)
    if channel is None:
        summary["missing_channels"] += 1
        return summary

    channel_id = _safe_int(row.get("channel_id") or row.get("discord_thread_id"), 0)
    if channel_id <= 0:
        summary["missing_channels"] += 1
        return summary

    repaired = await _repair_stale_closed_drift(guild, channel, row)
    if repaired:
        summary["state_repairs"] += 1
        return summary

    if _ticket_effectively_closed(channel, row):
        summary["skipped_closed_drift"] += 1
        return summary

    # Opener-leave close runs before reminders/SLA: there is nobody left
    # to remind, and a departed opener's ticket should not sit open until
    # the inactivity timer (if that is even enabled) eventually fires.
    if _safe_bool(settings.get("close_on_opener_leave_enabled"), False) and await _opener_has_left(guild, row):
        closed = await _auto_close_ticket(
            guild,
            channel,
            row,
            0,
            settings,
            reason_override="Auto-closed because the ticket opener left the server.",
        )
        if closed:
            summary["auto_closed"] += 1
            summary["opener_left_closed"] += 1
            await asyncio.to_thread(
                _upsert_ticket_state_sync,
                guild.id,
                channel_id,
                {"auto_closed_at": now_utc().isoformat()},
            )
        return summary

    state = await asyncio.to_thread(_get_ticket_state_sync, guild.id, channel_id)
    now = now_utc()

    due = _parse_iso(row.get("sla_deadline"))
    sla_alerted_at = _parse_iso(state.get("sla_breach_alert_sent_at"))
    if (
        _safe_bool(settings.get("sla_breach_alerts_enabled"), True)
        and due is not None
        and now >= due
        and sla_alerted_at is None
    ):
        sent = await _send_sla_breach_alert(guild, channel, row, settings)
        if sent:
            summary["sla_breach_alerts"] += 1
            await asyncio.to_thread(
                _upsert_ticket_state_sync,
                guild.id,
                channel_id,
                {"sla_breach_alert_sent_at": now.isoformat()},
            )
            state["sla_breach_alert_sent_at"] = now.isoformat()

    last_activity = _effective_last_activity(row)
    if last_activity is None:
        return summary

    minutes_idle = max(0, int((now - last_activity).total_seconds() // 60))
    reminder_after = max(1, _safe_int(settings.get("inactivity_reminder_minutes"), 240))
    auto_close_after = max(reminder_after + 1, _safe_int(settings.get("auto_close_minutes"), 1440))

    last_reminder_at = _parse_iso(state.get("last_inactivity_reminder_at"))
    auto_closed_at = _parse_iso(state.get("auto_closed_at"))

    should_send_reminder = (
        _safe_bool(settings.get("inactivity_reminders_enabled"), True)
        and minutes_idle >= reminder_after
        and (
            last_reminder_at is None
            or last_activity > last_reminder_at
        )
    )

    if should_send_reminder:
        sent = await _send_inactivity_reminder(guild, channel, row, minutes_idle, settings)
        if sent:
            summary["inactivity_reminders"] += 1
            await asyncio.to_thread(
                _upsert_ticket_state_sync,
                guild.id,
                channel_id,
                {"last_inactivity_reminder_at": now.isoformat()},
            )
            state["last_inactivity_reminder_at"] = now.isoformat()

    if (
        _safe_bool(settings.get("auto_close_enabled"), False)
        and minutes_idle >= auto_close_after
        and auto_closed_at is None
    ):
        closed = await _auto_close_ticket(guild, channel, row, minutes_idle, settings)
        if closed:
            summary["auto_closed"] += 1
            await asyncio.to_thread(
                _upsert_ticket_state_sync,
                guild.id,
                channel_id,
                {"auto_closed_at": now.isoformat()},
            )

    return summary


async def run_ticket_automation_pass(*, guild_id: Optional[int] = None) -> Dict[str, Any]:
    global _LAST_AUTOMATION_RUN_AT

    guilds = []
    if guild_id is not None:
        guild = bot.get_guild(int(guild_id))
        if guild is not None:
            guilds = [guild]
    else:
        # The default is disabled, so do not issue thousands of SELECTs for
        # inactive guilds on every sweep. Each enabled guild still receives
        # an authoritative, fresh settings read before ticket mutations.
        enabled_ids = await asyncio.to_thread(
            _list_enabled_ticket_automation_guild_ids_sync
        )
        guilds = [
            guild for guild in list(bot.guilds)
            if int(guild.id) in enabled_ids
        ]

    overall = {
        "guilds_checked": 0,
        "tickets_checked": 0,
        "sla_breach_alerts": 0,
        "inactivity_reminders": 0,
        "auto_closed": 0,
        "opener_left_closed": 0,
        "state_repairs": 0,
        "missing_channels": 0,
        "skipped_closed_drift": 0,
    }

    async def _process_guild(guild: discord.Guild) -> bool:
        async with _automation_guild_lock(int(guild.id)):
            settings = await get_ticket_automation_settings(int(guild.id))
            if not _safe_bool(settings.get("enabled"), False):
                return True

            overall["guilds_checked"] += 1
            rows = await asyncio.to_thread(_list_active_tickets_sync, int(guild.id))

            guild_summary = {
                "guild_id": int(guild.id),
                "tickets_checked": 0,
                "sla_breach_alerts": 0,
                "inactivity_reminders": 0,
                "auto_closed": 0,
                "opener_left_closed": 0,
                "state_repairs": 0,
                "missing_channels": 0,
                "skipped_closed_drift": 0,
            }

            guild_had_error = False
            for row in rows:
                try:
                    result = await _process_ticket(guild, row, settings)
                    guild_summary["tickets_checked"] += result.get("checked", 0)
                    guild_summary["sla_breach_alerts"] += result.get("sla_breach_alerts", 0)
                    guild_summary["inactivity_reminders"] += result.get("inactivity_reminders", 0)
                    guild_summary["auto_closed"] += result.get("auto_closed", 0)
                    guild_summary["opener_left_closed"] += result.get("opener_left_closed", 0)
                    guild_summary["state_repairs"] += result.get("state_repairs", 0)
                    guild_summary["missing_channels"] += result.get("missing_channels", 0)
                    guild_summary["skipped_closed_drift"] += result.get("skipped_closed_drift", 0)
                except Exception as e:
                    guild_had_error = True
                    print("⚠️ Ticket automation process error:", repr(e))

            _LAST_AUTOMATION_SUMMARY[int(guild.id)] = guild_summary
            overall["tickets_checked"] += guild_summary["tickets_checked"]
            overall["sla_breach_alerts"] += guild_summary["sla_breach_alerts"]
            overall["inactivity_reminders"] += guild_summary["inactivity_reminders"]
            overall["auto_closed"] += guild_summary["auto_closed"]
            overall["opener_left_closed"] += guild_summary["opener_left_closed"]
            overall["state_repairs"] += guild_summary["state_repairs"]
            overall["missing_channels"] += guild_summary["missing_channels"]
            overall["skipped_closed_drift"] += guild_summary["skipped_closed_drift"]

            print(
                "🤖 ticket_automation:",
                f"guild={guild.id}",
                f"checked={guild_summary['tickets_checked']}",
                f"sla_alerts={guild_summary['sla_breach_alerts']}",
                f"reminders={guild_summary['inactivity_reminders']}",
                f"auto_closed={guild_summary['auto_closed']}",
                f"state_repairs={guild_summary['state_repairs']}",
                f"missing_channels={guild_summary['missing_channels']}",
            )

        return not guild_had_error

    sweep = await run_bounded_guild_sweep(
        guilds,
        _process_guild,
        concurrency=_ticket_sweep_concurrency(),
        on_error=lambda guild, exc: print(
            "⚠️ Ticket automation guild sweep failed "
            f"guild={getattr(guild, 'id', '?')} "
            f"error={type(exc).__name__}: {exc}"
        ),
    )
    overall["guilds_total"] = sweep.total
    overall["guilds_failed"] = sweep.failed
    overall["cycle_seconds"] = round(sweep.seconds, 2)
    print(
        "🤖 ticket automation cycle "
        f"guilds={sweep.total} enabled={overall['guilds_checked']} "
        f"failed={sweep.failed} concurrency={sweep.concurrency} "
        f"elapsed_s={sweep.seconds:.2f}"
    )

    _LAST_AUTOMATION_RUN_AT = now_utc()
    return overall


async def ticket_automation_loop() -> None:
    await bot.wait_until_ready()
    print("🤖 Ticket automation worker started")
    await asyncio.sleep(random.uniform(0.0, 15.0))

    while not bot.is_closed():
        started = time.monotonic()
        try:
            await run_ticket_automation_pass()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("❌ Ticket automation loop error:", repr(e))

        elapsed = time.monotonic() - started
        # Jitter and a minimum rest prevent immediate full-fleet re-scans
        # when the configured polling interval is shorter than the sweep.
        await asyncio.sleep(
            max(10.0, AUTOMATION_POLL_SECONDS - elapsed)
            + random.uniform(0.0, 10.0)
        )


def start_ticket_automation_worker() -> None:
    global _TICKET_AUTOMATION_TASK

    if _TICKET_AUTOMATION_TASK is not None and not _TICKET_AUTOMATION_TASK.done():
        return

    if not claim_startup_flag("ticket_automation_worker"):
        return

    _TICKET_AUTOMATION_TASK = bot.loop.create_task(ticket_automation_loop())


def get_ticket_automation_runtime_status() -> Dict[str, Any]:
    task_running = bool(_TICKET_AUTOMATION_TASK is not None and not _TICKET_AUTOMATION_TASK.done())
    return {
        "task_running": task_running,
        "poll_seconds": AUTOMATION_POLL_SECONDS,
        "last_run_at": _LAST_AUTOMATION_RUN_AT.isoformat() if _LAST_AUTOMATION_RUN_AT else None,
        "guild_summaries": dict(_LAST_AUTOMATION_SUMMARY),
    }
