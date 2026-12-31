from __future__ import annotations

"""Saved member roles for re-apply on rejoin (deepening Slice 7).

When a member leaves a server, their role ids (never @everyone) are
saved into ``public.dank_member_role_snapshots``. When the same
person rejoins AND the server has turned on the re-apply toggle
(``member_recovery_settings_v1.role_reapply`` in the canonical guild
config — the one source of truth), the recovery runtime hands back
the roles that still exist, are not managed, and sit below the bot's
top role. Nothing else is promised: Dank cannot pull anyone into a
server, and roles are only ever saved at departure — a member who
left before this shipped has no saved roles.

Storage follows the house pattern: sync cores over the shared
``_connect`` helper, ``asyncio.to_thread`` wrappers, and a missing
table raises :class:`MemberRoleSnapshotUnavailable` so callers fail
quietly (a departure/join handler must never break on this).
"""

import asyncio
from typing import Any, Mapping, Optional

from stoney_verify.verification_reminder_postgres import _connect

TABLE = "public.dank_member_role_snapshots"
SETTINGS_KEY = "member_recovery_settings_v1"
MAX_SAVED_ROLES = 100


class MemberRoleSnapshotUnavailable(RuntimeError):
    """The snapshots table is missing/unreachable; save/apply nothing."""


def _int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def role_reapply_enabled(config: Mapping[str, Any] | None) -> bool:
    """The one source of truth for the toggle: the guild config key."""
    if not isinstance(config, Mapping):
        return False
    settings = config.get(SETTINGS_KEY)
    return isinstance(settings, Mapping) and settings.get("role_reapply") is True


def settings_payload(*, role_reapply: bool) -> dict[str, Any]:
    return {"role_reapply": bool(role_reapply)}


def clean_role_ids(role_ids: Any, *, guild_id: int) -> list[int]:
    """Positive, de-duplicated role ids, @everyone (== guild id) removed."""
    out: list[int] = []
    for value in role_ids or ():
        role_id = _int(value)
        if role_id > 0 and role_id != int(guild_id) and role_id not in out:
            out.append(role_id)
        if len(out) >= MAX_SAVED_ROLES:
            break
    return out


def save_roles_sync(guild_id: int, user_id: int, role_ids: Any) -> None:
    gid, uid = _int(guild_id), _int(user_id)
    if gid <= 0 or uid <= 0:
        return
    cleaned = clean_role_ids(role_ids, guild_id=gid)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {TABLE} (guild_id, user_id, role_ids) values (%s, %s, %s) "
                "on conflict (guild_id, user_id) do update set "
                "role_ids = excluded.role_ids, updated_at = now()",
                (gid, uid, cleaned),
            )
    except Exception as exc:
        raise MemberRoleSnapshotUnavailable("role snapshot storage unavailable") from None


def fetch_roles_sync(guild_id: int, user_id: int) -> Optional[list[int]]:
    gid, uid = _int(guild_id), _int(user_id)
    if gid <= 0 or uid <= 0:
        return None
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select role_ids from {TABLE} where guild_id=%s and user_id=%s",
                (gid, uid),
            )
            row = cur.fetchone()
    except Exception as exc:
        raise MemberRoleSnapshotUnavailable("role snapshot storage unavailable") from None
    if row is None:
        return None
    return clean_role_ids(row[0], guild_id=gid)


def snapshots_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(f"select guild_id, user_id, role_ids from {TABLE} limit 0")
            return True
    except Exception:
        return False


async def save_roles(guild_id: int, user_id: int, role_ids: Any) -> None:
    return await asyncio.to_thread(save_roles_sync, guild_id, user_id, role_ids)


async def fetch_roles(guild_id: int, user_id: int) -> Optional[list[int]]:
    return await asyncio.to_thread(fetch_roles_sync, guild_id, user_id)


__all__ = [
    "MAX_SAVED_ROLES", "SETTINGS_KEY", "TABLE",
    "MemberRoleSnapshotUnavailable", "clean_role_ids", "fetch_roles",
    "fetch_roles_sync", "role_reapply_enabled", "save_roles",
    "save_roles_sync", "settings_payload", "snapshots_ready_sync",
]
