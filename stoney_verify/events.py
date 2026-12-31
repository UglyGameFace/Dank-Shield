# ============================================================
# File: stoney_verify/events.py
# ============================================================

from __future__ import annotations

import asyncio
import os
import traceback
from collections import deque
from weakref import WeakValueDictionary
from datetime import timedelta
from typing import Any, Deque, Dict, List, Optional, Tuple

import discord

from .globals import *
from . import role_truth
from .tickets_new.member_intelligence_cache import invalidate_member_intelligence

# Split-out admin slash commands
from . import verify_admin_commands  # noqa: F401
from . import spam_guard  # noqa: F401
from . import stoner_chat  # noqa: F401

from .raidguard import (
    assess_member_join_risk,
    _maybe_trigger_raid,
    _mass_role_strip_if_needed,
    _post_raidlog,
)

from .modlog import (
    _post_modlog,
    _get_modlog_channel,
    _audit_find_recent_ban,
    build_member_leave_embed,
    maybe_log_member_update_diff,
    maybe_log_recent_ban,
    maybe_log_recent_kick,
    maybe_log_voice_state_update,
    record_recent_unban,
)

from .vc_verify import _can_manage_channel, _get_vc_channel, vc_sweeper_loop

try:
    from .guild_config import get_guild_config, public_config_isolation_enabled
except Exception:
    get_guild_config = None  # type: ignore

    def public_config_isolation_enabled() -> bool:  # type: ignore
        return True

try:
    from . import vc_sessions
except Exception:
    vc_sessions = None  # type: ignore

try:
    from .channel_cleanup import ensure_channel_cleanup_worker_started
except Exception:
    async def ensure_channel_cleanup_worker_started() -> bool:
        return False

# Timer helpers from commands.py
try:
    from .commands import (
        start_join_grace_then_kick_timer_for_member,
        cancel_verification_wait_timers_for_member,
    )
except Exception:
    async def start_join_grace_then_kick_timer_for_member(
        member: discord.Member,
        source_channel: Optional[discord.TextChannel] = None,
        grace_minutes: Optional[int] = None,
    ) -> bool:
        return False

    async def cancel_verification_wait_timers_for_member(guild_id: int, user_id: int) -> bool:
        return False

try:
    from .members_new.sync_service import (
        sync_member_to_supabase as new_sync_member_to_supabase,
        mark_member_left as new_mark_member_left,
    )
except Exception:
    new_sync_member_to_supabase = None  # type: ignore
    new_mark_member_left = None  # type: ignore


# ============================================================
# Internal helpers
# ============================================================

def _ensure_gid_dict_of_lists(container: Any, gid: int) -> None:
    try:
        if gid not in container or container.get(gid) is None:
            container[gid] = {}
        if not isinstance(container[gid], dict):
            container[gid] = {}
    except Exception:
        try:
            container[gid] = {}
        except Exception:
            pass


def _ensure_bucket_list(container: Any, gid: int, bucket: str) -> None:
    try:
        _ensure_gid_dict_of_lists(container, gid)
        if bucket not in container[gid] or container[gid].get(bucket) is None:
            container[gid][bucket] = []
        if not isinstance(container[gid][bucket], list):
            container[gid][bucket] = []
    except Exception:
        pass


def _ensure_gid_dict(container: Any, gid: int) -> None:
    try:
        if gid not in container or container.get(gid) is None:
            container[gid] = {}
        if not isinstance(container[gid], dict):
            container[gid] = {}
    except Exception:
        try:
            container[gid] = {}
        except Exception:
            pass


# A join burst needs only a bounded recent window, never every join since boot.
_MAX_RAID_JOIN_TIMESTAMPS = 4096


def _ensure_gid_join_deque(container: Any, gid: int) -> None:
    try:
        current = container.get(gid)
        if not isinstance(current, deque) or current.maxlen != _MAX_RAID_JOIN_TIMESTAMPS:
            container[gid] = deque(current if isinstance(current, (list, deque)) else (), maxlen=_MAX_RAID_JOIN_TIMESTAMPS)
    except Exception:
        container[gid] = deque(maxlen=_MAX_RAID_JOIN_TIMESTAMPS)


def _member_has_role_id(member: discord.Member, role_id: int) -> bool:
    return role_truth.member_has_role_id(member, role_id)


def _member_has_any_safe_access_role(member: discord.Member, *, include_unverified: bool = True) -> bool:
    return bool(
        role_truth.member_has_any_safe_access_role(
            member,
            include_unverified=include_unverified,
        )
    )


def _member_is_pending_verification(member: discord.Member) -> bool:
    return bool(role_truth.member_is_pending_verification(member))


def _as_int(v: Any, default: int = 0) -> int:
    try:
        if v is None or isinstance(v, bool):
            return default
        return int(str(v).strip())
    except Exception:
        return default


def _startup_task_running(attr_name: str) -> bool:
    try:
        task = getattr(bot, attr_name, None)
        if task and hasattr(task, "done") and not task.done():
            return True
    except Exception:
        pass
    return False


def _assign_startup_task(attr_name: str, coro) -> None:
    try:
        task = asyncio.create_task(coro)
        setattr(bot, attr_name, task)
    except Exception:
        pass


