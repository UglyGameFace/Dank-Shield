from __future__ import annotations

"""Security depth (deepening Slice 8, 2026-12-31): settings + quarantine store.

Settings live in the canonical guild config under ``security_depth_v1``
— the one source of truth — covering four additions on top of the
existing protection systems (nothing here replaces them):

* **Panic auto-trigger + auto-lift.** When ON, an AntiNuke containment
  also engages Panic mode. Panic mode (manual or automatic) lifts
  itself after ``panic_auto_lift_minutes`` (0 = never; default 15,
  range 1–240 when set).
* **Acting raid mode.** When ON, a RaidGuard alert starts raid mode
  for ``raid_duration_minutes``: invites pause, and joining accounts
  younger than ``raid_min_account_age_days`` are kicked on sight.
  RaidGuard alone still only alerts — acting is this switch.
* **Honeypot channel.** Any message posted in the chosen channel by
  a non-staff member springs the trap: the message is deleted, the
  member is timed out (or kicked), and staff get an incident post.
* **Quarantine role saves.** When AntiNuke containment strips or
  kicks an actor, the roles they held are saved first
  (``dank_quarantine_role_saves``) and the incident post carries a
  one-press Restore Roles button.

Defaults are all OFF / alert-only, exactly today's behaviour.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from stoney_verify.verification_reminder_postgres import _connect

SETTINGS_KEY = "security_depth_v1"
QUARANTINE_TABLE = "public.dank_quarantine_role_saves"
RAID_UNTIL_KEY = "raid_mode_until"
PANIC_AUTO_LIFT_DEFAULT = 15
PANIC_AUTO_LIFT_MAX = 240
RAID_AGE_DEFAULT_DAYS = 7
RAID_DURATION_DEFAULT_MINUTES = 30
HONEYPOT_ACTIONS = ("timeout", "kick")
HONEYPOT_TIMEOUT_DEFAULT_MINUTES = 60


class QuarantineUnavailable(RuntimeError):
    """The quarantine table is missing/unreachable; save/restore nothing."""


@dataclass(frozen=True)
class SecurityDepthSettings:
    panic_auto_trigger: bool = False
    panic_auto_lift_minutes: int = PANIC_AUTO_LIFT_DEFAULT  # 0 = never auto-lift
    raid_mode_enabled: bool = False
    raid_min_account_age_days: int = RAID_AGE_DEFAULT_DAYS
    raid_duration_minutes: int = RAID_DURATION_DEFAULT_MINUTES
    honeypot_channel_id: int = 0
    honeypot_action: str = "timeout"  # one of HONEYPOT_ACTIONS
    honeypot_timeout_minutes: int = HONEYPOT_TIMEOUT_DEFAULT_MINUTES


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def parse_settings(raw: Any) -> SecurityDepthSettings:
    if not isinstance(raw, Mapping):
        return SecurityDepthSettings()
    action = str(raw.get("honeypot_action") or "timeout").strip().lower()
    if action not in HONEYPOT_ACTIONS:
        action = "timeout"
    try:
        lift = int(raw.get("panic_auto_lift_minutes"))
    except (TypeError, ValueError):
        lift = PANIC_AUTO_LIFT_DEFAULT
    lift = 0 if lift <= 0 else min(PANIC_AUTO_LIFT_MAX, lift)
    return SecurityDepthSettings(
        panic_auto_trigger=raw.get("panic_auto_trigger") is True,
        panic_auto_lift_minutes=lift,
        raid_mode_enabled=raw.get("raid_mode_enabled") is True,
        raid_min_account_age_days=_bounded_int(raw.get("raid_min_account_age_days"), RAID_AGE_DEFAULT_DAYS, 1, 90),
        raid_duration_minutes=_bounded_int(raw.get("raid_duration_minutes"), RAID_DURATION_DEFAULT_MINUTES, 5, 240),
        honeypot_channel_id=_bounded_int(raw.get("honeypot_channel_id"), 0, 0, 2**63 - 1),
        honeypot_action=action,
        honeypot_timeout_minutes=_bounded_int(raw.get("honeypot_timeout_minutes"), HONEYPOT_TIMEOUT_DEFAULT_MINUTES, 1, 40320),
    )


def settings_payload(settings: SecurityDepthSettings) -> dict[str, Any]:
    return {
        "panic_auto_trigger": bool(settings.panic_auto_trigger),
        "panic_auto_lift_minutes": int(settings.panic_auto_lift_minutes),
        "raid_mode_enabled": bool(settings.raid_mode_enabled),
        "raid_min_account_age_days": int(settings.raid_min_account_age_days),
        "raid_duration_minutes": int(settings.raid_duration_minutes),
        "honeypot_channel_id": int(settings.honeypot_channel_id),
        "honeypot_action": str(settings.honeypot_action),
        "honeypot_timeout_minutes": int(settings.honeypot_timeout_minutes),
    }


def settings_from_config(config: Mapping[str, Any] | None) -> SecurityDepthSettings:
    if not isinstance(config, Mapping):
        return SecurityDepthSettings()
    return parse_settings(config.get(SETTINGS_KEY))


# ---------------------------------------------------------------------------
# Pure decision helpers
# ---------------------------------------------------------------------------

def panic_lift_due(*, engaged_at: Any, settings: SecurityDepthSettings, now: datetime) -> bool:
    """True when an engaged panic mode has outlived its auto-lift timer."""
    if int(settings.panic_auto_lift_minutes) <= 0 or engaged_at is None:
        return False
    started = engaged_at
    if isinstance(started, str):
        try:
            started = datetime.fromisoformat(started.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(started, datetime):
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return now - started >= timedelta(minutes=int(settings.panic_auto_lift_minutes))


def parse_until(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def raid_active(config: Mapping[str, Any] | None, *, now: datetime) -> bool:
    if not isinstance(config, Mapping):
        return False
    until = parse_until(config.get(RAID_UNTIL_KEY))
    return until is not None and now < until


def account_age_days(created_at: Any, *, now: datetime) -> int:
    if not isinstance(created_at, datetime):
        return 0
    created = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
    return max(0, (now - created).days)


# ---------------------------------------------------------------------------
# Quarantine role saves (Postgres)
# ---------------------------------------------------------------------------

def _clean_role_ids(role_ids: Any, *, guild_id: int) -> list[int]:
    out: list[int] = []
    for value in role_ids or ():
        try:
            role_id = int(value)
        except (TypeError, ValueError):
            continue
        if role_id > 0 and role_id != int(guild_id) and role_id not in out:
            out.append(role_id)
        if len(out) >= 100:
            break
    return out


def save_quarantine_sync(guild_id: int, user_id: int, role_ids: Any, *, reason: str = "") -> None:
    gid, uid = int(guild_id), int(user_id)
    if gid <= 0 or uid <= 0:
        return
    cleaned = _clean_role_ids(role_ids, guild_id=gid)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {QUARANTINE_TABLE} (guild_id, user_id, role_ids, reason) "
                "values (%s, %s, %s, %s) "
                "on conflict (guild_id, user_id) do update set role_ids = excluded.role_ids, "
                "reason = excluded.reason, modlog_message_id = 0, restored_at = null, "
                "created_at = now()",
                (gid, uid, cleaned, str(reason or "")[:500]),
            )
    except Exception as exc:
        raise QuarantineUnavailable("quarantine storage unavailable") from None


def fetch_quarantine_sync(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    gid, uid = int(guild_id), int(user_id)
    if gid <= 0 or uid <= 0:
        return None
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select role_ids, reason, modlog_message_id, restored_at from {QUARANTINE_TABLE} "
                "where guild_id=%s and user_id=%s",
                (gid, uid),
            )
            row = cur.fetchone()
    except Exception as exc:
        raise QuarantineUnavailable("quarantine storage unavailable") from None
    if row is None:
        return None
    return {
        "role_ids": _clean_role_ids(row[0], guild_id=gid),
        "reason": str(row[1] or ""),
        "modlog_message_id": int(row[2] or 0),
        "restored_at": row[3],
    }


def set_quarantine_message_sync(guild_id: int, user_id: int, message_id: int) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {QUARANTINE_TABLE} set modlog_message_id=%s where guild_id=%s and user_id=%s",
                (int(message_id), int(guild_id), int(user_id)),
            )
    except Exception as exc:
        raise QuarantineUnavailable("quarantine storage unavailable") from None


def mark_quarantine_restored_sync(guild_id: int, user_id: int) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {QUARANTINE_TABLE} set restored_at = now() where guild_id=%s and user_id=%s",
                (int(guild_id), int(user_id)),
            )
    except Exception as exc:
        raise QuarantineUnavailable("quarantine storage unavailable") from None


def pending_quarantine_sync() -> list[dict[str, Any]]:
    """Unrestored saves that carry a modlog message (for view reconcile)."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select guild_id, user_id, modlog_message_id from {QUARANTINE_TABLE} "
                "where restored_at is null and modlog_message_id > 0 limit 200"
            )
            return [
                {"guild_id": int(r[0]), "user_id": int(r[1]), "modlog_message_id": int(r[2])}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        raise QuarantineUnavailable("quarantine storage unavailable") from None


def list_quarantine_sync(guild_id: int, *, limit: int = 100) -> list[dict[str, Any]]:
    """Unrestored quarantine saves for one guild, newest first.

    Feeds the dashboard's Quarantine list through the bot-command
    queue: the table lives in the bot's own Postgres, which the
    dashboard cannot read directly, so the bot returns the rows as a
    command result instead.
    """
    gid = int(guild_id)
    if gid <= 0:
        return []
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select user_id, role_ids, reason, created_at from {QUARANTINE_TABLE} "
                "where guild_id=%s and restored_at is null order by created_at desc limit %s",
                (gid, int(limit)),
            )
            rows = cur.fetchall()
    except Exception as exc:
        raise QuarantineUnavailable("quarantine storage unavailable") from None
    out: list[dict[str, Any]] = []
    for row in rows:
        created = row[3]
        out.append(
            {
                "user_id": int(row[0]),
                "role_ids": _clean_role_ids(row[1], guild_id=gid),
                "reason": str(row[2] or ""),
                "created_at": created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else None),
            }
        )
    return out


