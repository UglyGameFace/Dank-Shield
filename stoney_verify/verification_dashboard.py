from __future__ import annotations

"""Verification snapshot + settings apply + staff decisions for the
dashboard (revamp Slice 6).

The verification page used to be the audit's clearest "looks like
settings, isn't" surface: counts and results were readable from the
dashboard's Supabase, but EVERY piece of configuration lived in the
Discord setup panels. This module is the bot-side half of closing
that gap, following the same queue pattern as Slices 2–5:

- ``build_verification_snapshot`` returns the guild's REAL
  verification configuration, derived through the bot's own policy
  modules (``setup_service_state`` for the service switches,
  ``verification_modes`` for the effective mode + the ID-verify
  allowlist, ``join_gate_service`` for the join gate), the pending
  staff-review queue (submitted, undecided verification tokens), and
  this month's decision / provider counts.
- ``apply_verification_settings`` writes only fields the bot truly
  reads, through the bot's own write paths: mode switches go through
  ``save_custom_service_state`` (the setup picker's own saver, so the
  full normalized key set stays consistent), role / channel /
  unverified-handling keys go through the one guild-config writer
  with an explicit-override write mode, and the join gate goes
  through its service parser. Every write is then RE-READ and every
  patched field compared — the dashboard may say "saved" only when
  this returns ``status: ok``.
- ``decide_verification`` runs a staff approve / deny from the
  dashboard through the EXACT service functions the Discord staff
  panel calls (``verification_new.service.approve_verification`` /
  ``deny_verification``), with the acting staff member resolved from
  the command's requester. The token is resolved bot-side from the
  token store and never leaves the bot; the decision is verified by
  re-reading the token afterwards.

Privacy (owner's standing rule, not negotiable): verification stores
pass/fail + provider + date + session ref ONLY. Nothing in this
module reads, returns, or writes document data or personal details
beyond what the bot itself already stores — queue rows carry member
id + display name, provider, result, and dates, exactly like the
member-events the bot already records.

Two mockup fields are deliberately NOT editors, because the bot has
no such per-guild settings: the age gate is the provider flow's
fixed over-21 unlock rule (``provider_result_should_unlock``), and
provider routing (Didit first, Shufti overflow) is chosen on the
verify site, not in bot config. Both travel with the snapshot as
labelled, locked information instead of fake controls.
"""

import asyncio
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from .guild_config import get_guild_config, upsert_guild_config
from .services import join_gate_service
from .setup_engine import verification_modes
from .setup_service_state import (
    save_custom_service_state,
    service_state_from_config,
)

# Flat guild-config keys a dashboard patch may set (snowflake ids,
# stored as strings like every other config id). ``None`` clears.
ROLE_KEYS = ("verified_role_id", "unverified_role_id", "resident_role_id")
CHANNEL_KEYS = (
    "verify_channel_id",
    "vc_verify_channel_id",
    "vc_verify_queue_channel_id",
)
# The voice-verify session channel must be a voice channel; the other
# two are text channels.
VOICE_CHANNEL_KEYS = ("vc_verify_channel_id",)

MODE_KEYS = ("simple_verify", "voice_verify", "id_verify")

EDITABLE_KEYS = frozenset(
    MODE_KEYS
    + ROLE_KEYS
    + CHANNEL_KEYS
    + (
        "verify_kick_hours",
        "verification_wait_timer_enabled",
        "join_gate_mode",
        "join_gate_threshold",
    )
)

KICK_HOURS_MIN = 1
KICK_HOURS_MAX = 720
QUEUE_LIMIT_MAX = 25

# The provider flow unlocks ONLY on an approved result whose
# over-21 flag is true (verification_new/provider_result.py). That
# rule is code, not a per-guild setting, so the age gate is reported
# as fixed information.
AGE_GATE_MINIMUM = 21


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(str(value).strip())
    except Exception:
        return int(default)


def _safe_str(value: Any, default: str = "") -> str:
    try:
        text = str(value or "").strip()
        return text if text else str(default or "")
    except Exception:
        return str(default or "")


