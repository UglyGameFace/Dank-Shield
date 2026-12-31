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

Leveling Depth I (2026-12-30) extends that same payload — no parallel
store — with: no-XP channel/role lists, XP multipliers (server-wide,
per-role, per-channel), one timed double-XP window, and level-up
announcement routing (current channel / DM / chosen channel / off) with a
custom message template. Old payloads (``{"enabled", "rewards"}`` only)
load unchanged; every new field defaults to the pre-Depth-I behaviour.

Multiplier precedence (one rule, also stated in the panel): a channel or
role on the No-XP list means no XP at all. Otherwise the channel
multiplier wins if one is set, else the highest matching role multiplier,
else the server-wide multiplier. A multiplier of 0 therefore means "XP
computes to zero" through the normal path, which is deliberately distinct
from the No-XP lists (those skip the award before any maths). While a
double-XP window is active, its multiplier multiplies whatever the chain
above produced. Multipliers are bounded to 0-5x.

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
MULTIPLIER_MIN = 0.0
MULTIPLIER_MAX = 5.0
MAX_NO_XP_ENTRIES = 50
ANNOUNCE_MODES = ("channel", "dm", "custom", "off")
DEFAULT_ANNOUNCE_TEMPLATE = "🎉 {user} reached **Level {level}**!"
MAX_ANNOUNCE_TEMPLATE_LENGTH = 500
ADMIN_XP_MAX_AMOUNT = 1_000_000
ADMIN_MAX_SET_LEVEL = 1000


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
class DoubleXpWindow:
    """One timed extra multiplier, evaluated on award (no scheduler)."""

    start_ts: float = 0.0
    end_ts: float = 0.0
    multiplier: float = 2.0

    def is_active(self, now_ts: float) -> bool:
        return self.start_ts <= float(now_ts) < self.end_ts

    def seconds_remaining(self, now_ts: float) -> int:
        return max(0, int(self.end_ts - float(now_ts))) if self.is_active(now_ts) else 0


@dataclass(frozen=True)
class LevelingSettings:
    enabled: bool = False
    rewards: Mapping[int, int] = None  # level -> role_id
    # Depth I additions (all default to the pre-Depth-I behaviour).
    no_xp_channel_ids: frozenset = frozenset()
    no_xp_role_ids: frozenset = frozenset()
    global_multiplier: float = 1.0
    role_multipliers: Mapping[int, float] = None  # role_id -> multiplier
    channel_multipliers: Mapping[int, float] = None  # channel_id -> multiplier
    double_xp: Optional[DoubleXpWindow] = None
    announce_mode: str = "channel"  # one of ANNOUNCE_MODES
    announce_channel_id: Optional[int] = None
    announce_message: str = ""  # empty = DEFAULT_ANNOUNCE_TEMPLATE

    def __post_init__(self) -> None:
        object.__setattr__(self, "rewards", dict(self.rewards or {}))
        object.__setattr__(self, "no_xp_channel_ids", frozenset(self.no_xp_channel_ids or ()))
        object.__setattr__(self, "no_xp_role_ids", frozenset(self.no_xp_role_ids or ()))
        object.__setattr__(self, "role_multipliers", dict(self.role_multipliers or {}))
        object.__setattr__(self, "channel_multipliers", dict(self.channel_multipliers or {}))


