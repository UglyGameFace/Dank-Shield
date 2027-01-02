# stoney_verify/dashboard_activity.py
from __future__ import annotations

"""Dashboard-change audit log (second-wave Slice 3).

Competitor dashboards (Dyno, ProBot, Ticket Tool, Sapphire) all record
who changed what from the dashboard, and when. Dank Shield had the raw
material — every dashboard action already flows through the
``bot_commands`` queue with ``requested_by`` on the row — but no audit
surface: the queue mixes read-only snapshots with mutations, keeps no
before/after, and nothing could fetch "recent dashboard changes" for a
guild.

This module is the audit layer on top of that queue, not a parallel
system:

- The bot-command worker calls :func:`record_dashboard_activity` after
  every *mutating* command finishes (completed or failed). The entry is
  written to ``dashboard_activity_log`` (migration
  ``20270102190000_dashboard_activity_log.sql``) with the actor
  (``requested_by``), the action, the requested change (the settings
  patch / params the dashboard sent), and the read-back state the
  handler returned for settings saves — the handlers already verify by
  read-back, so the returned ``settings`` *is* the after state.
- :func:`build_dashboard_activity_snapshot` serves the fetch. It reads
  the dedicated log first; while the migration is not yet applied
  (migrations are owner-dispatched) it falls back to deriving the same
  entries from the guild's ``bot_commands`` history, and says so in the
  payload (``source``) instead of pretending. If both stores are
  unreachable the payload degrades to ``storage_unavailable``.
- "Before" for a settings surface is the previous recorded after-state
  for that same surface (see :func:`attach_before_states`): the first
  recorded change for a surface honestly reports ``before: None`` —
  nothing was recorded before it.

Recording is best-effort by design: an audit-write failure must never
fail the dashboard action it describes. The worker logs and moves on.
"""

import asyncio
from typing import Any, Dict, List, Optional, Sequence

from .globals import get_supabase

ACTIVITY_TABLE = "dashboard_activity_log"
COMMANDS_TABLE = "bot_commands"

# Actions that change guild state when the dashboard drives them.
# Read-only snapshots / fetches are deliberately absent — an audit log
# of views is noise, and the fetch action itself must never log itself.
MUTATING_ACTIONS = frozenset(
    {
        # tickets
        "create_ticket",
        "close_ticket",
        "delete_ticket",
        "reopen_ticket",
        "assign_ticket",
        "escalate_ticket",
        "portal_ticket_reply",
        "sync_active_tickets",
        "sync_single_ticket",
        # verification
        "approve_verification",
        "deny_verification",
        "remove_unverified_role",
        "post_verification_staff_panel",
        "record_provider_verification_result",
        "repost_verify_ui",
        "verification_update_settings",
        "verification_decide",
        # protection
        "panic_engage",
        "panic_lift",
        "raid_engage",
        "raid_lift",
        "quarantine_restore",
        # members
        "sync_members",
        "reconcile_departed_members",
        "sync_role_members",
        # settings surfaces (read-back verified saves)
        "leveling_update_settings",
        "economy_update_settings",
        "server_settings_update",
        "starboard_update_settings",
        "backups_update_schedule",
        # social alerts
        "alerts_add_feed",
        "alerts_remove_feed",
        "alerts_set_enabled",
        "alerts_set_channel",
        # automations (second-wave Slice 4)
        "automations_add_rule",
        "automations_remove_rule",
        "automations_set_enabled",
        # forms (second-wave Slice 5)
        "forms_create_form",
        "forms_delete_form",
        "forms_decide_submission",
        # giveaways
        "giveaway_create",
        "giveaway_end_early",
        "giveaway_reroll",
        # backups
        "backup_create",
        "backup_restore_execute",
        "backup_set_pinned",
        "backup_delete",
        # embed studio
        "embed_save_draft",
        "embed_delete_draft",
        "embed_save_template",
        "embed_save_theme",
        "embed_save_media",
        "embed_delete_item",
        "embed_publish",
        # ticket automation settings (opener-leave slice) travel through
        # Discord panels, not this queue; nothing to add here.
    }
)

# Payload keys that carry the actual change for an action, in priority
# order. Anything else in the payload is addressing (ids) and is kept
# only in truncated summary form.
_CHANGE_KEYS = ("settings", "schedule", "params")
_MAX_TEXT = 500
_MAX_KEYS = 40


def is_mutating_action(action: Any) -> bool:
    return isinstance(action, str) and action in MUTATING_ACTIONS


def settings_surface(action: str) -> Optional[str]:
    """The settings surface an action writes, for before-state chaining."""
    if action.endswith("_update_settings"):
        return action[: -len("_update_settings")]
    if action == "server_settings_update":
        return "server_settings"
    if action == "backups_update_schedule":
        return "backups_schedule"
    if action == "verification_decide":
        return "verification"
    return None


def _truncate(value: Any, depth: int = 0) -> Any:
    """Bound an audit value so one entry can never balloon."""
    if depth > 3:
        return "…"
    if isinstance(value, str):
        return value[:_MAX_TEXT]
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for idx, (key, item) in enumerate(value.items()):
            if idx >= _MAX_KEYS:
                out["…"] = "truncated"
                break
            out[str(key)[:80]] = _truncate(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_truncate(item, depth + 1) for item in list(value)[:20]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:_MAX_TEXT]


