from __future__ import annotations

"""Backups snapshot + schedule apply + restore flow for the dashboard
(revamp Slice 6).

Backups were entirely absent from the dashboard while the bot runs a
complete plan-first system in Discord: structure snapshots in the
bot's Postgres (``dank_server_backups``), a schedule in the guild
config (``server_backup_schedule_v1``), and a restore engine whose
only path is dry-run plan -> preflight -> confirmed apply
(``services.server_backup_restore``). This module is the bot-side
half of the dashboard surface, following the Slices 2–5 queue
pattern:

- ``build_backups_snapshot`` returns the schedule (parsed through
  the schedule service), the retention rule as the service enforces
  it (10 per guild, pinned exempt — a code constant, shown as
  information, never an editor), the backup list (metadata only —
  snapshot bodies never travel), and the most recent restore
  outcome recorded in a row's restore_state.
- ``apply_backup_schedule`` merges {enabled, interval} over the
  CURRENT schedule payload (last_run_at rides through), re-parses
  through the schedule service, writes via the guild-config path,
  and verifies on read-back.
- ``create_backup_now`` runs the service's own create, behind the
  same membership gate the Discord panel applies (creating is a Pro
  action; a guild already holding a backup is grandfathered; while
  membership is unconfigured the gate never fires).
- ``plan_backup_restore`` is the dry run ONLY: it builds the plan
  with the engine's ``build_restore_plan`` and runs
  ``preflight_restore`` — no Discord writes happen. The plan is
  summarized (counts + per-item kind/key/name/action); the plan
  itself is never round-tripped, the execute step rebuilds it.
- ``execute_backup_restore`` rebuilds the plan, re-runs the whole
  engine entry point (``apply_restore_plan`` — which preflights
  again, takes the pre-restore safety backup, and applies), behind
  the same membership gate as the panel's confirm. Deletes run only
  when the dashboard's separate delete opt-in arrived as
  ``delete_confirmed`` — exactly the engine's own rule.
- ``set_backup_pinned`` / ``delete_backup`` call the service and
  verify by re-reading the row.
"""

import asyncio
from typing import Any, Mapping, Optional

from .guild_config import get_guild_config, upsert_guild_config
from .services import membership_gate
from .services import server_backup_restore as restore_engine
from .services import server_backup_schedule as schedule_service
from .services import server_backup_service as backup_service

PREMIUM_FEATURE = "server_backup_restore"
LIST_LIMIT_MAX = backup_service.MAX_LIST_BACKUPS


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


def _clamp_limit(limit: Any) -> int:
    return max(1, min(_safe_int(limit, 10) or 10, LIST_LIMIT_MAX))


def _restore_state_block(state: Any) -> Optional[dict[str, Any]]:
    if not isinstance(state, Mapping):
        return None
    return {
        "status": _safe_str(state.get("status")) or None,
        "started_at": _safe_str(state.get("started_at")) or None,
        "started_by": _safe_str(state.get("started_by")) or None,
        "finished_at": _safe_str(state.get("finished_at")) or None,
        "failure": _safe_str(state.get("failure")) or None,
        "plan_mode": _safe_str(state.get("plan_mode")) or None,
    }


def _backup_block(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "backup_id": _safe_int(row.get("backup_id")),
        "label": _safe_str(row.get("label")),
        "created_by": str(_safe_int(row.get("created_by"))) if _safe_int(row.get("created_by")) else None,
        "created_at": _safe_str(row.get("created_at")) or None,
        "snapshot_bytes": _safe_int(row.get("snapshot_bytes")),
        "schema_version": _safe_int(row.get("schema_version"), backup_service.SNAPSHOT_SCHEMA_VERSION),
        "pinned": row.get("pinned") is True,
        "restore_state": _restore_state_block(row.get("restore_state")),
    }


def _schedule_block(config: Mapping[str, Any]) -> dict[str, Any]:
    schedule = schedule_service.schedule_from_config(config)
    payload = schedule_service.schedule_payload(schedule)
    return {
        "enabled": bool(payload["enabled"]),
        "interval": str(payload["interval"]),
        "last_run_at": payload.get("last_run_at"),
        "intervals": list(schedule_service.INTERVALS),
    }