def _parse_multiplier(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return max(MULTIPLIER_MIN, min(MULTIPLIER_MAX, number))


def _parse_id_list(raw: Any) -> frozenset:
    out: set[int] = set()
    if isinstance(raw, (list, tuple, set, frozenset)):
        for item in raw:
            try:
                value = int(item)
            except (TypeError, ValueError):
                continue
            if value > 0:
                out.add(value)
            if len(out) >= MAX_NO_XP_ENTRIES:
                break
    return frozenset(out)


def _parse_multiplier_map(raw: Any) -> dict[int, float]:
    out: dict[int, float] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            try:
                target_id = int(key)
            except (TypeError, ValueError):
                continue
            multiplier = _parse_multiplier(value)
            if target_id > 0 and multiplier is not None:
                out[target_id] = multiplier
    return out


def _parse_double_xp(raw: Any) -> Optional[DoubleXpWindow]:
    if not isinstance(raw, Mapping):
        return None
    try:
        start_ts, end_ts = float(raw.get("start_ts") or 0), float(raw.get("end_ts") or 0)
    except (TypeError, ValueError):
        return None
    if not end_ts > start_ts > 0:
        return None
    multiplier = _parse_multiplier(raw.get("multiplier"))
    return DoubleXpWindow(
        start_ts=start_ts, end_ts=end_ts,
        multiplier=2.0 if multiplier is None else multiplier,
    )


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
    global_multiplier = _parse_multiplier(raw.get("global_multiplier"))
    announce_mode = str(raw.get("announce_mode") or "channel").strip().lower()
    if announce_mode not in ANNOUNCE_MODES:
        announce_mode = "channel"
    try:
        announce_channel_id = int(raw.get("announce_channel_id") or 0) or None
    except (TypeError, ValueError):
        announce_channel_id = None
    announce_message = str(raw.get("announce_message") or "").strip()[:MAX_ANNOUNCE_TEMPLATE_LENGTH]
    return LevelingSettings(
        enabled=raw.get("enabled") is True,
        rewards=rewards,
        no_xp_channel_ids=_parse_id_list(raw.get("no_xp_channel_ids")),
        no_xp_role_ids=_parse_id_list(raw.get("no_xp_role_ids")),
        global_multiplier=1.0 if global_multiplier is None else global_multiplier,
        role_multipliers=_parse_multiplier_map(raw.get("role_multipliers")),
        channel_multipliers=_parse_multiplier_map(raw.get("channel_multipliers")),
        double_xp=_parse_double_xp(raw.get("double_xp")),
        announce_mode=announce_mode,
        announce_channel_id=announce_channel_id,
        announce_message=announce_message,
    )


def settings_payload(settings: LevelingSettings) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enabled": bool(settings.enabled),
        "rewards": {str(level): int(role) for level, role in sorted(settings.rewards.items())},
        "no_xp_channel_ids": sorted(int(c) for c in settings.no_xp_channel_ids),
        "no_xp_role_ids": sorted(int(r) for r in settings.no_xp_role_ids),
        "global_multiplier": float(settings.global_multiplier),
        "role_multipliers": {str(k): float(v) for k, v in sorted(settings.role_multipliers.items())},
        "channel_multipliers": {str(k): float(v) for k, v in sorted(settings.channel_multipliers.items())},
        "announce_mode": settings.announce_mode,
        "announce_message": settings.announce_message,
    }
    if settings.announce_channel_id:
        payload["announce_channel_id"] = int(settings.announce_channel_id)
    if settings.double_xp is not None:
        payload["double_xp"] = {
            "start_ts": float(settings.double_xp.start_ts),
            "end_ts": float(settings.double_xp.end_ts),
            "multiplier": float(settings.double_xp.multiplier),
        }
    return payload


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
# Depth I pure logic: no-XP lists, multipliers, announcements, admin maths
# ---------------------------------------------------------------------------

def is_no_xp(settings: LevelingSettings, *, channel_id: Any, role_ids: Any) -> bool:
    """True when the channel or any of the member's roles is on a No-XP list."""
    try:
        if int(channel_id or 0) in settings.no_xp_channel_ids:
            return True
    except (TypeError, ValueError):
        pass
    for role_id in role_ids or ():
        try:
            if int(role_id) in settings.no_xp_role_ids:
                return True
        except (TypeError, ValueError):
            continue
    return False