def _id_or_none(value: Any) -> Optional[int]:
    number = _safe_int(value, 0)
    return number if number > 0 else None


def _role_block(guild: Any, role_id: Optional[int]) -> dict[str, Any]:
    if not role_id:
        return {"id": None, "name": None}
    role = guild.get_role(int(role_id)) if hasattr(guild, "get_role") else None
    return {
        "id": str(role_id),
        "name": (str(getattr(role, "name", "") or "").strip() or None) if role is not None else None,
    }


def _channel_block(guild: Any, channel_id: Optional[int]) -> dict[str, Any]:
    if not channel_id:
        return {"id": None, "name": None}
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    return {
        "id": str(channel_id),
        "name": (str(getattr(channel, "name", "") or "").strip() or None) if channel is not None else None,
    }


def _config_block(guild: Any, config: Mapping[str, Any]) -> dict[str, Any]:
    """The verification config exactly as the bot's own policy reads it."""
    state = service_state_from_config(config)
    gate = join_gate_service.settings_from_config(config)
    kick_hours = _safe_int(config.get("verify_kick_hours"), 24)
    if kick_hours <= 0:
        kick_hours = 24
    return {
        "modes": {
            "simple_verify": bool(state.simple_verify),
            "voice_verify": bool(state.voice_verify),
            "id_verify": bool(state.id_verify),
            "effective_mode": verification_modes.effective_verification_mode(guild, config),
            "id_allowed": bool(verification_modes.id_verify_allowed_for_guild(guild, config)),
        },
        "roles": {
            "verified": _role_block(guild, _id_or_none(config.get("verified_role_id"))),
            "unverified": _role_block(guild, _id_or_none(config.get("unverified_role_id"))),
            "resident": _role_block(guild, _id_or_none(config.get("resident_role_id"))),
        },
        "channels": {
            "verify": _channel_block(guild, _id_or_none(config.get("verify_channel_id"))),
            "vc_verify": _channel_block(guild, _id_or_none(config.get("vc_verify_channel_id"))),
            "vc_queue": _channel_block(guild, _id_or_none(config.get("vc_verify_queue_channel_id"))),
        },
        "unverified_handling": {
            "wait_timer_enabled": config.get("verification_wait_timer_enabled") is True,
            "kick_hours": kick_hours,
        },
        "join_gate": join_gate_service.settings_payload(gate),
        # Locked facts, shown on the page as information — never editors.
        "age_gate": {"minimum_age": AGE_GATE_MINIMUM, "editable": False},
        "storage_rule": "pass_fail_provider_date_only",
        "provider_routing": {"editable": False, "primary": "didit", "overflow": "shufti"},
    }


# ---------------------------------------------------------------------------
# Pending staff-review queue + counts (verification_tokens / member_events)
# ---------------------------------------------------------------------------


def _month_start_iso(now: Optional[datetime] = None) -> str:
    current = now or datetime.now(timezone.utc)
    return current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def _pending_tokens_sync(guild_id: int, limit: int) -> Optional[list[dict[str, Any]]]:
    """Submitted, undecided, unexpired tokens for one guild.

    Returns None when the token store is unreachable (the snapshot
    then reports the queue as unavailable instead of empty).
    """
    from .globals import get_supabase
    from .store import token_is_expired

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("verification_tokens")
            .select(
                "token,guild_id,channel_id,requester_id,submitted,submitted_at,"
                "created_at,expires_at,decision"
            )
            .eq("guild_id", str(int(guild_id)))
            .eq("decision", "PENDING")
            .eq("submitted", True)
            .order("submitted_at", desc=False)
            .limit(max(1, min(int(limit or 10), QUEUE_LIMIT_MAX)))
            .execute()
        )
    except Exception:
        return None
    rows = getattr(res, "data", None) or []
    pending: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        info = dict(row)
        if token_is_expired(info):
            continue
        pending.append(info)
    return pending