async def build_backups_snapshot(guild: Any, limit: Any = 10) -> dict[str, Any]:
    """Dashboard snapshot for one guild's backups (bot-command path)."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    if not isinstance(config, Mapping) or getattr(config, "is_unconfigured", False):
        return {"status": "storage_unavailable"}

    ready = await asyncio.to_thread(backup_service.backups_ready_sync)
    rows: tuple[dict[str, Any], ...] = ()
    list_failed = False
    if ready:
        try:
            rows = await asyncio.to_thread(
                backup_service.list_backups_sync, guild_id, limit=_clamp_limit(limit)
            )
        except Exception:
            list_failed = True

    backups = [_backup_block(row) for row in rows]
    last_restore: Optional[dict[str, Any]] = None
    for block in backups:
        state = block.get("restore_state")
        if state and state.get("status") in {"done", "failed", "cancelled"}:
            last_restore = {"backup_id": block["backup_id"], **state}
            break

    return {
        "status": "ok",
        "backups_available": bool(ready and not list_failed),
        "schedule": _schedule_block(config),
        "retention": {
            "max_per_guild": backup_service.MAX_BACKUPS_PER_GUILD,
            "pinned_exempt": True,
            "editable": False,
        },
        "premium_gate_configured": bool(membership_gate.membership.membership_configured()),
        "backups": backups,
        "last_restore": last_restore,
    }


async def apply_backup_schedule(guild: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge {enabled, interval} into the backup schedule, verified.

    ``status`` is ``"ok"`` only when the read-back schedule matches
    every patched field.
    """
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable", "applied": [], "mismatches": []}
    current = schedule_service.schedule_from_config(config)
    merged = schedule_service.schedule_payload(current)

    applied: list[str] = []
    if "enabled" in (patch or {}):
        merged["enabled"] = patch["enabled"] is True
        applied.append("enabled")
    if "interval" in (patch or {}):
        merged["interval"] = _safe_str(patch.get("interval")).lower()
        applied.append("interval")
    if not applied:
        return {"status": "invalid", "detail": "no schedule fields in patch", "applied": [], "mismatches": []}

    parsed = schedule_service.parse_schedule(merged)
    intended = schedule_service.schedule_payload(parsed)
    await upsert_guild_config(guild_id, {schedule_service.SETTINGS_KEY: intended})

    saved = schedule_service.schedule_from_config(await get_guild_config(guild_id))
    actual = schedule_service.schedule_payload(saved)
    mismatches = [key for key in applied if intended.get(key) != actual.get(key)]
    return {
        "status": "ok" if not mismatches else "mismatch",
        "applied": applied,
        "mismatches": mismatches,
        "schedule": _schedule_block(await get_guild_config(guild_id)),
    }


async def _gate(bot: Any, guild_id: int, *, action: str, grandfathered: bool) -> Optional[dict[str, Any]]:
    """The Discord panel's own membership gate, or None to proceed."""
    decision = await membership_gate.premium_decision(
        guild_id=int(guild_id),
        client=bot,
        action=action,
        premium_feature=PREMIUM_FEATURE,
        grandfathered=grandfathered,
    )
    if decision is None:
        return None
    return {
        "status": "pro_required",
        "detail": "Creating backups and confirming restores are Dank Shield Pro actions on this server.",
    }


async def create_backup_now(bot: Any, guild: Any, actor_id: Any) -> dict[str, Any]:
    """Create one structure backup now (the panel's Create Backup)."""
    guild_id = int(guild.id)
    existing = await backup_service.list_backups(guild_id, limit=1)
    denied = await _gate(bot, guild_id, action="create a backup", grandfathered=len(existing) > 0)
    if denied is not None:
        return denied
    try:
        row = await backup_service.create_backup(
            guild,
            created_by=_safe_int(actor_id),
            label="",
        )
    except backup_service.SnapshotTooLargeError:
        return {
            "status": "too_large",
            "detail": (
                "This server's structure is too large to save as one backup "
                f"(over {backup_service.MAX_SNAPSHOT_BYTES // (1024 * 1024)} MB of saved data). "
                "Nothing was saved."
            ),
        }
    if not isinstance(row, Mapping) or not _safe_int(row.get("backup_id")):
        return {"status": "failed", "detail": "The backup could not be saved."}
    # Read-back: the row must be visible in the guild's list.
    rows = await backup_service.list_backups(guild_id, limit=_clamp_limit(10))
    stored = next((r for r in rows if _safe_int(r.get("backup_id")) == _safe_int(row.get("backup_id"))), None)
    if stored is None:
        return {"status": "failed", "detail": "The backup was written but does not read back."}
    return {"status": "ok", "backup": _backup_block(stored)}