def quarantine_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(f"select guild_id, user_id, role_ids from {QUARANTINE_TABLE} limit 0")
            return True
    except Exception:
        return False


async def save_quarantine(guild_id: int, user_id: int, role_ids: Any, **kwargs: Any) -> None:
    return await asyncio.to_thread(save_quarantine_sync, guild_id, user_id, role_ids, **kwargs)


async def fetch_quarantine(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    return await asyncio.to_thread(fetch_quarantine_sync, guild_id, user_id)


async def set_quarantine_message(guild_id: int, user_id: int, message_id: int) -> None:
    return await asyncio.to_thread(set_quarantine_message_sync, guild_id, user_id, message_id)


async def mark_quarantine_restored(guild_id: int, user_id: int) -> None:
    return await asyncio.to_thread(mark_quarantine_restored_sync, guild_id, user_id)


async def pending_quarantine() -> list[dict[str, Any]]:
    return await asyncio.to_thread(pending_quarantine_sync)


async def list_quarantine(guild_id: int, **kwargs: Any) -> list[dict[str, Any]]:
    return await asyncio.to_thread(list_quarantine_sync, guild_id, **kwargs)


__all__ = [
    "HONEYPOT_ACTIONS", "HONEYPOT_TIMEOUT_DEFAULT_MINUTES",
    "PANIC_AUTO_LIFT_DEFAULT", "PANIC_AUTO_LIFT_MAX", "QUARANTINE_TABLE",
    "RAID_AGE_DEFAULT_DAYS", "RAID_DURATION_DEFAULT_MINUTES",
    "RAID_UNTIL_KEY", "SETTINGS_KEY", "QuarantineUnavailable",
    "SecurityDepthSettings", "account_age_days", "fetch_quarantine",
    "fetch_quarantine_sync", "list_quarantine", "list_quarantine_sync",
    "mark_quarantine_restored",
    "mark_quarantine_restored_sync", "panic_lift_due", "parse_settings",
    "parse_until", "pending_quarantine", "pending_quarantine_sync",
    "quarantine_ready_sync", "raid_active", "save_quarantine",
    "save_quarantine_sync", "set_quarantine_message",
    "set_quarantine_message_sync", "settings_from_config", "settings_payload",
]