def _decision_counts_sync(guild_id: int, month_start: str) -> Optional[dict[str, int]]:
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("verification_tokens")
            .select("decision,decided_at")
            .eq("guild_id", str(int(guild_id)))
            .gte("decided_at", month_start)
            .limit(1000)
            .execute()
        )
    except Exception:
        return None
    approved = 0
    denied = 0
    for row in getattr(res, "data", None) or []:
        if not isinstance(row, dict):
            continue
        decision = _safe_str(row.get("decision")).upper()
        if decision.startswith("APPROVED"):
            approved += 1
        elif decision.startswith("DENIED"):
            denied += 1
    return {"approved": approved, "denied": denied}


def _provider_month_sync(guild_id: int, month_start: str) -> Optional[dict[str, Any]]:
    """This month's provider results from member_events metadata.

    The metadata is the bot's own allowlist (provider / result /
    decided_at) — the same fields the dashboard already displays.
    """
    from .globals import get_supabase

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("member_events")
            .select("metadata,created_at")
            .eq("guild_id", str(int(guild_id)))
            .eq("event_type", "provider_verification_result")
            .gte("created_at", month_start)
            .limit(1000)
            .execute()
        )
    except Exception:
        return None
    passed = 0
    failed = 0
    by_provider = {"didit": 0, "shufti": 0}
    for row in getattr(res, "data", None) or []:
        if not isinstance(row, dict):
            continue
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        result = _safe_str(meta.get("result")).lower()
        if result == "approved":
            passed += 1
        elif result == "declined":
            failed += 1
        provider = _safe_str(meta.get("provider")).lower()
        if provider in by_provider:
            by_provider[provider] += 1
    return {"passed": passed, "failed": failed, "by_provider": by_provider}


async def _member_name(guild: Any, user_id: int) -> Optional[str]:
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


async def build_verification_snapshot(guild: Any, limit: Any = 10) -> dict[str, Any]:
    """Dashboard snapshot for one guild's verification (bot-command path)."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    if not isinstance(config, Mapping) or getattr(config, "is_unconfigured", False):
        return {"status": "storage_unavailable"}

    month_start = _month_start_iso()
    pending_rows, decision_counts, provider_month = await asyncio.gather(
        asyncio.to_thread(_pending_tokens_sync, guild_id, _safe_int(limit, 10) or 10),
        asyncio.to_thread(_decision_counts_sync, guild_id, month_start),
        asyncio.to_thread(_provider_month_sync, guild_id, month_start),
    )

    queue: list[dict[str, Any]] = []
    if pending_rows is not None:
        for row in pending_rows:
            user_id = _safe_int(row.get("requester_id"))
            channel_id = _safe_int(row.get("channel_id"))
            channel = guild.get_channel(channel_id) if channel_id and hasattr(guild, "get_channel") else None
            queue.append(
                {
                    "user_id": str(user_id) if user_id else "",
                    "name": await _member_name(guild, user_id) if user_id else None,
                    "channel_id": str(channel_id) if channel_id else "",
                    "channel_name": (
                        str(getattr(channel, "name", "") or "").strip() or None
                    )
                    if channel is not None
                    else None,
                    "submitted_at": _safe_str(row.get("submitted_at")) or _safe_str(row.get("created_at")) or None,
                    "expires_at": _safe_str(row.get("expires_at")) or None,
                }
            )

    return {
        "status": "ok",
        "config": _config_block(guild, config),
        "queue_available": pending_rows is not None,
        "pending_count": len(queue) if pending_rows is not None else None,
        "queue": queue,
        "counts": {
            "decided_this_month": decision_counts,
            "provider_this_month": provider_month,
        },
    }


# ---------------------------------------------------------------------------
# Settings apply (merge -> bot's own parsers/writers -> read-back verify)
# ---------------------------------------------------------------------------


def _validate_id_patch(guild: Any, patch: Mapping[str, Any]) -> Optional[str]:
    """Refuse role/channel ids the guild doesn't have, before any write."""
    for key in ROLE_KEYS:
        if key not in patch:
            continue
        role_id = _id_or_none(patch.get(key))
        if role_id is not None and hasattr(guild, "get_role") and guild.get_role(role_id) is None:
            return f"{key}: role {role_id} not found in this server"
    for key in CHANNEL_KEYS:
        if key not in patch:
            continue
        channel_id = _id_or_none(patch.get(key))
        if channel_id is None:
            continue
        channel = guild.get_channel(channel_id) if hasattr(guild, "get_channel") else None
        if channel is None:
            return f"{key}: channel {channel_id} not found in this server"
        channel_type = getattr(getattr(channel, "type", None), "value", getattr(channel, "type", None))
        if key in VOICE_CHANNEL_KEYS:
            if channel_type != 2:
                return f"{key}: channel {channel_id} is not a voice channel"
        elif channel_type not in (0, 5):
            return f"{key}: channel {channel_id} is not a text channel"
    return None


