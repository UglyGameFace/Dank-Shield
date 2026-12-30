from __future__ import annotations

"""Member leveling / XP: storage, curve, and per-guild settings (G1).

Storage is one new PostgreSQL table, ``public.dank_member_levels`` (see
``postgres/migrations/202612300001_leveling.sql``), reached through the shared
``verification_reminder_postgres._connect`` helper exactly like the server
backup and action-center ledgers. Sync cores are wrapped in
``asyncio.to_thread``. A missing table raises :class:`LevelingUnavailable`;
callers must award nothing in that case (fail closed, never guess).

Per-guild settings live in the canonical guild config under the single key
``leveling_settings_v1`` (the one source of truth for enable/disable and
level -> role rewards). Leveling defaults OFF, matching the welcome-card
convention for new engagement features: a server turns it on deliberately.

Level curve (simple, stated in the panel copy too): reaching level ``n``
(n >= 2) costs ``100 * (n - 1)`` XP for that step, so the total XP needed
for level ``n`` is ``50 * n * (n - 1)``. Level 1 is the starting level.
Message XP: one award of 15-25 XP per member per 60 seconds (anti-farm
cooldown). Voice XP is not shipped: there is no generic voice-activity
hook in the codebase (voice state is owned by toke sessions and live
captions), so leveling listens to messages only.
"""

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from .verification_reminder_postgres import _connect

SETTINGS_KEY = "leveling_settings_v1"
TABLE = "public.dank_member_levels"
COOLDOWN_SECONDS = 60
XP_MIN = 15
XP_MAX = 25
MAX_REWARD_LEVEL = 100


class LevelingUnavailable(RuntimeError):
    """The leveling table is missing/unreachable; award nothing."""


# ---------------------------------------------------------------------------
# Level curve (pure)
# ---------------------------------------------------------------------------

def xp_for_level(level: int) -> int:
    """Total XP required to *be* ``level``. Level 1 requires 0."""
    level = int(level)
    if level <= 1:
        return 0
    return 50 * level * (level - 1)


def level_for_xp(xp: int) -> int:
    xp = max(0, int(xp))
    level = 1
    while xp_for_level(level + 1) <= xp:
        level += 1
    return level


def level_progress(xp: int) -> tuple[int, int, int]:
    """(level, xp into this level, xp needed for the next level step)."""
    level = level_for_xp(xp)
    base = xp_for_level(level)
    return level, int(xp) - base, xp_for_level(level + 1) - base


# ---------------------------------------------------------------------------
# Settings (pure parsing; storage is the canonical guild config key)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LevelingSettings:
    enabled: bool = False
    rewards: Mapping[int, int] = None  # level -> role_id

    def __post_init__(self) -> None:
        object.__setattr__(self, "rewards", dict(self.rewards or {}))


def parse_settings(raw: Any) -> LevelingSettings:
    if not isinstance(raw, Mapping):
        return LevelingSettings()
    rewards: dict[int, int] = {}
    raw_rewards = raw.get("rewards")
    if isinstance(raw_rewards, Mapping):
        for key, value in raw_rewards.items():
            try:
                level, role_id = int(key), int(value)
            except (TypeError, ValueError):
                continue
            if 2 <= level <= MAX_REWARD_LEVEL and role_id > 0:
                rewards[level] = role_id
    return LevelingSettings(enabled=raw.get("enabled") is True, rewards=rewards)


def settings_payload(settings: LevelingSettings) -> dict[str, Any]:
    return {
        "enabled": bool(settings.enabled),
        "rewards": {str(level): int(role) for level, role in sorted(settings.rewards.items())},
    }


def settings_from_config(config: Mapping[str, Any] | None) -> LevelingSettings:
    if not isinstance(config, Mapping):
        return LevelingSettings()
    return parse_settings(config.get(SETTINGS_KEY))


def rewards_due(old_level: int, new_level: int, rewards: Mapping[int, int]) -> list[tuple[int, int]]:
    """(level, role_id) pairs earned moving from old_level to new_level."""
    return [
        (level, int(rewards[level]))
        for level in sorted(rewards)
        if int(old_level) < level <= int(new_level)
    ]


# ---------------------------------------------------------------------------
# Award logic (pure core; the Postgres layer feeds it the stored row)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AwardResult:
    awarded: bool
    xp: int
    old_level: int
    new_level: int


def apply_award(
    *, xp: int, last_award_at: Optional[datetime], opted_out: bool,
    amount: int, now: datetime,
) -> AwardResult:
    """Apply one award to a stored row's values, enforcing the cooldown."""
    if not XP_MIN <= int(amount) <= XP_MAX:
        raise ValueError(f"XP amount must be between {XP_MIN} and {XP_MAX}")
    old_level = level_for_xp(xp)
    if opted_out:
        return AwardResult(False, int(xp), old_level, old_level)
    if last_award_at is not None:
        elapsed = (now - last_award_at).total_seconds()
        if elapsed < COOLDOWN_SECONDS:
            return AwardResult(False, int(xp), old_level, old_level)
    new_xp = int(xp) + int(amount)
    return AwardResult(True, new_xp, old_level, level_for_xp(new_xp))


def sort_leaderboard(rows: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """XP descending; ties broken by lowest user id (stable, deterministic)."""
    return sorted(rows, key=lambda r: (-int(r.get("xp") or 0), int(r.get("user_id") or 0)))


# ---------------------------------------------------------------------------
# Postgres storage (sync cores + async wrappers)
# ---------------------------------------------------------------------------

def _validate_ids(guild_id: Any, user_id: Any) -> tuple[int, int]:
    if type(guild_id) is not int or type(user_id) is not int or guild_id <= 0 or user_id <= 0:
        raise ValueError("Valid guild and user ids required")
    return guild_id, user_id


def leveling_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select guild_id, user_id, xp, last_award_at, opted_out "
                f"from {TABLE} limit 0"
            )
            cur.execute(
                "select has_table_privilege(current_user, %s, 'SELECT') "
                "and has_table_privilege(current_user, %s, 'INSERT') "
                "and has_table_privilege(current_user, %s, 'UPDATE')",
                (TABLE, TABLE, TABLE),
            )
            row = cur.fetchone()
            return bool(row and row[0] is True)
    except Exception:
        return False