def _plan_summary(plan: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Counts + slim per-item rows, mirroring the panel's _plan_counts."""
    counts = {
        "creates": 0,
        "updates": 0,
        "skips": 0,
        "blocked": 0,
        "delete_candidates": 0,
        "blocked_reasons": [],
        "setting_changes": [],
    }
    items: list[dict[str, Any]] = []
    for row in plan:
        action = _safe_str(row.get("action"))
        status = _safe_str(row.get("status"))
        kind = _safe_str(row.get("kind"))
        after = row.get("after") if isinstance(row.get("after"), Mapping) else {}
        before = row.get("before") if isinstance(row.get("before"), Mapping) else {}
        name = _safe_str(after.get("name")) or _safe_str(before.get("name")) or None
        if action == "create" and status == "changed":
            counts["creates"] += 1
        elif action == "update" and status == "changed":
            counts["updates"] += 1
            if kind == "guild_setting":
                for key in after.keys():
                    if str(key) not in counts["setting_changes"]:
                        counts["setting_changes"].append(str(key))
        elif action == "delete_candidate":
            counts["delete_candidates"] += 1
        elif action == "blocked":
            counts["blocked"] += 1
            for blocker in row.get("blockers") or []:
                text = _safe_str(blocker)
                if text and text not in counts["blocked_reasons"]:
                    counts["blocked_reasons"].append(text)
        else:
            counts["skips"] += 1
        items.append(
            {
                "kind": kind,
                "key": _safe_str(row.get("key")),
                "action": action,
                "status": status,
                "name": name,
            }
        )
    counts["actionable"] = counts["creates"] + counts["updates"]
    return {"counts": counts, "items": items}


async def plan_backup_restore(guild: Any, backup_id: Any) -> dict[str, Any]:
    """Dry-run ONLY: build the restore plan + preflight, change nothing."""
    guild_id = int(guild.id)
    bid = _safe_int(backup_id)
    if bid <= 0:
        return {"status": "invalid", "detail": "missing backup_id"}
    row = await backup_service.get_backup(guild_id, bid)
    if not row or not isinstance(row.get("snapshot"), Mapping):
        return {"status": "not_found", "backup_id": bid}
    plan = restore_engine.build_restore_plan(guild, row["snapshot"], mode="all")
    errors = await restore_engine.preflight_restore(guild, plan, delete_confirmed=False)
    summary = _plan_summary(plan)
    return {
        "status": "ok",
        "backup": _backup_block(row),
        "counts": summary["counts"],
        "items": summary["items"],
        "preflight_errors": [str(error) for error in errors],
    }


async def execute_backup_restore(
    bot: Any,
    guild: Any,
    backup_id: Any,
    *,
    actor_id: Any,
    delete_confirmed: bool = False,
) -> dict[str, Any]:
    """Execute a restore through the engine's own entry point.

    The plan is rebuilt here (never round-tripped from the
    dashboard); ``apply_restore_plan`` preflights again, takes the
    pre-restore safety backup, and applies. Deletes run only with
    ``delete_confirmed`` — the engine enforces the same rule.
    """
    guild_id = int(guild.id)
    bid = _safe_int(backup_id)
    if bid <= 0:
        return {"status": "invalid", "detail": "missing backup_id"}
    row = await backup_service.get_backup(guild_id, bid)
    if not row or not isinstance(row.get("snapshot"), Mapping):
        return {"status": "not_found", "backup_id": bid}

    denied = await _gate(bot, guild_id, action="confirm a restore", grandfathered=True)
    if denied is not None:
        return denied

    plan = restore_engine.build_restore_plan(guild, row["snapshot"], mode="all")
    result = await restore_engine.apply_restore_plan(
        guild,
        plan,
        user_id=_safe_int(actor_id),
        backup_id=bid,
        delete_confirmed=bool(delete_confirmed),
        plan_mode="all",
    )
    payload = result.to_dict()
    # Read-back: the row's restore_state must show the run's outcome.
    after = await backup_service.get_backup(guild_id, bid)
    state = _restore_state_block(after.get("restore_state")) if after else None
    return {
        "status": "ok" if payload.get("ok") else "failed",
        "backup_id": bid,
        "result": {
            "ok": bool(payload.get("ok")),
            "applied": len(payload.get("applied") or []),
            "failure": _safe_str(payload.get("failure")) or None,
            "compensated": len(payload.get("compensated") or []),
            "residual": len(payload.get("residual") or []),
            "pre_restore_backup_id": _safe_int(payload.get("pre_restore_backup_id")) or None,
            "skipped_deletes": len(payload.get("skipped_deletes") or []),
            "deleted": len(payload.get("delete_results") or []),
        },
        "restore_state": state,
    }


async def set_backup_pinned(guild: Any, backup_id: Any, pinned: Any) -> dict[str, Any]:
    guild_id = int(guild.id)
    bid = _safe_int(backup_id)
    if bid <= 0:
        return {"status": "invalid", "detail": "missing backup_id"}
    want = pinned is True
    changed = await backup_service.set_pinned(guild_id, bid, pinned=want)
    if not changed:
        return {"status": "not_found", "backup_id": bid}
    row = await backup_service.get_backup(guild_id, bid)
    actual = bool(row and row.get("pinned") is True)
    return {
        "status": "ok" if actual == want else "mismatch",
        "backup_id": bid,
        "pinned": actual,
    }


async def delete_backup(guild: Any, backup_id: Any) -> dict[str, Any]:
    guild_id = int(guild.id)
    bid = _safe_int(backup_id)
    if bid <= 0:
        return {"status": "invalid", "detail": "missing backup_id"}
    row = await backup_service.get_backup(guild_id, bid)
    if not row:
        return {"status": "not_found", "backup_id": bid}
    label = _safe_str(row.get("label"))
    deleted = await backup_service.delete_backup(guild_id, bid)
    if not deleted:
        return {"status": "failed", "backup_id": bid}
    after = await backup_service.get_backup(guild_id, bid)
    return {
        "status": "ok" if after is None else "mismatch",
        "backup_id": bid,
        "label": label,
    }


__all__ = [
    "PREMIUM_FEATURE",
    "apply_backup_schedule",
    "build_backups_snapshot",
    "create_backup_now",
    "delete_backup",
    "execute_backup_restore",
    "plan_backup_restore",
    "set_backup_pinned",
]