def base_multiplier(settings: LevelingSettings, *, channel_id: Any, role_ids: Any) -> float:
    """The precedence chain: channel, then highest matching role, then global."""
    try:
        channel_multiplier = settings.channel_multipliers.get(int(channel_id or 0))
    except (TypeError, ValueError):
        channel_multiplier = None
    if channel_multiplier is not None:
        return float(channel_multiplier)
    role_matches = []
    for role_id in role_ids or ():
        try:
            value = settings.role_multipliers.get(int(role_id))
        except (TypeError, ValueError):
            continue
        if value is not None:
            role_matches.append(float(value))
    if role_matches:
        return max(role_matches)
    return float(settings.global_multiplier)


def effective_multiplier(
    settings: LevelingSettings, *, channel_id: Any, role_ids: Any, now_ts: float,
) -> float:
    """Base chain, times the double-XP window multiplier while it is active."""
    result = base_multiplier(settings, channel_id=channel_id, role_ids=role_ids)
    window = settings.double_xp
    if window is not None and window.is_active(now_ts):
        result *= float(window.multiplier)
    return max(MULTIPLIER_MIN, min(MULTIPLIER_MAX * MULTIPLIER_MAX, result))


def scaled_award_amount(base_amount: int, multiplier: float) -> int:
    """Apply a multiplier to a base 15-25 roll; 0 means the award is empty."""
    return int(round(int(base_amount) * float(multiplier)))


def render_announce_message(
    settings: LevelingSettings, *, user_mention: str, level: int, server_name: str,
) -> str:
    template = settings.announce_message or DEFAULT_ANNOUNCE_TEMPLATE
    return (
        template.replace("{user}", str(user_mention))
        .replace("{level}", str(int(level)))
        .replace("{server}", str(server_name))
    )[:2000]


def xp_after_admin(xp: int, action: str, value: int) -> int:
    """New stored XP for an admin action. Pure; validates its inputs."""
    xp = max(0, int(xp))
    action = str(action or "").strip().lower()
    value = int(value)
    if action == "add":
        if not 1 <= value <= ADMIN_XP_MAX_AMOUNT:
            raise ValueError(f"Add an amount between 1 and {ADMIN_XP_MAX_AMOUNT} XP")
        return xp + value
    if action == "remove":
        if not 1 <= value <= ADMIN_XP_MAX_AMOUNT:
            raise ValueError(f"Remove an amount between 1 and {ADMIN_XP_MAX_AMOUNT} XP")
        return max(0, xp - value)
    if action == "set_level":
        if not 1 <= value <= ADMIN_MAX_SET_LEVEL:
            raise ValueError(f"Set a level between 1 and {ADMIN_MAX_SET_LEVEL}")
        return xp_for_level(value)
    if action == "reset":
        return 0
    raise ValueError(f"Unknown admin XP action: {action!r}")


# ---------------------------------------------------------------------------
# Award logic (pure core; the Postgres layer feeds it the stored row)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AwardResult:
    awarded: bool
    xp: int
    old_level: int
    new_level: int


def _apply_award_core(
    *, xp: int, last_award_at: Optional[datetime], opted_out: bool,
    amount: int, now: datetime, validate_range: bool,
) -> AwardResult:
    if validate_range and not XP_MIN <= int(amount) <= XP_MAX:
        raise ValueError(f"XP amount must be between {XP_MIN} and {XP_MAX}")
    if int(amount) < 0:
        raise ValueError("XP amount cannot be negative")
    old_level = level_for_xp(xp)
    if opted_out or int(amount) == 0:
        return AwardResult(False, int(xp), old_level, old_level)
    if last_award_at is not None:
        elapsed = (now - last_award_at).total_seconds()
        if elapsed < COOLDOWN_SECONDS:
            return AwardResult(False, int(xp), old_level, old_level)
    new_xp = int(xp) + int(amount)
    return AwardResult(True, new_xp, old_level, level_for_xp(new_xp))


def apply_award(
    *, xp: int, last_award_at: Optional[datetime], opted_out: bool,
    amount: int, now: datetime,
) -> AwardResult:
    """Apply one award to a stored row's values, enforcing the cooldown."""
    return _apply_award_core(
        xp=xp, last_award_at=last_award_at, opted_out=opted_out,
        amount=amount, now=now, validate_range=True,
    )