async def apply_verification_settings(guild: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a dashboard patch into the guild's verification config.

    ``status`` is ``"ok"`` only when every patched field reads back
    exactly as intended after the write. ``"invalid"`` /
    ``"id_not_allowed"`` mean nothing was written at all.
    """
    guild_id = int(guild.id)
    patch = {key: value for key, value in dict(patch or {}).items() if key in EDITABLE_KEYS}
    if not patch:
        return {"status": "invalid", "detail": "no editable fields in patch", "applied": [], "mismatches": []}

    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable", "applied": [], "mismatches": []}

    invalid = _validate_id_patch(guild, patch)
    if invalid:
        return {"status": "invalid", "detail": invalid, "applied": [], "mismatches": []}

    current_state = service_state_from_config(config)
    current_gate = join_gate_service.settings_from_config(config)
    id_allowed = bool(verification_modes.id_verify_allowed_for_guild(guild, config))

    # ID verify can only be switched ON for allowlisted guilds — the
    # bot's own hard rule (verification_modes). Refuse before writing.
    if patch.get("id_verify") is True and not id_allowed and not current_state.id_verify:
        return {
            "status": "id_not_allowed",
            "detail": "ID verification is not enabled for this server by the bot's allowlist.",
            "applied": [],
            "mismatches": [],
        }

    applied: list[str] = []

    # -- group 1: mode switches, through the setup picker's own saver.
    # The saver rewrites the whole service payload, so the base is the
    # CURRENT payload (tickets / spamguard / logs ride through
    # untouched) and allow_id_verify preserves a legacy ID config on
    # non-allowlisted guilds instead of silently switching it off.
    if any(key in patch for key in MODE_KEYS):
        payload = dict(current_state.as_service_payload())
        if "simple_verify" in patch:
            payload["verification_enabled"] = patch["simple_verify"] is True
        if "voice_verify" in patch:
            payload["voice_verification_enabled"] = patch["voice_verify"] is True
        if "id_verify" in patch:
            payload["id_verify_enabled"] = patch["id_verify"] is True
        await save_custom_service_state(
            guild_id,
            payload,
            allow_id_verify=id_allowed or bool(current_state.id_verify),
        )
        applied.extend(key for key in MODE_KEYS if key in patch)

    # -- group 2: flat keys (roles, channels, unverified handling)
    # through the one guild-config writer, explicit-override mode so
    # the protected role/channel keys accept the write.
    flat: dict[str, Any] = {}
    for key in ROLE_KEYS + CHANNEL_KEYS:
        if key in patch:
            flat[key] = str(_id_or_none(patch.get(key))) if _id_or_none(patch.get(key)) else None
            applied.append(key)
    if "verify_kick_hours" in patch:
        hours = _safe_int(patch.get("verify_kick_hours"), 0)
        hours = max(KICK_HOURS_MIN, min(KICK_HOURS_MAX, hours)) if hours > 0 else 24
        flat["verify_kick_hours"] = str(hours)
        applied.append("verify_kick_hours")
    if "verification_wait_timer_enabled" in patch:
        flat["verification_wait_timer_enabled"] = patch["verification_wait_timer_enabled"] is True
        applied.append("verification_wait_timer_enabled")
    if flat:
        flat["__config_write_mode"] = "explicit_override"
        flat["__config_write_source"] = "dashboard verification settings"
        await upsert_guild_config(guild_id, flat)

    # -- group 3: join gate, through its own service parser.
    if "join_gate_mode" in patch or "join_gate_threshold" in patch:
        merged = join_gate_service.settings_payload(current_gate)
        if "join_gate_mode" in patch:
            merged["mode"] = _safe_str(patch.get("join_gate_mode")).lower()
            applied.append("join_gate_mode")
        if "join_gate_threshold" in patch:
            merged["threshold"] = _safe_int(patch.get("join_gate_threshold"), current_gate.threshold)
            applied.append("join_gate_threshold")
        parsed = join_gate_service.parse_settings(merged)
        await upsert_guild_config(
            guild_id, {join_gate_service.SETTINGS_KEY: join_gate_service.settings_payload(parsed)}
        )

    # -- read back and verify every patched field.
    saved = await get_guild_config(guild_id)
    block = _config_block(guild, saved)
    mismatches = [key for key in applied if not _field_matches(key, patch, block)]
    return {
        "status": "ok" if not mismatches else "mismatch",
        "applied": applied,
        "mismatches": mismatches,
        "config": block,
    }


def _field_matches(key: str, patch: Mapping[str, Any], block: Mapping[str, Any]) -> bool:
    modes = block.get("modes") or {}
    if key == "simple_verify":
        return modes.get("simple_verify") is (patch.get(key) is True)
    if key == "voice_verify":
        return modes.get("voice_verify") is (patch.get(key) is True)
    if key == "id_verify":
        return modes.get("id_verify") is (patch.get(key) is True)
    role_map = {
        "verified_role_id": ("roles", "verified"),
        "unverified_role_id": ("roles", "unverified"),
        "resident_role_id": ("roles", "resident"),
    }
    channel_map = {
        "verify_channel_id": ("channels", "verify"),
        "vc_verify_channel_id": ("channels", "vc_verify"),
        "vc_verify_queue_channel_id": ("channels", "vc_queue"),
    }
    if key in role_map:
        section, name = role_map[key]
        actual = ((block.get(section) or {}).get(name) or {}).get("id")
        intended = str(_id_or_none(patch.get(key))) if _id_or_none(patch.get(key)) else None
        return actual == intended
    if key in channel_map:
        section, name = channel_map[key]
        actual = ((block.get(section) or {}).get(name) or {}).get("id")
        intended = str(_id_or_none(patch.get(key))) if _id_or_none(patch.get(key)) else None
        return actual == intended
    if key == "verify_kick_hours":
        hours = _safe_int(patch.get(key), 0)
        hours = max(KICK_HOURS_MIN, min(KICK_HOURS_MAX, hours)) if hours > 0 else 24
        return ((block.get("unverified_handling") or {}).get("kick_hours")) == hours
    if key == "verification_wait_timer_enabled":
        return ((block.get("unverified_handling") or {}).get("wait_timer_enabled")) is (
            patch.get(key) is True
        )
    if key == "join_gate_mode":
        return ((block.get("join_gate") or {}).get("mode")) == _safe_str(patch.get(key)).lower()
    if key == "join_gate_threshold":
        expected = join_gate_service.parse_settings(
            {"threshold": _safe_int(patch.get(key), 0)}
        ).threshold
        return ((block.get("join_gate") or {}).get("threshold")) == expected
    return True


# ---------------------------------------------------------------------------
# Staff decision (approve / deny) through the bot's own service functions
# ---------------------------------------------------------------------------


def _find_pending_token_sync(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    from .globals import get_supabase
    from .store import token_is_expired

    sb = get_supabase()
    if sb is None:
        return None
    try:
        res = (
            sb.table("verification_tokens")
            .select("*")
            .eq("guild_id", str(int(guild_id)))
            .eq("requester_id", str(int(user_id)))
            .eq("decision", "PENDING")
            .eq("submitted", True)
            .order("submitted_at", desc=True)
            .limit(5)
            .execute()
        )
    except Exception:
        return None
    for row in getattr(res, "data", None) or []:
        if isinstance(row, dict) and not token_is_expired(row):
            return row
    return None


async def decide_verification(
    guild: Any,
    *,
    user_id: Any,
    decision: Any,
    staff_id: Any,
) -> dict[str, Any]:
    """Approve or deny one pending verification from the dashboard.

    Runs the same service functions the Discord staff panel's buttons
    call, with the acting staff member resolved from the dashboard
    session's Discord id (the service itself enforces staff roles).
    The token never leaves the bot; afterwards the token is re-read
    and the recorded decision is reported back.
    """
    from .store import sb_get_token_info
    from .verification_new.service import approve_verification, deny_verification

    guild_id = int(guild.id)
    target_id = _safe_int(user_id)
    staff_user_id = _safe_int(staff_id)
    action = _safe_str(decision).lower()
    if action not in {"approve", "deny"}:
        return {"status": "invalid", "detail": "decision must be approve or deny"}
    if target_id <= 0:
        return {"status": "invalid", "detail": "missing user_id"}
    if staff_user_id <= 0:
        return {"status": "staff_unavailable", "detail": "no acting staff member on the command"}

    staff_member = guild.get_member(staff_user_id) if hasattr(guild, "get_member") else None
    if staff_member is None and hasattr(guild, "fetch_member"):
        try:
            staff_member = await guild.fetch_member(staff_user_id)
        except Exception:
            staff_member = None
    if staff_member is None:
        return {"status": "staff_unavailable", "detail": "acting staff member not found in this server"}

    token_row = await asyncio.to_thread(_find_pending_token_sync, guild_id, target_id)
    if not token_row:
        return {"status": "not_pending", "user_id": str(target_id)}
    token = _safe_str(token_row.get("token"))
    channel_id = _safe_int(token_row.get("channel_id"))

    channel = guild.get_channel(channel_id) if channel_id and hasattr(guild, "get_channel") else None
    if channel is None and channel_id and hasattr(guild, "fetch_channel"):
        try:
            channel = await guild.fetch_channel(channel_id)
        except Exception:
            channel = None

    owner = guild.get_member(target_id) if hasattr(guild, "get_member") else None
    if owner is None and hasattr(guild, "fetch_member"):
        try:
            owner = await guild.fetch_member(target_id)
        except Exception:
            owner = None

    if action == "approve":
        result = await approve_verification(
            guild=guild,
            channel=channel,
            token=token,
            staff_member=staff_member,
            decision_text="APPROVED",
            close_after=True,
            owner=owner,
        )
    else:
        result = await deny_verification(
            guild=guild,
            channel=channel,
            token=token,
            staff_member=staff_member,
            decision_text="DENIED",
            close_after=True,
        )

    service_ok = bool(isinstance(result, dict) and result.get("ok"))
    already = bool(isinstance(result, dict) and result.get("already_verified"))
    message = _safe_str(result.get("message")) if isinstance(result, dict) else ""

    recorded: Optional[str] = None
    if token:
        info = await asyncio.to_thread(sb_get_token_info, token)
        if isinstance(info, dict):
            decision_value = _safe_str(info.get("decision")).upper()
            if decision_value and decision_value != "PENDING":
                recorded = decision_value
    decided = bool(recorded) or (service_ok and already)
    return {
        "status": "ok" if (service_ok or already) and decided else "failed",
        "user_id": str(target_id),
        "decision": action,
        "recorded_decision": recorded,
        "already_verified": already,
        "message": message or None,
    }


__all__ = [
    "AGE_GATE_MINIMUM",
    "EDITABLE_KEYS",
    "apply_verification_settings",
    "build_verification_snapshot",
    "decide_verification",
]