def _fetch_row_sync(guild_id: int, user_id: int, *, for_update: bool = False) -> Optional[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select xp, last_award_at, opted_out "
                f"from {TABLE} where guild_id=%s and user_id=%s"
                + (" for update" if for_update else ""),
                (guild_id, user_id),
            )
            row = cur.fetchone()
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None
    if row is None:
        return None
    return {"xp": int(row[0]), "last_award_at": row[1], "opted_out": bool(row[2])}


def _save_row_sync(guild_id: int, user_id: int, *, xp: int, last_award_at: Optional[datetime], opted_out: bool) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {TABLE} (guild_id, user_id, xp, last_award_at, opted_out, updated_at) "
                "values (%s, %s, %s, %s, %s, now()) "
                "on conflict (guild_id, user_id) do update set xp=excluded.xp, "
                "last_award_at=excluded.last_award_at, opted_out=excluded.opted_out, "
                "updated_at=now()",
                (guild_id, user_id, int(xp), last_award_at, bool(opted_out)),
            )
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None


def award_message_xp_sync(
    guild_id: int, user_id: int, *, amount: Optional[int] = None, now: Optional[datetime] = None,
) -> AwardResult:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    award = int(amount) if amount is not None else random.randint(XP_MIN, XP_MAX)
    row = _fetch_row_sync(guild_id, user_id, for_update=True)
    current = row or {"xp": 0, "last_award_at": None, "opted_out": False}
    result = apply_award(
        xp=current["xp"], last_award_at=current["last_award_at"],
        opted_out=current["opted_out"], amount=award, now=moment,
    )
    if result.awarded:
        _save_row_sync(
            guild_id, user_id, xp=result.xp,
            last_award_at=moment, opted_out=current["opted_out"],
        )
    return result


def get_member_sync(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    row = _fetch_row_sync(guild_id, user_id)
    if row is None:
        return None
    level, into, needed = level_progress(row["xp"])
    return {**row, "level": level, "into_level": into, "next_level_xp": needed}


def leaderboard_sync(guild_id: int, *, limit: int = 10) -> list[dict[str, Any]]:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    limit = max(1, min(25, int(limit)))
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select user_id, xp from " + TABLE +
                " where guild_id=%s and not opted_out order by xp desc, user_id asc limit %s",
                (guild_id, limit),
            )
            rows = [{"user_id": int(r[0]), "xp": int(r[1])} for r in cur.fetchall()]
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None
    return [
        {**row, "rank": index + 1, "level": level_for_xp(row["xp"])}
        for index, row in enumerate(sort_leaderboard(rows))
    ]


def rank_of_sync(guild_id: int, user_id: int) -> Optional[int]:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select xp from " + TABLE + " where guild_id=%s and user_id=%s",
                (guild_id, user_id),
            )
            row = cur.fetchone()
            if row is None:
                return None
            cur.execute(
                "select count(*) from " + TABLE +
                " where guild_id=%s and not opted_out and (xp > %s or (xp = %s and user_id < %s))",
                (guild_id, int(row[0]), int(row[0]), user_id),
            )
            ahead = cur.fetchone()
            return int(ahead[0]) + 1 if ahead else None
    except Exception as exc:
        raise LevelingUnavailable("Leveling storage unavailable") from None


def set_opt_out_sync(guild_id: int, user_id: int, *, opted_out: bool) -> None:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    row = _fetch_row_sync(guild_id, user_id, for_update=True) or {
        "xp": 0, "last_award_at": None, "opted_out": False,
    }
    _save_row_sync(
        guild_id, user_id, xp=row["xp"],
        last_award_at=row["last_award_at"], opted_out=bool(opted_out),
    )


async def award_message_xp(guild_id: int, user_id: int, **kwargs: Any) -> AwardResult:
    return await asyncio.to_thread(award_message_xp_sync, guild_id, user_id, **kwargs)


async def get_member(guild_id: int, user_id: int) -> Optional[dict[str, Any]]:
    return await asyncio.to_thread(get_member_sync, guild_id, user_id)


async def leaderboard(guild_id: int, *, limit: int = 10) -> list[dict[str, Any]]:
    return await asyncio.to_thread(leaderboard_sync, guild_id, limit=limit)


async def rank_of(guild_id: int, user_id: int) -> Optional[int]:
    return await asyncio.to_thread(rank_of_sync, guild_id, user_id)


async def set_opt_out(guild_id: int, user_id: int, *, opted_out: bool) -> None:
    return await asyncio.to_thread(set_opt_out_sync, guild_id, user_id, opted_out=opted_out)


async def leveling_ready() -> bool:
    return await asyncio.to_thread(leveling_ready_sync)


__all__ = [
    "COOLDOWN_SECONDS", "SETTINGS_KEY", "TABLE", "XP_MAX", "XP_MIN",
    "AwardResult", "LevelingSettings", "LevelingUnavailable",
    "apply_award", "award_message_xp", "get_member", "leaderboard",
    "level_for_xp", "level_progress", "leveling_ready", "parse_settings",
    "rank_of", "rewards_due", "set_opt_out", "settings_from_config",
    "settings_payload", "sort_leaderboard", "xp_for_level",
]