def summarize_changes(action: str, payload: Any) -> Dict[str, Any]:
    """The change a dashboard command asked for, in audit form."""
    if not isinstance(payload, dict):
        return {}
    for key in _CHANGE_KEYS:
        patch = payload.get(key)
        if isinstance(patch, dict):
            return {key: _truncate(patch)}
    # Non-settings actions: keep the addressing fields (ids, slugs,
    # decisions) — they are what a reviewer needs — minus nested blobs.
    summary = {
        str(k): _truncate(v)
        for k, v in payload.items()
        if not isinstance(v, (dict, list))
    }
    return summary


def extract_after_state(result: Any) -> Optional[Dict[str, Any]]:
    """Read-back state a handler returned, when it returned one.

    The dashboard settings handlers verify by read-back and return the
    verified state under ``settings`` (or ``schedule``); that dict is
    the after state for the audit entry.
    """
    if not isinstance(result, dict):
        return None
    for key in ("settings", "schedule"):
        state = result.get(key)
        if isinstance(state, dict):
            return {key: _truncate(state)}
    return None


def build_activity_entry(
    *,
    guild_id: Any,
    action: str,
    actor_id: Any,
    payload: Any,
    status: str,
    result: Any = None,
    error: Any = None,
    created_at: Any = None,
) -> Dict[str, Any]:
    """One audit entry, in the shape the log table and fetch return."""
    return {
        "guild_id": str(guild_id) if guild_id is not None else None,
        "actor_id": str(actor_id) if actor_id not in (None, "") else None,
        "action": action,
        "surface": settings_surface(action),
        "status": status,
        "changes": summarize_changes(action, payload),
        "after": extract_after_state(result),
        "error": (str(error)[:_MAX_TEXT] if error else None),
        "created_at": created_at,
    }


def attach_before_states(entries: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fill ``before`` for settings entries from the prior after-state.

    Entries must be oldest-first. The first recorded change on a
    surface keeps ``before: None`` — nothing was recorded before it,
    and inventing a before would be worse than admitting that.
    """
    last_after: Dict[str, Any] = {}
    out: List[Dict[str, Any]] = []
    for entry in entries:
        item = dict(entry)
        surface = item.get("surface")
        if surface and isinstance(item.get("after"), dict):
            item["before"] = last_after.get(surface)
            last_after[surface] = item["after"]
        else:
            item.setdefault("before", None)
        out.append(item)
    return out


def entries_from_command_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Derive audit entries from bot_commands history (fallback path)."""
    entries: List[Dict[str, Any]] = []
    for row in rows or []:
        action = row.get("action")
        if not is_mutating_action(action):
            continue
        status = str(row.get("status") or "")
        if status not in ("completed", "failed"):
            continue
        entries.append(
            build_activity_entry(
                guild_id=row.get("guild_id"),
                action=action,
                actor_id=row.get("requested_by"),
                payload=row.get("payload"),
                status=status,
                result=row.get("result"),
                error=row.get("error"),
                created_at=row.get("completed_at") or row.get("created_at"),
            )
        )
    entries.sort(key=lambda e: str(e.get("created_at") or ""))
    return attach_before_states(entries)


# --------------------------------------------------
# Storage
# --------------------------------------------------


def _rows(resp: Any) -> List[Dict[str, Any]]:
    data = getattr(resp, "data", None)
    return list(data) if isinstance(data, list) else []


def _fetch_table_rows(table: str, guild_id: int, limit: int) -> List[Dict[str, Any]]:
    sb = get_supabase()
    if sb is None:
        raise RuntimeError("Supabase unavailable for dashboard activity")
    res = (
        sb.table(table)
        .select("*")
        .eq("guild_id", str(guild_id))
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    return _rows(res)


async def record_dashboard_activity(entry: Dict[str, Any]) -> bool:
    """Best-effort insert into the audit log. Never raises."""

    def _write() -> None:
        sb = get_supabase()
        if sb is None:
            raise RuntimeError("Supabase unavailable for dashboard activity")
        row = {
            k: v
            for k, v in entry.items()
            if k not in ("surface", "before") and v is not None
        }
        sb.table(ACTIVITY_TABLE).insert(row).execute()

    try:
        await asyncio.to_thread(_write)
        return True
    except Exception as e:  # audit must never break the action it logs
        print("⚠️ Dashboard activity record failed:", repr(e))
        return False


async def build_dashboard_activity_snapshot(
    guild: Any,
    limit: Any = 50,
    action_filter: Any = None,
) -> Dict[str, Any]:
    """Recent dashboard changes for one guild, newest first."""
    guild_id = int(guild.id)
    try:
        limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = 50
    limit_n = max(1, min(limit_n, 200))
    action_wanted = str(action_filter).strip() if action_filter else None

    source: Optional[str] = None
    entries: List[Dict[str, Any]] = []
    try:
        rows = await asyncio.to_thread(
            _fetch_table_rows, ACTIVITY_TABLE, guild_id, limit_n * 2
        )
        normalized = []
        for r in rows:
            item = dict(r)
            item["surface"] = settings_surface(str(item.get("action") or ""))
            normalized.append(item)
        entries = attach_before_states(
            sorted(normalized, key=lambda e: str(e.get("created_at") or ""))
        )
        source = "activity_log"
    except Exception:
        entries = []

    if source is None:
        try:
            rows = await asyncio.to_thread(
                _fetch_table_rows, COMMANDS_TABLE, guild_id, limit_n * 4
            )
            entries = entries_from_command_rows(rows)
            source = "bot_commands_fallback"
        except Exception:
            return {"status": "storage_unavailable", "entries": []}

    if action_wanted:
        entries = [e for e in entries if e.get("action") == action_wanted]
    entries = list(reversed(entries))[:limit_n]
    return {
        "status": "ok",
        "source": source,
        "entries": entries,
        "count": len(entries),
    }