def apply_scaled_award(
    *, xp: int, last_award_at: Optional[datetime], opted_out: bool,
    amount: int, now: datetime,
) -> AwardResult:
    """Like :func:`apply_award` but for a multiplier-scaled amount (any >= 0)."""
    return _apply_award_core(
        xp=xp, last_award_at=last_award_at, opted_out=opted_out,
        amount=amount, now=now, validate_range=False,
    )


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
    multiplier: float = 1.0,
) -> AwardResult:
    guild_id, user_id = _validate_ids(guild_id, user_id)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    base = int(amount) if amount is not None else random.randint(XP_MIN, XP_MAX)
    row = _fetch_row_sync(guild_id, user_id, for_update=True)
    current = row or {"xp": 0, "last_award_at": None, "opted_out": False}
    if float(multiplier) == 1.0:
        result = apply_award(
            xp=current["xp"], last_award_at=current["last_award_at"],
            opted_out=current["opted_out"], amount=base, now=moment,
        )
    else:
        result = apply_scaled_award(
            xp=current["xp"], last_award_at=current["last_award_at"],
            opted_out=current["opted_out"],
            amount=scaled_award_amount(base, multiplier), now=moment,
        )
    if result.awarded:
        _save_row_sync(
            guild_id, user_id, xp=result.xp,
            last_award_at=moment, opted_out=current["opted_out"],
        )
    return result


def admin_adjust_xp_sync(guild_id: int, user_id: int, *, action: str, value: int = 0) -> dict[str, Any]:
    """Staff XP change (add / remove / set_level / reset) on one member.

    Bypasses the message cooldown by design (it is a correction tool, not
    an award) and preserves the member's cooldown stamp and opt-out flag.
    Returns the before/after XP and levels so callers can audit-log them.
    """
    guild_id, user_id = _validate_ids(guild_id, user_id)
    row = _fetch_row_sync(guild_id, user_id, for_update=True)
    current = row or {"xp": 0, "last_award_at": None, "opted_out": False}
    new_xp = xp_after_admin(current["xp"], action, value)
    _save_row_sync(
        guild_id, user_id, xp=new_xp,
        last_award_at=current["last_award_at"], opted_out=current["opted_out"],
    )
    return {
        "old_xp": int(current["xp"]), "new_xp": int(new_xp),
        "old_level": level_for_xp(current["xp"]), "new_level": level_for_xp(new_xp),
    }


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


async def admin_adjust_xp(guild_id: int, user_id: int, **kwargs: Any) -> dict[str, Any]:
    return await asyncio.to_thread(admin_adjust_xp_sync, guild_id, user_id, **kwargs)


async def leveling_ready() -> bool:
    return await asyncio.to_thread(leveling_ready_sync)


__all__ = [
    "ADMIN_MAX_SET_LEVEL", "ADMIN_XP_MAX_AMOUNT", "ANNOUNCE_MODES",
    "COOLDOWN_SECONDS", "DEFAULT_ANNOUNCE_TEMPLATE", "MULTIPLIER_MAX",
    "MULTIPLIER_MIN", "SETTINGS_KEY", "TABLE", "XP_MAX", "XP_MIN",
    "AwardResult", "DoubleXpWindow", "LevelingSettings", "LevelingUnavailable",
    "admin_adjust_xp", "admin_adjust_xp_sync", "apply_award",
    "apply_scaled_award", "award_message_xp", "base_multiplier",
    "effective_multiplier", "get_member", "is_no_xp", "leaderboard",
    "level_for_xp", "level_progress", "leveling_ready", "parse_settings",
    "rank_of", "render_announce_message", "rewards_due",
    "scaled_award_amount", "set_opt_out", "settings_from_config",
    "settings_payload", "sort_leaderboard", "xp_after_admin", "xp_for_level",
]