async def _new_sync_member_safe(
    member: discord.Member,
    *,
    in_guild: bool,
    risk_profile: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        if callable(new_sync_member_to_supabase):
            try:
                await new_sync_member_to_supabase(
                    member,
                    in_guild=in_guild,
                    risk_profile=risk_profile,
                )
            except TypeError:
                await new_sync_member_to_supabase(member, in_guild=in_guild)
            return
        print("⚠️ new_sync_member_to_supabase unavailable; member sync skipped")
    except Exception as e:
        print("⚠️ new_sync_member_to_supabase failed:", repr(e))


async def _new_mark_member_left_safe(member: discord.Member) -> None:
    try:
        if callable(new_mark_member_left):
            await new_mark_member_left(member)
            return
        print("⚠️ new_mark_member_left unavailable; member-left sync skipped")
    except Exception as e:
        print("⚠️ new_mark_member_left failed:", repr(e))


# ============================================================
# Async wrappers for blocking Supabase work
# ============================================================

async def _run_blocking_db(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


def _tickets_select_open_verification_sync(sb: Any, guild_id: str):
    return (
        sb.table("tickets")
        .select("*")
        .eq("guild_id", str(guild_id))
        .eq("status", "open")
        .eq("category", "verification_issue")
        .execute()
    )


async def _tickets_select_open_verification_async(sb: Any, guild_id: str):
    return await _run_blocking_db(_tickets_select_open_verification_sync, sb, guild_id)


def _vc_sessions_select_active_sync(sb: Any, guild_id: int, vc_channel_id: int, statuses: List[str]):
    return (
        sb.table("vc_verify_sessions")
        .select("*")
        .eq("guild_id", int(guild_id))
        .eq("vc_channel_id", int(vc_channel_id))
        .in_("status", statuses)
        .limit(50)
        .execute()
    )


async def _vc_sessions_select_active_async(sb: Any, guild_id: int, vc_channel_id: int, statuses: List[str]):
    return await _run_blocking_db(_vc_sessions_select_active_sync, sb, guild_id, vc_channel_id, statuses)


# ============================================================
# Verification ticket cleanup helpers
# ============================================================

async def _auto_close_verification_ticket_for_departed_member(
    member: discord.Member,
    *,
    leave_reason: str,
) -> None:
    from .tickets_new.departed_member_cleanup_service import close_verification_ticket_for_departed_member

    await close_verification_ticket_for_departed_member(member, leave_reason=leave_reason)


async def _reconcile_stale_open_verification_tickets() -> None:
    from .tickets_new.departed_member_cleanup_service import reconcile_stale_open_verification_tickets

    guilds = list(getattr(bot, "guilds", []) or [])
    await reconcile_stale_open_verification_tickets(guilds)


# ============================================================
# Member sync service delegates
# ============================================================

async def _sync_member_to_supabase(
    member: discord.Member,
    in_guild: bool = True,
    risk_profile: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        if callable(new_sync_member_to_supabase):
            try:
                await new_sync_member_to_supabase(
                    member,
                    in_guild=in_guild,
                    risk_profile=risk_profile,
                )
            except TypeError:
                await new_sync_member_to_supabase(member, in_guild=in_guild)
            return
        print("⚠️ member sync service unavailable; member sync skipped")
    except Exception as e:
        print("⚠️ _sync_member_to_supabase service delegate failed:", repr(e))


async def _mark_member_left(member: discord.Member) -> None:
    try:
        if callable(new_mark_member_left):
            await new_mark_member_left(member)
            return
        print("⚠️ member-left sync service unavailable; member-left sync skipped")
    except Exception as e:
        print("⚠️ _mark_member_left service delegate failed:", repr(e))


def _join_truth_quality(entry_method: str, *, invite_code: Optional[str] = None, invited_by: Optional[str] = None) -> Tuple[str, int, str]:
    from .members_new.join_context_service import join_truth_quality

    return join_truth_quality(entry_method, invite_code=invite_code, invited_by=invited_by)


def _build_join_context(
    *,
    entry_method: str,
    join_source: str,
    verification_source: str,
    invite_code: Optional[str] = None,
    invited_by: Optional[str] = None,
    invited_by_name: Optional[str] = None,
    vouched_by: Optional[str] = None,
    vouched_by_name: Optional[str] = None,
    approved_by: Optional[str] = None,
    approved_by_name: Optional[str] = None,
    entry_reason: Optional[str] = None,
    approval_reason: Optional[str] = None,
    join_note: Optional[str] = None,
    channel_id: Optional[str] = None,
    channel_name: Optional[str] = None,
    vanity_used: bool = False,
    source_ticket_id: Optional[str] = None,
) -> Dict[str, Any]:
    from .members_new.join_context_service import build_join_context

    return build_join_context(
        entry_method=entry_method,
        join_source=join_source,
        verification_source=verification_source,
        invite_code=invite_code,
        invited_by=invited_by,
        invited_by_name=invited_by_name,
        vouched_by=vouched_by,
        vouched_by_name=vouched_by_name,
        approved_by=approved_by,
        approved_by_name=approved_by_name,
        entry_reason=entry_reason,
        approval_reason=approval_reason,
        join_note=join_note,
        channel_id=channel_id,
        channel_name=channel_name,
        vanity_used=vanity_used,
        source_ticket_id=source_ticket_id,
    )


async def _refresh_guild_invite_cache(guild: discord.Guild) -> bool:
    from .members_new.join_context_service import warm_invite_cache_for_guild

    return await warm_invite_cache_for_guild(guild)


async def _detect_join_entry_context(member: discord.Member) -> Dict[str, Any]:
    from .members_new.join_context_service import detect_join_entry_context

    return await detect_join_entry_context(member)


async def _persist_member_join_context(
    member: discord.Member,
    risk_profile: Optional[Dict[str, Any]] = None,
    context: Optional[Dict[str, Any]] = None,
) -> None:
    from .members_new.join_context_service import persist_member_join_context

    try:
        await persist_member_join_context(member, risk_profile=risk_profile, context=context)
    except TypeError:
        await persist_member_join_context(member, risk_profile=risk_profile)


def _join_context_modlog_value(context: Optional[Dict[str, Any]]) -> str:
    try:
        ctx = dict(context or {})
        if not ctx:
            return ""

        unknown_values = {
            "",
            "unknown",
            "unknown_join",
            "none",
            "null",
            "invite_unresolved",
            "invite_cache_warming",
            "invite_tracking_unavailable",
        }
        method = str(ctx.get("entry_method") or "").strip()
        quality = str(ctx.get("entry_truth_quality") or "").strip()
        confidence = _as_int(ctx.get("entry_confidence"), 0)
        reason = str(
            ctx.get("entry_quality_reason")
            or ctx.get("entry_reason")
            or ""
        ).strip()

        lines: List[str] = []
        code = str(ctx.get("invite_code") or "").strip()
        if code.lower() not in unknown_values:
            lines.append(f"**Invite:** `discord.gg/{code}`")

        inviter_id = str(ctx.get("invited_by") or "").strip()
        inviter_name = str(ctx.get("invited_by_name") or "").strip()
        if inviter_id.isdigit():
            lines.append(
                f"**Inviter:** <@{inviter_id}> (`{inviter_name or inviter_id}`)"
            )
        elif inviter_name and inviter_name.lower() not in unknown_values:
            lines.append(f"**Inviter:** `{inviter_name}`")

        channel_id = str(ctx.get("channel_id") or "").strip()
        channel_name = str(ctx.get("channel_name") or "").strip()
        if channel_id.isdigit():
            lines.append(
                f"**Invite Channel:** <#{channel_id}> (`#{channel_name or channel_id}`)"
            )
        elif channel_name and channel_name.lower() not in unknown_values:
            lines.append(f"**Invite Channel:** `#{channel_name}`")

        if bool(ctx.get("vanity_used")):
            lines.append("**Source:** Server vanity invite")
        elif method.lower() not in unknown_values and not code:
            lines.append(f"**Entry:** `{method.replace('_', ' ')}`")

        if quality.lower() not in unknown_values and confidence > 0:
            lines.append(f"**Attribution:** `{quality}` • `{confidence}/100`")
        if reason and lines:
            lines.append(f"**Note:** {reason[:240]}")

        return "\n".join(lines)[:1024]
    except Exception:
        return ""


# ============================================================
# VC session helpers
# ============================================================

def _vc_meta_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        meta = row.get("meta") or {}
        return meta if isinstance(meta, dict) else {}
    except Exception:
        return {}


def _vc_owner_id_from_row(row: Dict[str, Any]) -> int:
    return _as_int(
        row.get("owner_id")
        or row.get("requester_id")
        or _vc_meta_dict(row).get("owner_id")
        or _vc_meta_dict(row).get("requester_id"),
        0,
    )


def _vc_staff_ids_from_row(row: Dict[str, Any]) -> List[int]:
    meta = _vc_meta_dict(row)
    raw_values = [
        row.get("staff_id"),
        row.get("accepted_by"),
        row.get("started_by"),
        row.get("claimed_by"),
        row.get("current_staff_id"),
        meta.get("staff_id"),
        meta.get("accepted_by"),
        meta.get("started_by"),
        meta.get("claimed_by"),
        meta.get("current_staff_id"),
        meta.get("takeover_staff_id"),
        meta.get("restart_staff_id"),
        meta.get("assigned_staff_id"),
    ]

    out: List[int] = []
    seen: set[int] = set()

    for value in raw_values:
        rid = _as_int(value, 0)
        if rid > 0 and rid not in seen:
            seen.add(rid)
            out.append(rid)

    return out


def _vc_row_token(row: Dict[str, Any]) -> str:
    try:
        return str(row.get("token") or "").strip()
    except Exception:
        return ""


def _vc_row_status(row: Dict[str, Any]) -> str:
    try:
        return str(row.get("status") or "").upper().strip()
    except Exception:
        return ""


def _member_in_target_voice(member: Optional[discord.Member], channel_id: int) -> bool:
    try:
        if member is None or channel_id <= 0:
            return False
        state = getattr(member, "voice", None)
        ch = getattr(state, "channel", None)
        return bool(ch and int(getattr(ch, "id", 0) or 0) == int(channel_id))
    except Exception:
        return False


async def _resolve_vc_verify_channel(guild: discord.Guild) -> Optional[discord.abc.GuildChannel]:
    try:
        ch = _get_vc_channel(guild)
        if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            return ch
    except Exception:
        pass

    try:
        vc_id = _as_int(globals().get("VC_VERIFY_CHANNEL_ID", 0) or globals().get("VC_VERIFY_VC_ID", 0), 0)
        if vc_id <= 0:
            return None
        fetched = await guild.fetch_channel(vc_id)
        if isinstance(fetched, (discord.VoiceChannel, discord.StageChannel)):
            return fetched
    except Exception:
        pass

    return None


async def _fetch_active_vc_session_rows(
    guild: discord.Guild,
    vc_channel_id: int,
) -> List[Dict[str, Any]]:
    sb = get_supabase()
    if not sb:
        return []

    statuses = [
        "PENDING",
        "STAFF_ACCEPTED",
        "OWNER_CONFIRMED",
        "READY",
        "STARTED",
        "IN_VC",
        "TAKEN_OVER",
        "RESTARTED",
    ]

    try:
        res = await _vc_sessions_select_active_async(sb, int(guild.id), int(vc_channel_id), statuses)
        rows = getattr(res, "data", None) or []
        return [row for row in rows if isinstance(row, dict)]
    except Exception as e:
        print("⚠️ _fetch_active_vc_session_rows failed:", repr(e))
        return []


def _vc_runtime_deps():
    from .verification_new.vc_session_runtime_service import VcRuntimeDeps

    return VcRuntimeDeps(
        vc_sessions=vc_sessions,
        vc_requests=VC_REQUESTS,
        resolve_vc_verify_channel=_resolve_vc_verify_channel,
        fetch_active_session_rows=_fetch_active_vc_session_rows,
        can_manage_channel=_can_manage_channel,
        as_int=_as_int,
        vc_row_token=_vc_row_token,
        vc_row_status=_vc_row_status,
        vc_owner_id_from_row=_vc_owner_id_from_row,
        vc_staff_ids_from_row=_vc_staff_ids_from_row,
        vc_meta_dict=_vc_meta_dict,
        member_in_target_voice=_member_in_target_voice,
    )


async def _vc_channel_is_empty(channel: discord.abc.GuildChannel) -> bool:
    from .verification_new.vc_session_runtime_service import vc_channel_is_empty

    return await vc_channel_is_empty(channel)


async def _vc_relock_session_channel(
    guild: discord.Guild,
    row: Dict[str, Any],
    *,
    reason: str = "vc session ended",
) -> bool:
    from .verification_new.vc_session_runtime_service import relock_session_channel

    return await relock_session_channel(
        guild,
        row,
        reason=reason,
        deps=_vc_runtime_deps(),
    )


async def _vc_mark_session_completed(
    guild: discord.Guild,
    row: Dict[str, Any],
) -> None:
    from .verification_new.vc_session_runtime_service import mark_session_completed

    await mark_session_completed(guild, row, deps=_vc_runtime_deps())


async def _vc_touch_session_activity(
    guild: discord.Guild,
    row: Dict[str, Any],
    *,
    reason: str,
) -> None:
    from .verification_new.vc_session_runtime_service import touch_session_activity

    await touch_session_activity(guild, row, reason=reason, deps=_vc_runtime_deps())


async def _vc_mark_owner_confirmed_if_needed(
    row: Dict[str, Any],
    owner: Optional[discord.Member],
    verify_vc_id: int,
) -> None:
    from .verification_new.vc_session_runtime_service import mark_owner_confirmed_if_needed

    await mark_owner_confirmed_if_needed(
        row,
        owner,
        verify_vc_id,
        deps=_vc_runtime_deps(),
    )


async def _vc_mark_started_if_needed(
    row: Dict[str, Any],
    owner: Optional[discord.Member],
    staff_members: List[discord.Member],
    verify_vc_id: int,
) -> None:
    from .verification_new.vc_session_runtime_service import mark_started_if_needed

    await mark_started_if_needed(
        row,
        owner,
        staff_members,
        verify_vc_id,
        deps=_vc_runtime_deps(),
    )


async def _vc_sync_runtime_request_state(
    row: Dict[str, Any],
    owner: Optional[discord.Member],
    staff_members: List[discord.Member],
    verify_vc_id: int,
) -> None:
    from .verification_new.vc_session_runtime_service import sync_runtime_request_state

    await sync_runtime_request_state(
        row,
        owner,
        staff_members,
        verify_vc_id,
        deps=_vc_runtime_deps(),
    )


async def _maybe_finish_vc_sessions_after_voice_change(
    guild: discord.Guild,
    changed_channel_ids: set[int],
) -> None:
    from .verification_new.vc_session_runtime_service import maybe_finish_vc_sessions_after_voice_change

    await maybe_finish_vc_sessions_after_voice_change(
        guild,
        changed_channel_ids,
        deps=_vc_runtime_deps(),
    )


# Guards
_AUTO_UV_REMOVAL_TS: Dict[Tuple[int, int], Any] = {}
_JOIN_VERIFY_TASKS: Dict[Tuple[int, int], asyncio.Task] = {}
_JOIN_PROCESS_LOCKS: WeakValueDictionary[Tuple[int, int], asyncio.Lock] = WeakValueDictionary()


def _member_runtime_key(guild_id: Any, member_id: Any) -> Tuple[int, int]:
    return (_as_int(guild_id, 0), _as_int(member_id, 0))


def _get_member_processing_lock(guild_id: Any, member_id: Any) -> asyncio.Lock:
    key = _member_runtime_key(guild_id, member_id)
    lock = _JOIN_PROCESS_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _JOIN_PROCESS_LOCKS[key] = lock
    return lock


async def _refetch_live_member(guild: discord.Guild, member_id: int) -> Optional[discord.Member]:
    try:
        member = guild.get_member(int(member_id))
        if isinstance(member, discord.Member):
            return member
    except Exception:
        pass

    try:
        fetched = await guild.fetch_member(int(member_id))
        if isinstance(fetched, discord.Member):
            return fetched
    except Exception:
        pass

    return None


def _timer_cfg_value(cfg: Any, key: str, default: Any = None) -> Any:
    try:
        if hasattr(cfg, "get"):
            value = cfg.get(key)
            if value is not None:
                return value
    except Exception:
        pass
    try:
        value = getattr(cfg, key, None)
        if value is not None:
            return value
    except Exception:
        pass
    return default


def _timer_cfg_bool(value: Any, default: bool = False) -> bool:
    try:
        if isinstance(value, bool):
            return value
        if value is None:
            return bool(default)
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "y", "on", "enabled"}:
            return True
        if text in {"0", "false", "no", "n", "off", "disabled"}:
            return False
    except Exception:
        pass
    return bool(default)


async def _verification_wait_timer_enabled_for_guild(guild_id: int) -> bool:
    if get_guild_config is None:
        return False
    try:
        try:
            cfg = await get_guild_config(int(guild_id), refresh=True)
        except TypeError:
            cfg = await get_guild_config(int(guild_id))
        return _timer_cfg_bool(_timer_cfg_value(cfg, "verification_wait_timer_enabled", False), False)
    except Exception:
        return False


# Dedicated operational join/leave lifecycle log keys (the router guard's
# JOIN_LEAVE_KEYS family, minus the welcome/exit *card* keys, which point at
# the public card channel and say nothing about the staff lifecycle log).
_LIFECYCLE_JOIN_LOG_KEYS = (
    "join_leave_log_channel_id",
    "join_leave_channel_id",
    "member_join_leave_log_channel_id",
    "member_lifecycle_log_channel_id",
    "join_log_channel_id",
    "joinlog_channel_id",
    "joinleave_channel_id",
    "leave_log_channel_id",
)


async def _lifecycle_join_log_configured(guild_id: int) -> bool:
    """True when the guild runs the operational join/leave lifecycle log.

    When that log exists it is the single staff home for routine join
    records, so the join handler can skip its duplicate modlog join post.
    """
    if get_guild_config is None:
        return False
    try:
        try:
            cfg = await get_guild_config(int(guild_id), refresh=True)
        except TypeError:
            cfg = await get_guild_config(int(guild_id))
        for key in _LIFECYCLE_JOIN_LOG_KEYS:
            raw = _timer_cfg_value(cfg, key, None)
            if raw is None:
                continue
            try:
                text = str(raw).strip().strip("<#@!&>")
                if text and int(text) > 0:
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False


def _should_post_join_to_modlog(
    *,
    review_alert: bool,
    lifecycle_log_configured: bool,
) -> bool:
    """Decide whether a join also earns a modlog post.

    A routine join belongs only in the lifecycle join/leave log when the
    guild runs one — posting it to the mod log as well is a duplicate
    staff record. Security-review joins (alt/spam/profile alerts) still
    post to the mod log: the lifecycle record carries no risk assessment
    and no staff review controls, so the alert is a separate event, not
    a duplicate. Guilds without a lifecycle log keep the old behavior.
    """
    return bool(review_alert) or not lifecycle_log_configured


def _should_post_leave_to_modlog(
    *,
    lifecycle_log_configured: bool,
) -> bool:
    """Decide whether a leave also earns a modlog post.

    When the guild runs the lifecycle join/leave log, that log is the
    single staff home for leave records: the lifecycle leave post now
    carries the exit classification, roles at exit, and stored member
    context that used to live only in the modlog leave embed, so the
    modlog post would be a duplicate record of the same event. Kick and
    ban removals never reach this decision — they keep their dedicated
    modlog records. Guilds without a lifecycle log keep the old behavior.
    """
    return not lifecycle_log_configured


def _timer_cancel_result(cancelled: bool) -> str:
    return "cancelled" if cancelled else "no_active_timer"


async def _sync_verification_wait_timer_for_member(
    member: discord.Member,
    *,
    source: str,
) -> None:
    try:
        if getattr(member, "bot", False):
            return

        gid = int(member.guild.id)
        uid = int(member.id)
        enabled = await _verification_wait_timer_enabled_for_guild(gid)

        if not enabled:
            try:
                cancelled = await cancel_verification_wait_timers_for_member(gid, uid)
                if cancelled:
                    print(
                        f"🛑 [VERIFY-TIMER] disabled_cleanup "
                        f"guild={gid} member={uid} result={_timer_cancel_result(cancelled)} "
                        f"reason=timer_disabled source={source}"
                    )
            except Exception as e:
                print(
                    f"⚠️ [VERIFY-TIMER] disabled cleanup failed "
                    f"guild={gid} member={uid} source={source} error={repr(e)}"
                )
            return

        if _member_has_any_safe_access_role(member, include_unverified=False):
            try:
                cancelled = await cancel_verification_wait_timers_for_member(gid, uid)
                print(
                    f"🛑 [VERIFY-TIMER] cancel "
                    f"guild={gid} member={uid} result={_timer_cancel_result(cancelled)} "
                    f"reason=safe_access_role source={source}"
                )
            except Exception as e:
                print(
                    f"⚠️ [VERIFY-TIMER] cancel failed "
                    f"guild={gid} member={uid} reason=safe_access_role source={source} error={repr(e)}"
                )
            return

        if _member_is_pending_verification(member):
            try:
                fallback_channel = await _resolve_unverified_chat_channel(member.guild)
                started = await start_join_grace_then_kick_timer_for_member(
                    member,
                    source_channel=fallback_channel,
                )
                print(
                    f"⏳ [VERIFY-TIMER] start "
                    f"guild={gid} member={uid} result={'started' if started else 'not_started'} "
                    f"reason=pending_verification channel={getattr(fallback_channel, 'id', None)} source={source}"
                )
            except Exception as e:
                print(
                    f"⚠️ [VERIFY-TIMER] start failed "
                    f"guild={gid} member={uid} reason=pending_verification source={source} error={repr(e)}"
                )
            return

        try:
            cancelled = await cancel_verification_wait_timers_for_member(gid, uid)
            print(
                f"🛑 [VERIFY-TIMER] cleanup "
                f"guild={gid} member={uid} result={_timer_cancel_result(cancelled)} "
                f"reason=no_longer_pending source={source}"
            )
        except Exception as e:
            print(
                f"⚠️ [VERIFY-TIMER] cleanup failed "
                f"guild={gid} member={uid} reason=no_longer_pending source={source} error={repr(e)}"
            )
    except Exception as e:
        print(
            f"⚠️ _sync_verification_wait_timer_for_member error "
            f"member={getattr(member, 'id', 'unknown')} source={source} error={repr(e)}"
        )


async def _ensure_member_verification_safe_state(
    member: discord.Member,
    *,
    source: str,
    risk_profile: Optional[Dict[str, Any]] = None,
    fail_closed: bool = True,
) -> bool:
    try:
        live_member = await _refetch_live_member(member.guild, int(member.id)) or member

        if getattr(live_member, "bot", False):
            return True

        if _member_has_any_safe_access_role(live_member, include_unverified=False):
            try:
                await _new_sync_member_safe(
                    live_member,
                    in_guild=True,
                    risk_profile=risk_profile,
                )
            except Exception:
                pass

            await _sync_verification_wait_timer_for_member(
                live_member,
                source=f"{source}:already-safe",
            )
            return True

        if _member_is_pending_verification(live_member):
            try:
                await _new_sync_member_safe(
                    live_member,
                    in_guild=True,
                    risk_profile=risk_profile,
                )
            except Exception:
                pass

            await _sync_verification_wait_timer_for_member(
                live_member,
                source=f"{source}:pending-verification",
            )
            return True

        ensured_unverified = False
        try:
            ensured_unverified = await _ensure_unverified_on_join(live_member)
        except Exception as e:
            print(
                f"⚠️ [VERIFY] _ensure_unverified_on_join failed "
                f"member={live_member.id} source={source} error={repr(e)}"
            )

        live_member = await _refetch_live_member(member.guild, int(member.id)) or live_member

        try:
            await _new_sync_member_safe(
                live_member,
                in_guild=True,
                risk_profile=risk_profile,
            )
        except Exception:
            pass

        if _member_has_any_safe_access_role(live_member, include_unverified=False):
            await _sync_verification_wait_timer_for_member(
                live_member,
                source=f"{source}:gained-safe-role",
            )
            return True

        if _member_is_pending_verification(live_member):
            await _sync_verification_wait_timer_for_member(
                live_member,
                source=f"{source}:confirmed-unverified",
            )
            return True

        if fail_closed:
            await _handle_join_verification_failure(
                live_member,
                (
                    f"{source}: member has no safe verification role state after recovery. "
                    f"ensured_unverified={ensured_unverified}"
                ),
            )

        return False
    except Exception as e:
        print(
            f"⚠️ _ensure_member_verification_safe_state error "
            f"member={getattr(member, 'id', 'unknown')} source={source} error={repr(e)}"
        )
        try:
            traceback.print_exc()
        except Exception:
            pass
        return False


async def _resolve_bot_member(guild: discord.Guild) -> Optional[discord.Member]:
    from .members_new.join_verification_service import resolve_bot_member

    bot_user_id = None
    try:
        bot_user_id = int(getattr(getattr(bot, "user", None), "id", 0) or 0) or None
    except Exception:
        bot_user_id = None
    return await resolve_bot_member(guild, bot_user_id=bot_user_id)


async def _verification_role_ids_for_guild(guild: discord.Guild) -> Dict[str, int]:
    from .members_new.join_verification_service import verification_role_ids_for_guild

    return await verification_role_ids_for_guild(guild)


async def _verification_config_ready_for_guild(guild: discord.Guild) -> Tuple[bool, str]:
    from .members_new.join_verification_service import verification_config_ready_for_guild

    return await verification_config_ready_for_guild(guild)


async def _handle_join_verification_failure(member: discord.Member, reason: str) -> None:
    from .members_new.join_removal_safety import handle_join_verification_failure

    await handle_join_verification_failure(member, reason)


async def _ensure_unverified_on_join(member: discord.Member) -> bool:
    from .members_new.join_verification_service import ensure_unverified_on_join

    bot_user_id = None
    try:
        bot_user_id = int(getattr(getattr(bot, "user", None), "id", 0) or 0) or None
    except Exception:
        bot_user_id = None
    return await ensure_unverified_on_join(member, bot_user_id=bot_user_id)


async def _resolve_unverified_chat_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    candidate_ids: List[int] = []

    for key in (
        "UNVERIFIED_CHAT_CHANNEL_ID",
        "UNVERIFIED_ONLY_CHAT_CHANNEL_ID",
        "VERIFY_WAIT_CHANNEL_ID",
        "VERIFY_HELP_CHANNEL_ID",
        "UNVERIFIED_CHANNEL_ID",
    ):
        try:
            raw = globals().get(key)
            cid = _as_int(raw, 0)
            if cid > 0 and cid not in candidate_ids:
                candidate_ids.append(cid)
        except Exception:
            pass

    for key in (
        "UNVERIFIED_CHAT_CHANNEL_ID",
        "UNVERIFIED_ONLY_CHAT_CHANNEL_ID",
        "VERIFY_WAIT_CHANNEL_ID",
        "VERIFY_HELP_CHANNEL_ID",
        "UNVERIFIED_CHANNEL_ID",
    ):
        try:
            raw = os.getenv(key, "")
            cid = _as_int(raw, 0)
            if cid > 0 and cid not in candidate_ids:
                candidate_ids.append(cid)
        except Exception:
            pass

    for cid in candidate_ids:
        try:
            ch = guild.get_channel(int(cid))
            if isinstance(ch, discord.TextChannel):
                return ch
        except Exception:
            pass

        try:
            fetched = await guild.fetch_channel(int(cid))
            if isinstance(fetched, discord.TextChannel):
                return fetched
        except Exception:
            pass

    exact_names = {
        "unverified-chat",
        "unverified",
        "verify-chat",
        "verification-chat",
    }

    fuzzy_terms = (
        "unverified",
        "verify",
        "verification",
    )

    try:
        for ch in list(guild.text_channels):
            name = str(getattr(ch, "name", "") or "").strip().lower()
            if name in exact_names:
                return ch
    except Exception:
        pass

    try:
        for ch in list(guild.text_channels):
            name = str(getattr(ch, "name", "") or "").strip().lower()
            if any(term in name for term in fuzzy_terms):
                return ch
    except Exception:
        pass

    return None


async def _join_verification_watchdog(guild_id: int, member_id: int) -> None:
    key = (int(guild_id), int(member_id))

    try:
        total_attempts = 5

        for attempt in range(1, total_attempts + 1):
            try:
                guild = bot.get_guild(int(guild_id))
                if guild is None:
                    await asyncio.sleep(2.0)
                    continue

                try:
                    member = guild.get_member(int(member_id))
                    if member is None:
                        member = await guild.fetch_member(int(member_id))
                except Exception:
                    member = None

                if member is None:
                    print(
                        f"⚠️ [VERIFY-WATCHDOG] Member not found yet "
                        f"guild={guild_id} member={member_id} attempt={attempt}"
                    )
                    await asyncio.sleep(2.0)
                    continue

                if getattr(member, "bot", False):
                    return

                lock = _get_member_processing_lock(guild_id, member_id)
                async with lock:
                    ok = await _ensure_member_verification_safe_state(
                        member,
                        source=f"watchdog-attempt-{attempt}",
                        fail_closed=False,
                    )
                    if ok:
                        return

                await asyncio.sleep(3.0)

            except Exception as e:
                print(
                    f"⚠️ [VERIFY-WATCHDOG] loop error guild={guild_id} member={member_id} "
                    f"attempt={attempt} error={repr(e)}"
                )
                try:
                    traceback.print_exc()
                except Exception:
                    pass
                await asyncio.sleep(2.0)

        try:
            guild = bot.get_guild(int(guild_id))
            if guild is not None:
                member = guild.get_member(int(member_id))
                if member is None:
                    try:
                        member = await guild.fetch_member(int(member_id))
                    except Exception:
                        member = None

                if (
                    member is not None
                    and not getattr(member, "bot", False)
                    and not _member_has_any_safe_access_role(member, include_unverified=True)
                ):
                    await _handle_join_verification_failure(
                        member,
                        "Join verification watchdog exhausted retries and member still has no safe verification role.",
                    )
        except Exception as e:
            print(
                f"⚠️ [VERIFY-WATCHDOG] final fail-closed action failed "
                f"guild={guild_id} member={member_id} error={repr(e)}"
            )

    finally:
        try:
            _JOIN_VERIFY_TASKS.pop(key, None)
        except Exception:
            pass


def _schedule_join_verification_watchdog(member: discord.Member) -> None:
    try:
        key = (int(member.guild.id), int(member.id))
        if key in _JOIN_VERIFY_TASKS:
            existing = _JOIN_VERIFY_TASKS[key]
            if not existing.done():
                return

        task = asyncio.create_task(_join_verification_watchdog(member.guild.id, member.id))
        _JOIN_VERIFY_TASKS[key] = task
    except Exception as e:
        print(f"⚠️ [VERIFY-WATCHDOG] failed to schedule task for member={getattr(member, 'id', 'unknown')}: {e}")


# ============================================================
# MEMBER LOGS / RAID DETECTION / ALT CLUSTERING
# ============================================================

@bot.event
async def on_member_join(member: discord.Member):
    try:
        guild = member.guild
        gid = int(guild.id)
        # Live member changes invalidate cached *stored* evidence. This is
        # cheap, non-I/O, and never replaces the Discord REST status lookup.
        invalidate_member_intelligence(gid, int(member.id))

        _ensure_gid_join_deque(JOIN_TIMES, gid)
        _ensure_gid_dict(RAID_RECENT_JOINERS, gid)

        lock = _get_member_processing_lock(gid, int(member.id))
        async with lock:
            try:
                RUNTIME_STATS["member_joins"] += 1
            except Exception:
                pass

            if not getattr(member, "bot", False):
                JOIN_TIMES[gid].append(now_utc())
                RAID_RECENT_JOINERS[gid][int(member.id)] = now_utc()

            join_context: Dict[str, Any] = {}
            try:
                if not getattr(member, "bot", False):
                    join_context = await _detect_join_entry_context(member)
            except Exception as exc:
                print(
                    f"⚠️ Failed detecting join invite context for {member.id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                join_context = {}

            try:
                risk_profile = await assess_member_join_risk(
                    member,
                    join_context=join_context,
                    record=not bool(getattr(member, "bot", False)),
                )
            except Exception as exc:
                print(
                    f"⚠️ Failed assessing member risk for {member.id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                risk_profile = {
                    "score": 0,
                    "risk_score": 0,
                    "level": "low",
                    "risk_level": "low",
                    "evidence_tier": "clear",
                    "alt_evidence_tier": "clear",
                    "spam_risk_score": 0,
                    "spam_risk_level": "low",
                    "review_verdict": "REVIEW UNAVAILABLE",
                    "reasons": [],
                    "risk_reasons": [],
                    "suspicion_flags": [],
                    "is_bot_account": bool(getattr(member, "bot", False)),
                }

            if not getattr(member, "bot", False):
                triggered, message = await _maybe_trigger_raid(guild)
                if triggered:
                    await _post_raidlog(guild, message)

                strip_message = await _mass_role_strip_if_needed(
                    member,
                    risk_profile,
                )
                if strip_message:
                    await _post_raidlog(guild, strip_message)

                # Acting raid mode (deepening Slice 8): a RaidGuard
                # alert starts raid mode only when the guild enabled
                # it, and while raid mode runs, too-new accounts are
                # kicked on join. Alert-only behaviour is unchanged
                # when the switch is off.
                try:
                    from .security_depth_runtime import (
                        enforce_raid_join,
                        maybe_activate_raid_mode,
                    )

                    if triggered:
                        await maybe_activate_raid_mode(guild)
                    raid_action = await enforce_raid_join(member)
                    if raid_action:
                        await _post_raidlog(guild, raid_action)
                        return
                except Exception as exc:
                    print(f"⚠️ raid mode enforcement failed for {member.id}: {type(exc).__name__}")

                # Join gate (remainders R3): optional enforcement on
                # the risk score computed above — off by default, so
                # nothing changes until a guild picks flag/kick/ban
                # and a threshold in the Protection Center.
                try:
                    from .join_gate_runtime import enforce_join_gate

                    gate_message, member_gone = await enforce_join_gate(member, risk_profile)
                    if gate_message:
                        await _post_raidlog(guild, gate_message)
                    if member_gone:
                        return
                except Exception as exc:
                    print(f"⚠️ join gate enforcement failed for {member.id}: {type(exc).__name__}")

            age_days = int(risk_profile.get("account_age_days") or 0)
            source_text = _join_context_modlog_value(join_context)
            alt_tier = str(
                risk_profile.get("alt_evidence_tier")
                or risk_profile.get("evidence_tier")
                or "clear"
            ).lower()
            alt_score = int(risk_profile.get("alt_risk_score") or 0)
            spam_score = int(risk_profile.get("spam_risk_score") or 0)
            profile_score = int(risk_profile.get("profile_risk_score") or 0)
            context_score = int(
                risk_profile.get("context_risk_score")
                or profile_score
                or 0
            )
            verdict = str(
                risk_profile.get("review_verdict")
                or "LOW CONCERN"
            )
            recommended_action = str(
                risk_profile.get("recommended_action")
                or "Continue normal verification and behavior monitoring."
            )

            high_alert = (
                alt_tier in {"confirmed_duplicate", "strongly_linked"}
                or spam_score >= 70
            )
            review_alert = (
                high_alert
                or alt_tier == "suspicious"
                or spam_score >= 35
                or profile_score >= 35
            )
            title = (
                "🚨 Member Security Alert"
                if high_alert
                else "🟡 New Member Review"
                if review_alert
                else "👋 Member Joined"
            )
            color = (
                discord.Color.red()
                if high_alert
                else discord.Color.orange()
                if review_alert
                else discord.Color.green()
            )

            embed = discord.Embed(
                title=title,
                description=f"**{verdict}**",
                color=color,
                timestamp=now_utc(),
            )
            embed.add_field(
                name="Member",
                value=f"{member.mention}\n`{member}` • `{member.id}`",
                inline=False,
            )

            alt_labels = {
                "clear": "No linked-account evidence",
                "suspicious": "Possible correlated-account pattern",
                "strongly_linked": "Strong linked-account evidence",
                "confirmed_duplicate": "Confirmed duplicate identity",
                "excluded_bot": "Excluded from human alt scoring",
            }
            alt_label = alt_labels.get(alt_tier, "No linked-account evidence")
            if alt_tier == "suspicious" and int(
                risk_profile.get("strong_name_match_count") or 0
            ) > 0:
                alt_label = "Possible alt — similar name to an existing member"
            if alt_score > 0 and alt_tier not in {"clear", "excluded_bot"}:
                alt_label += f" ({alt_score}/100)"
            spam_label = (
                f"Detected ({spam_score}/100)"
                if spam_score >= 35
                else "No SpamGuard incident evidence"
            )
            profile_label = (
                f"Low-confidence profile review ({profile_score}/100)"
                if profile_score >= 35
                else "New account — normal verification context"
                if age_days <= 7
                else "Minor profile context only"
                if context_score > 0
                else "No notable profile pattern"
            )

            embed.add_field(
                name="Assessment",
                value=(
                    f"**Alt identity:** {alt_label}\n"
                    f"**Spam behavior:** {spam_label}\n"
                    f"**Profile context:** {profile_label}\n"
                    f"**Action:** {recommended_action}"
                )[:1024],
                inline=False,
            )

            account_lines = [
                f"**Account age:** `{age_days} day(s)`",
                f"**Joined:** {discord.utils.format_dt(member.joined_at or now_utc(), style='F')}",
            ]
            embed.add_field(
                name="Account",
                value="\n".join(account_lines)[:1024],
                inline=False,
            )

            if source_text:
                embed.add_field(
                    name="Entry Details",
                    value=source_text[:1024],
                    inline=False,
                )

            reasons = list(
                risk_profile.get("reasons")
                or risk_profile.get("risk_reasons")
                or []
            )
            if reasons:
                evidence_name = (
                    "Evidence"
                    if alt_tier != "clear" or spam_score >= 35
                    else "Context — Not Identity Proof"
                )
                embed.add_field(
                    name=evidence_name,
                    value="\n".join(
                        f"• {str(reason)[:220]}"
                        for reason in reasons[:3]
                    )[:1024],
                    inline=False,
                )

            try:
                embed.set_thumbnail(url=member.display_avatar.url)
                embed.set_author(
                    name=str(member),
                    icon_url=member.display_avatar.url,
                )
            except Exception:
                pass

            review_view = None
            try:
                from .member_review_feedback import (
                    feedback_display_value,
                    get_latest_member_review_feedback,
                    get_latest_source_review_feedback,
                    source_key_from_join_context,
                )
                from .member_review_ui import build_member_review_view

                source_key = source_key_from_join_context(join_context)
                latest_feedback = await asyncio.to_thread(
                    get_latest_member_review_feedback,
                    guild_id=str(gid),
                    user_id=str(member.id),
                )
                previous_value = feedback_display_value(latest_feedback)
                if previous_value:
                    embed.add_field(
                        name="Previous Staff Verdict",
                        value=previous_value[:1024],
                        inline=False,
                    )

                if source_key:
                    latest_source = await asyncio.to_thread(
                        get_latest_source_review_feedback,
                        guild_id=str(gid),
                        source_key=source_key,
                    )
                    source_value = feedback_display_value(latest_source)
                    if source_value:
                        embed.add_field(
                            name="Previous Source Verdict",
                            value=(
                                f"Source: `{source_key}`\n{source_value}"
                            )[:1024],
                            inline=False,
                        )

                review_view = build_member_review_view(
                    guild_id=gid,
                    target_user_id=int(member.id),
                    target_is_bot=bool(getattr(member, "bot", False)),
                    source_key=source_key,
                    evidence_snapshot={
                        "invite_context": dict(join_context or {}),
                        "risk_dimensions": dict(
                            risk_profile.get("risk_dimensions") or {}
                        ),
                        "review_verdict": str(
                            risk_profile.get("review_verdict") or ""
                        ),
                    },
                )
            except Exception as exc:
                print(
                    f"⚠️ Staff review controls unavailable for {member.id}: "
                    f"{type(exc).__name__}: {exc}"
                )

            if _should_post_join_to_modlog(
                review_alert=review_alert,
                lifecycle_log_configured=await _lifecycle_join_log_configured(gid),
            ):
                await _post_modlog(
                    guild,
                    embed,
                    view=review_view,
                    event_key=f"member_join:{member.id}",
                    dedupe_window_seconds=20,
                )
            else:
                print(
                    f"ℹ️ Skipped duplicate modlog join post for "
                    f"member={member.id} guild={gid}: the lifecycle "
                    "join/leave log is the single staff home for routine "
                    "join records"
                )

            try:
                await _new_sync_member_safe(
                    member,
                    in_guild=True,
                    risk_profile=risk_profile,
                )
            except Exception:
                pass

            try:
                if not getattr(member, "bot", False):
                    await _persist_member_join_context(
                        member,
                        risk_profile=risk_profile,
                        context=join_context,
                    )
            except Exception as exc:
                print(
                    f"⚠️ Failed persisting join entry context for {member.id}: "
                    f"{type(exc).__name__}: {exc}"
                )

            safe_state_ok = await _ensure_member_verification_safe_state(
                member,
                source="on_member_join",
                risk_profile=risk_profile,
                fail_closed=True,
            )
            if not safe_state_ok:
                return

            if not getattr(member, "bot", False):
                try:
                    _schedule_join_verification_watchdog(member)
                except Exception as exc:
                    print(
                        f"⚠️ Failed to schedule join verification watchdog "
                        f"for {member.id}: {type(exc).__name__}: {exc}"
                    )

            # Reuse the current join-risk evidence: no separate broad scan and
            # no outside-server data. Only an actual Discord ban confirms ban status.
            try:
                from .member_connection_intelligence import verified_ban_connections

                from .member_connection_controls import auto_review_enabled
                should_review = await auto_review_enabled(guild.id, "review")
                banned_links = (await verified_ban_connections(guild, join_context, risk_profile)
                                if should_review and not getattr(member, "bot", False) else [])
                if banned_links:
                    linked_ids = ", ".join(f"`{x['user_id']}`" for x in banned_links[:5])
                    notice = discord.Embed(
                        title="🔗 Connection Intelligence • Banned-account link",
                        description=(
                            f"Account `{member.id}` has a stored relationship to a banned account.\n"
                            f"Related banned account(s): {linked_ids}\n"
                            "This is a staff review lead, **not** proof of ban evasion or a leak."
                        ),
                        color=discord.Color.orange(),
                    )
                    from .member_connection_controls import post_private_connection_alert
                    await post_private_connection_alert(
                        guild, notice, event_key=f"ban_connection_join:{member.id}",
                    )
            except Exception as exc:
                print(f"⚠️ ban connection join check failed: {type(exc).__name__}")

        try:
            from .community_prison import handle_member_join

            await handle_member_join(member)
        except Exception as exc:
            print("⚠️ prison rejoin check failed:", repr(exc))

    except Exception as exc:
        print("⚠️ on_member_join error:", exc)
        try:
            traceback.print_exc()
        except Exception:
            pass


@bot.event
async def on_member_remove(member: discord.Member):
    try:
        guild = member.guild
        gid = int(guild.id)
        # Live member changes invalidate cached *stored* evidence. This is
        # cheap, non-I/O, and never replaces the Discord REST status lookup.
        invalidate_member_intelligence(gid, int(member.id))
        from .members_new.join_context_service import forget_recent_join_context
        forget_recent_join_context(gid, int(member.id))

        try:
            _ensure_gid_dict(RAID_RECENT_JOINERS, gid)
            RAID_RECENT_JOINERS[gid].pop(int(member.id), None)
        except Exception:
            pass

        try:
            key = (gid, int(member.id))
            task = _JOIN_VERIFY_TASKS.pop(key, None)
            if task and not task.done():
                task.cancel()
        except Exception:
            pass

        try:
            await cancel_verification_wait_timers_for_member(gid, int(member.id))
        except Exception as e:
            print(f"⚠️ Failed cancelling verification wait timers for departed member {member.id}: {repr(e)}")

        kick_logged = False
        try:
            kick_logged = await maybe_log_recent_kick(guild, member)
        except Exception:
            kick_logged = False

        if kick_logged:
            try:
                RUNTIME_STATS["member_kicks_detected"] += 1
            except Exception:
                pass

            try:
                await _new_mark_member_left_safe(member)
            except Exception:
                pass

            try:
                await _auto_close_verification_ticket_for_departed_member(
                    member,
                    leave_reason="AUTO CLOSED: user was kicked during verification",
                )
            except Exception:
                pass
            return

        suppress_leave_for_ban = False
        try:
            entry = await _audit_find_recent_ban(guild, int(member.id))
            suppress_leave_for_ban = bool(entry)
        except Exception:
            suppress_leave_for_ban = False

        if not suppress_leave_for_ban:
            try:
                await asyncio.sleep(1.5)
            except Exception:
                pass

            try:
                entry = await _audit_find_recent_ban(guild, int(member.id))
                suppress_leave_for_ban = bool(entry)
            except Exception:
                suppress_leave_for_ban = False

        if suppress_leave_for_ban:
            try:
                await _new_mark_member_left_safe(member)
            except Exception:
                pass

            print(
                f"ℹ️ Suppressed generic leave log for member={member.id} "
                f"because a recent ban audit entry exists; on_member_ban will handle logging."
            )
            return

        try:
            RUNTIME_STATS["member_leaves_detected"] += 1
        except Exception:
            pass

        # Public/operational leave routing is owned by the canonical lifecycle
        # router. This is the separate staff Modlog record. Restore the detailed
        # member context here without adding another on_member_remove owner.
        # When the guild runs the lifecycle log, its leave post carries the
        # same detail fields, so it is the single staff home for the leave.
        if _should_post_leave_to_modlog(
            lifecycle_log_configured=await _lifecycle_join_log_configured(gid),
        ):
            embed = await build_member_leave_embed(guild, member)
            await _post_modlog(
                guild,
                embed,
                view=None,
                event_key=f"member_leave:{member.id}",
                dedupe_window_seconds=20,
            )
        else:
            print(
                f"ℹ️ Skipped duplicate modlog leave post for "
                f"member={member.id} guild={gid}: the lifecycle "
                "join/leave log is the single staff home for leave records"
            )

        try:
            await _new_mark_member_left_safe(member)
        except Exception:
            pass

        try:
            await _auto_close_verification_ticket_for_departed_member(
                member,
                leave_reason="AUTO CLOSED: user left during verification",
            )
        except Exception:
            pass

    except Exception as e:
        print("⚠️ on_member_remove error:", e)
        try:
            traceback.print_exc()
        except Exception:
            pass


@bot.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    try:
        invalidate_member_intelligence(int(guild.id), int(user.id))
        try:
            RUNTIME_STATS["member_bans_detected"] += 1
        except Exception:
            pass

        logged = False
        try:
            logged = await maybe_log_recent_ban(guild, user)
        except Exception:
            logged = False

        if not logged:
            entry = await _audit_find_recent_ban(guild, int(user.id))
            mod = entry.user if entry else None
            reason = getattr(entry, "reason", None) if entry else None

            embed = discord.Embed(title="🔨 Ban Event", color=discord.Color.red())
            embed.add_field(name="User", value=f"<@{user.id}> (`{user}` | `{user.id}`)", inline=False)
            embed.add_field(
                name="By",
                value=f"{mod.mention if mod else 'Unknown'} (`{getattr(mod,'id',0)}`)",
                inline=False,
            )
            embed.add_field(name="Reason", value=f"`{reason or '—'}`", inline=False)
            await _post_modlog(guild, embed)

        try:
            member_like = guild.get_member(int(user.id))
            if member_like is None:
                try:
                    member_like = await guild.fetch_member(int(user.id))
                except Exception:
                    member_like = None

            if isinstance(member_like, discord.Member):
                try:
                    await _new_mark_member_left_safe(member_like)
                except Exception:
                    pass

                try:
                    await _auto_close_verification_ticket_for_departed_member(
                        member_like,
                        leave_reason="AUTO CLOSED: user was banned during verification",
                    )
                except Exception:
                    pass
        except Exception as e:
            print(f"⚠️ on_member_ban post-ban cleanup error for user={getattr(user, 'id', 'unknown')}: {repr(e)}")

        # A ban triggers a bounded, staff-only review of existing relationships.
        # It never takes action against the associated accounts.
        try:
            from .member_connection_intelligence import analyze_member_connections

            from .member_connection_controls import auto_review_enabled
            if await auto_review_enabled(guild.id, "monitor"):
                connection_report = await analyze_member_connections(guild.id, user.id)
                matches = connection_report.get("matches") or []
            else:
                connection_report, matches = {}, []
            if matches:
                lines = [
                    f"• `{row['user_id']}`: {row['category']}"
                    for row in matches[:5]
                ]
                notice = discord.Embed(
                    title="🔗 Connection Intelligence • Ban review",
                    description=(
                        f"Banned account: `{user.id}`\n"
                        + "\n".join(lines)
                        + "\nThese records identify possible relationships, **not** leaks or guilt. "
                        "Use /dank members → Intelligence → Recent Bans to review evidence."
                    )[:4000],
                    color=discord.Color.orange(),
                )
                if connection_report.get("coverage") != "available":
                    notice.set_footer(text="Evidence incomplete; some storage reads failed.")
                from .member_connection_controls import post_private_connection_alert
                await post_private_connection_alert(
                    guild, notice, event_key=f"ban_connections:{user.id}",
                )
        except Exception as exc:
            print(f"⚠️ ban connection review unavailable: {type(exc).__name__}")

    except Exception as e:
        print("⚠️ on_member_ban error:", repr(e))
        try:
            traceback.print_exc()
        except Exception:
            pass


@bot.event
async def on_member_unban(guild: discord.Guild, user: discord.User):
    # Recording only: unbans accrue into staff_action_logs so the
    # moderation history stays complete. No modlog post is added —
    # display behaviour is unchanged. Fail-soft by construction.
    try:
        await record_recent_unban(guild, user)
    except Exception as e:
        print("⚠️ on_member_unban error:", repr(e))


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    try:
        guild = after.guild
        gid = int(guild.id)
        # Live member changes invalidate cached *stored* evidence. This is
        # cheap, non-I/O, and never replaces the Discord REST status lookup.
        invalidate_member_intelligence(gid, int(after.id))

        b_roles = set([r.id for r in (before.roles or [])])
        a_roles = set([r.id for r in (after.roles or [])])

        removed_unverified = False
        if b_roles != a_roles:
            added_ids = (a_roles - b_roles)
            removed_ids = (b_roles - a_roles)

            try:
                from .members_new.role_update_reconciliation_service import reconcile_member_role_update

                role_result = await reconcile_member_role_update(
                    before,
                    after,
                    now_utc=now_utc,
                    auto_uv_removal_ts=_AUTO_UV_REMOVAL_TS,
                    resolve_unverified_chat_channel=_resolve_unverified_chat_channel,
                    start_join_grace_timer=start_join_grace_then_kick_timer_for_member,
                )
                if role_result.suppress_further_processing:
                    try:
                        await _new_sync_member_safe(after, in_guild=True)
                    except Exception:
                        pass
                    return
                removed_unverified = bool(role_result.removed_unverified)
            except Exception as e:
                print(f"⚠️ role update reconciliation service error for member {getattr(after, 'id', 'unknown')}: {repr(e)}")

            try:
                strip_msg = await _mass_role_strip_if_needed(after)
                if strip_msg:
                    await _post_raidlog(guild, strip_msg)
            except Exception:
                pass

        try:
            logged = await maybe_log_member_update_diff(guild, before, after)
            if removed_unverified and not logged:
                embed = discord.Embed(title="🎭 Roles Updated", color=discord.Color.teal())
                embed.add_field(name="User", value=f"{after.mention} (`{after.id}`)", inline=False)
                embed.add_field(
                    name="Auto",
                    value="Removed **Unverified** because **Verified** was granted. (Option A)",
                    inline=False,
                )
                await _post_modlog(guild, embed)
        except Exception as e:
            print("⚠️ maybe_log_member_update_diff error:", repr(e))

        try:
            await _new_sync_member_safe(after, in_guild=True)
        except Exception:
            pass

        if b_roles != a_roles:
            try:
                if not getattr(after, "bot", False):
                    await _sync_verification_wait_timer_for_member(
                        after,
                        source="on_member_update",
                    )

                    if not _member_has_any_safe_access_role(after, include_unverified=True):
                        _schedule_join_verification_watchdog(after)
            except Exception as e:
                print(
                    f"⚠️ verification timer/watchdog sync failed on member update "
                    f"member={after.id} error={repr(e)}"
                )

    except Exception as e:
        print("⚠️ on_member_update error:", e)
        try:
            traceback.print_exc()
        except Exception:
            pass


@bot.event
async def on_invite_create(invite: discord.Invite):
    try:
        guild = getattr(invite, "guild", None)
        if guild is None:
            return
        await _refresh_guild_invite_cache(guild)
    except Exception as e:
        print(f"⚠️ on_invite_create cache refresh error: {repr(e)}")


@bot.event
async def on_invite_delete(invite: discord.Invite):
    try:
        guild = getattr(invite, "guild", None)
        if guild is None:
            return
        await _refresh_guild_invite_cache(guild)
    except Exception as e:
        print(f"⚠️ on_invite_delete cache refresh error: {repr(e)}")


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    try:
        if getattr(member, "bot", False):
            return

        try:
            await maybe_log_voice_state_update(member.guild, member, before, after)
        except Exception as e:
            print("⚠️ maybe_log_voice_state_update error:", repr(e))

        try:
            from .community_prison import enforce_voice_state

            await enforce_voice_state(member, before, after)
        except Exception as e:
            print("⚠️ prison voice enforcement error:", repr(e))

        try:
            await _new_sync_member_safe(member, in_guild=True)
        except Exception as e:
            print("⚠️ voice sync to supabase failed:", repr(e))

        try:
            from .community_voice_caption_runtime import (
                ensure_community_voice_caption_manager,
            )

            caption_manager = ensure_community_voice_caption_manager(bot)
            await caption_manager.handle_voice_state_update(
                member,
                before,
                after,
            )
        except Exception as e:
            print(
                "⚠️ Live Captions remembered voice preference sync failed:",
                repr(e),
            )

        try:
            changed_ids = {
                _as_int(getattr(getattr(before, "channel", None), "id", 0), 0),
                _as_int(getattr(getattr(after, "channel", None), "id", 0), 0),
            }
            changed_ids.discard(0)
            if changed_ids:
                await _maybe_finish_vc_sessions_after_voice_change(member.guild, changed_ids)
        except Exception as e:
            print("⚠️ VC session voice cleanup failed:", repr(e))

    except Exception as e:
        print("⚠️ on_voice_state_update error:", e)
        try:
            traceback.print_exc()
        except Exception:
            pass


# ============================================================
# Startup wiring
# ============================================================

async def _run_startup_once_flags() -> None:
    try:
        if not getattr(bot, "_stale_verification_reconcile_started", False):  # type: ignore[attr-defined]
            try:
                bot._stale_verification_reconcile_started = True  # type: ignore[attr-defined]
            except Exception:
                pass

            if not _startup_task_running("_stale_verification_reconcile_task"):
                async def _run_stale_verification_reconcile():
                    try:
                        await _reconcile_stale_open_verification_tickets()
                    except Exception as e:
                        print("⚠️ stale verification reconciliation error:", e)
                        try:
                            traceback.print_exc()
                        except Exception:
                            pass

                _assign_startup_task("_stale_verification_reconcile_task", _run_stale_verification_reconcile())

        # Opt-in read-only candidate REST connectivity probe. Never replace
        # get_supabase() or route any guild mutations to the candidate.
        try:
            from .candidate_supabase_shadow_probe import (
                enabled as candidate_shadow_enabled,
                run_shadow_probe_at_startup,
            )
            if candidate_shadow_enabled() and not getattr(
                bot, "_candidate_shadow_rest_probe_started", False
            ):
                bot._candidate_shadow_rest_probe_started = True
                if not _startup_task_running("_candidate_shadow_rest_probe_task"):
                    _assign_startup_task(
                        "_candidate_shadow_rest_probe_task",
                        run_shadow_probe_at_startup(),
                    )
        except Exception:
            print("DANK_CANDIDATE_REST_SHADOW_PROBE_FAILED: startup_guard_failed")

        try:
            started = await ensure_channel_cleanup_worker_started()
            print(f"🧹 Channel cleanup worker status: started={started}")
        except Exception as e:
            print(f"⚠️ Failed starting channel cleanup worker: {repr(e)}")
    except Exception:
        pass


@bot.event
async def on_ready():
    try:
        if not _startup_task_running("_vc_sweeper_task"):
            try:
                task = asyncio.create_task(vc_sweeper_loop(bot))
                try:
                    bot._vc_sweeper_task = task  # type: ignore[attr-defined]
                except Exception:
                    pass
            except Exception:
                pass

        await _run_startup_once_flags()
    except Exception as e:
        print("⚠️ on_ready error:", repr(e))
        try:
            traceback.print_exc()
        except Exception:
            pass
