from __future__ import annotations

"""Giveaways: validation, entry rules, drawing, and storage (G7).

Giveaways and entries live in two new PostgreSQL tables,
``public.dank_giveaways`` and ``public.dank_giveaway_entries`` (see
``postgres/migrations/202612300005_giveaways.sql``), reached through
the shared ``verification_reminder_postgres._connect`` helper exactly
like the leveling / social-alerts / analytics / starboard ledgers.
Sync cores are wrapped in ``asyncio.to_thread``. A missing table
raises :class:`GiveawayUnavailable`; callers create and enter nothing
in that case (fail closed, never guess).

Rules (boringly simple, and stated in the panel copy):
* One entry per member per giveaway — the entries table's primary key
  plus an atomic ``INSERT ... ON CONFLICT DO NOTHING`` enforces it.
* Bots can never enter.
* If the giveaway names a required role, only members holding that
  role can enter.
* A draw picks winners at random from the entries only. Ending a
  giveaway is an atomic active -> ended claim, so the timed worker,
  an end-early press, and a startup reconcile can never draw twice.
* Reroll draws a fresh set of winners from the same entries. The
  previous winners are left out when enough other entries remain to
  fill every winner slot; if there are not enough other entries,
  previous winners stay in the draw (stated in the panel copy).
"""

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from .verification_reminder_postgres import _connect

GIVEAWAYS_TABLE = "public.dank_giveaways"
ENTRIES_TABLE = "public.dank_giveaway_entries"

MIN_WINNERS = 1
MAX_WINNERS = 20
MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 60 * 24 * 30  # 30 days
MAX_PRIZE_LENGTH = 200

STATUS_ACTIVE = "active"
STATUS_ENDED = "ended"


class GiveawayUnavailable(RuntimeError):
    """The giveaway tables are missing/unreachable; do nothing."""


# ---------------------------------------------------------------------------
# Pure validation + parsing
# ---------------------------------------------------------------------------

def clamp_winner_count(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return MIN_WINNERS
    return max(MIN_WINNERS, min(MAX_WINNERS, number))


def clean_prize(value: Any) -> str:
    return str(value or "").strip()[:MAX_PRIZE_LENGTH]


def parse_duration_minutes(value: Any) -> Optional[int]:
    """Parse a duration into minutes, or None when it does not parse.

    Accepts a plain number (minutes) or a number with one suffix:
    ``m`` minutes, ``h`` hours, ``d`` days — e.g. ``90``, ``2h``,
    ``1d``. The result is clamped to 1 minute .. 30 days.
    """
    text = str(value or "").strip().lower().replace(" ", "")
    if not text:
        return None
    multiplier = 1
    if text.endswith("d"):
        multiplier = 60 * 24
        text = text[:-1]
    elif text.endswith("h"):
        multiplier = 60
        text = text[:-1]
    elif text.endswith("m"):
        text = text[:-1]
    try:
        number = int(text)
    except (TypeError, ValueError):
        return None
    minutes = number * multiplier
    if number <= 0:
        return None
    return max(MIN_DURATION_MINUTES, min(MAX_DURATION_MINUTES, minutes))


def parse_role_id(value: Any) -> Optional[int]:
    """Parse an optional required-role id: blank -> 0, digits -> id,
    anything else -> None (invalid)."""
    text = str(value or "").strip()
    if not text:
        return 0
    if text.startswith("<@&") and text.endswith(">"):
        text = text[3:-1]
    try:
        role_id = int(text)
    except (TypeError, ValueError):
        return None
    return role_id if role_id > 0 else None


# ---------------------------------------------------------------------------
# Entry rules (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EntryDecision:
    allowed: bool
    reason: str  # "entered" | "already_entered" | "bot" | "ended" | "missing_role" | "not_found"
    message: str


def entry_decision(
    *,
    status: Optional[str],
    is_bot: bool,
    required_role_id: int = 0,
    member_role_ids: Sequence[int] = (),
    already_entered: bool = False,
) -> EntryDecision:
    """Pure guard chain for one Enter press (storage write comes after)."""
    if status is None:
        return EntryDecision(False, "not_found", "This giveaway could not be found.")
    if is_bot:
        return EntryDecision(False, "bot", "Bots can't enter giveaways.")
    if status != STATUS_ACTIVE:
        return EntryDecision(False, "ended", "This giveaway has ended.")
    if int(required_role_id or 0) and int(required_role_id) not in {int(r) for r in member_role_ids}:
        return EntryDecision(False, "missing_role", "You need the required role to enter this giveaway.")
    if already_entered:
        return EntryDecision(False, "already_entered", "You're already entered in this giveaway.")
    return EntryDecision(True, "entered", "You're in! You're entered in this giveaway.")


# ---------------------------------------------------------------------------
# Drawing (pure)
# ---------------------------------------------------------------------------

def pick_winners(
    entry_user_ids: Sequence[int],
    winner_count: int,
    *,
    exclude: Sequence[int] = (),
    rng: random.Random | None = None,
) -> list[int]:
    """Pick up to ``winner_count`` winners at random from the entries.

    ``exclude`` (the previous winners, on a reroll) is left out when
    the remaining entries can still fill every winner slot; otherwise
    everyone stays in the draw. Entries are de-duplicated first, so a
    winner is never drawn twice in one draw.
    """
    pool = list(dict.fromkeys(int(u) for u in entry_user_ids))
    count = clamp_winner_count(winner_count)
    excluded = {int(u) for u in exclude}
    if excluded:
        remaining = [u for u in pool if u not in excluded]
        if len(remaining) >= count:
            pool = remaining
    if not pool:
        return []
    picker = rng or random.Random()
    return picker.sample(pool, min(count, len(pool)))


# ---------------------------------------------------------------------------
# Row shape
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Giveaway:
    giveaway_id: int
    guild_id: int
    channel_id: int = 0
    message_id: int = 0
    host_id: int = 0
    prize: str = ""
    winner_count: int = 1
    required_role_id: int = 0
    ends_at: Optional[datetime] = None
    status: str = STATUS_ACTIVE
    winners: tuple[int, ...] = ()
    created_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None


def _row_to_giveaway(row: Any) -> Giveaway:
    return Giveaway(
        giveaway_id=int(row[0]),
        guild_id=int(row[1]),
        channel_id=int(row[2] or 0),
        message_id=int(row[3] or 0),
        host_id=int(row[4] or 0),
        prize=str(row[5] or ""),
        winner_count=clamp_winner_count(row[6]),
        required_role_id=int(row[7] or 0),
        ends_at=row[8],
        status=str(row[9] or STATUS_ACTIVE),
        winners=tuple(int(w) for w in (row[10] or ())),
        created_at=row[11],
        ended_at=row[12],
    )


_COLUMNS = (
    "giveaway_id, guild_id, channel_id, message_id, host_id, prize, "
    "winner_count, required_role_id, ends_at, status, winners, "
    "created_at, ended_at"
)


# ---------------------------------------------------------------------------
# Postgres storage (sync cores + async wrappers; module-level seams so
# tests can substitute an in-memory store at the runtime layer)
# ---------------------------------------------------------------------------

def _validate_guild(guild_id: Any) -> int:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    return guild_id


def giveaways_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            for table in (GIVEAWAYS_TABLE, ENTRIES_TABLE):
                cur.execute(
                    "select has_table_privilege(current_user, %s, 'SELECT') "
                    "and has_table_privilege(current_user, %s, 'INSERT') "
                    "and has_table_privilege(current_user, %s, 'UPDATE')",
                    (table, table, table),
                )
                row = cur.fetchone()
                if not (row and row[0] is True):
                    return False
            return True
    except Exception:
        return False


def _create_giveaway_sync(
    guild_id: int, channel_id: int, host_id: int, prize: str,
    winner_count: int, required_role_id: int, ends_at: datetime,
) -> Giveaway:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {GIVEAWAYS_TABLE} "
                "(guild_id, channel_id, host_id, prize, winner_count, required_role_id, ends_at) "
                f"values (%s, %s, %s, %s, %s, %s, %s) returning {_COLUMNS}",
                (int(guild_id), int(channel_id), int(host_id), clean_prize(prize),
                 clamp_winner_count(winner_count), int(required_role_id or 0), ends_at),
            )
            return _row_to_giveaway(cur.fetchone())
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _set_message_sync(giveaway_id: int, message_id: int) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {GIVEAWAYS_TABLE} set message_id=%s where giveaway_id=%s",
                (int(message_id), int(giveaway_id)),
            )
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _get_giveaway_sync(giveaway_id: int) -> Optional[Giveaway]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select {_COLUMNS} from {GIVEAWAYS_TABLE} where giveaway_id=%s",
                (int(giveaway_id),),
            )
            row = cur.fetchone()
            return _row_to_giveaway(row) if row is not None else None
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _list_giveaways_sync(guild_id: int, status: Optional[str], limit: int) -> list[Giveaway]:
    try:
        with _connect() as db, db.cursor() as cur:
            if status:
                cur.execute(
                    f"select {_COLUMNS} from {GIVEAWAYS_TABLE} "
                    "where guild_id=%s and status=%s order by giveaway_id desc limit %s",
                    (int(guild_id), str(status), int(limit)),
                )
            else:
                cur.execute(
                    f"select {_COLUMNS} from {GIVEAWAYS_TABLE} "
                    "where guild_id=%s order by giveaway_id desc limit %s",
                    (int(guild_id), int(limit)),
                )
            return [_row_to_giveaway(row) for row in cur.fetchall()]
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _due_giveaways_sync(now: datetime, limit: int = 25) -> list[Giveaway]:
    """Active giveaways whose end time has passed — the timed draw and
    the startup reconcile both read exactly this list, so a giveaway
    that ended while the bot was down is drawn, never lost."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select {_COLUMNS} from {GIVEAWAYS_TABLE} "
                "where status=%s and ends_at <= %s order by ends_at asc limit %s",
                (STATUS_ACTIVE, now, int(limit)),
            )
            return [_row_to_giveaway(row) for row in cur.fetchall()]
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _add_entry_sync(giveaway_id: int, guild_id: int, user_id: int) -> bool:
    """Atomically add one entry; True only for the first entry."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {ENTRIES_TABLE} (giveaway_id, guild_id, user_id) "
                "values (%s, %s, %s) on conflict (giveaway_id, user_id) do nothing",
                (int(giveaway_id), int(guild_id), int(user_id)),
            )
            return int(cur.rowcount or 0) > 0
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _has_entry_sync(giveaway_id: int, user_id: int) -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select 1 from {ENTRIES_TABLE} where giveaway_id=%s and user_id=%s",
                (int(giveaway_id), int(user_id)),
            )
            return cur.fetchone() is not None
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _list_entries_sync(giveaway_id: int) -> list[int]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select user_id from {ENTRIES_TABLE} where giveaway_id=%s order by entered_at asc",
                (int(giveaway_id),),
            )
            return [int(row[0]) for row in cur.fetchall()]
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _count_entries_sync(giveaway_id: int) -> int:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select count(*) from {ENTRIES_TABLE} where giveaway_id=%s",
                (int(giveaway_id),),
            )
            row = cur.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _finish_giveaway_sync(giveaway_id: int, winners: Sequence[int]) -> Optional[Giveaway]:
    """Atomically claim the draw: active -> ended with the winners.

    Returns the finished giveaway for the one caller that won the
    claim, or None when the giveaway was already ended (by the timed
    worker, an end-early press, or a startup reconcile)."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {GIVEAWAYS_TABLE} set status=%s, winners=%s, ended_at=now() "
                f"where giveaway_id=%s and status=%s returning {_COLUMNS}",
                (STATUS_ENDED, [int(w) for w in winners], int(giveaway_id), STATUS_ACTIVE),
            )
            row = cur.fetchone()
            return _row_to_giveaway(row) if row is not None else None
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _replace_winners_sync(giveaway_id: int, winners: Sequence[int]) -> Optional[Giveaway]:
    """Reroll: replace the winners of an already-ended giveaway."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {GIVEAWAYS_TABLE} set winners=%s "
                f"where giveaway_id=%s and status=%s returning {_COLUMNS}",
                ([int(w) for w in winners], int(giveaway_id), STATUS_ENDED),
            )
            row = cur.fetchone()
            return _row_to_giveaway(row) if row is not None else None
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


async def create_giveaway(
    guild_id: int, channel_id: int, host_id: int, prize: str,
    winner_count: int, required_role_id: int, ends_at: datetime,
) -> Giveaway:
    return await asyncio.to_thread(
        _create_giveaway_sync, _validate_guild(guild_id), int(channel_id), int(host_id),
        prize, winner_count, int(required_role_id or 0), ends_at,
    )


async def set_message_id(giveaway_id: int, message_id: int) -> None:
    await asyncio.to_thread(_set_message_sync, int(giveaway_id), int(message_id))


async def get_giveaway(giveaway_id: int) -> Optional[Giveaway]:
    return await asyncio.to_thread(_get_giveaway_sync, int(giveaway_id))


async def list_giveaways(guild_id: int, status: Optional[str] = None, limit: int = 10) -> list[Giveaway]:
    return await asyncio.to_thread(_list_giveaways_sync, _validate_guild(guild_id), status, int(limit))


async def due_giveaways(now: Optional[datetime] = None, limit: int = 25) -> list[Giveaway]:
    return await asyncio.to_thread(_due_giveaways_sync, now or datetime.now(timezone.utc), int(limit))


async def add_entry(giveaway_id: int, guild_id: int, user_id: int) -> bool:
    return await asyncio.to_thread(_add_entry_sync, int(giveaway_id), _validate_guild(guild_id), int(user_id))


async def has_entry(giveaway_id: int, user_id: int) -> bool:
    return await asyncio.to_thread(_has_entry_sync, int(giveaway_id), int(user_id))


async def list_entries(giveaway_id: int) -> list[int]:
    return await asyncio.to_thread(_list_entries_sync, int(giveaway_id))


async def count_entries(giveaway_id: int) -> int:
    return await asyncio.to_thread(_count_entries_sync, int(giveaway_id))


async def finish_giveaway(giveaway_id: int, winners: Sequence[int]) -> Optional[Giveaway]:
    return await asyncio.to_thread(_finish_giveaway_sync, int(giveaway_id), list(winners))


async def replace_winners(giveaway_id: int, winners: Sequence[int]) -> Optional[Giveaway]:
    return await asyncio.to_thread(_replace_winners_sync, int(giveaway_id), list(winners))


def ends_at_from_now(minutes: int, *, now: Optional[datetime] = None) -> datetime:
    base = now or datetime.now(timezone.utc)
    return base + timedelta(minutes=max(MIN_DURATION_MINUTES, min(MAX_DURATION_MINUTES, int(minutes))))


__all__ = [
    "ENTRIES_TABLE", "GIVEAWAYS_TABLE", "MAX_DURATION_MINUTES", "MAX_PRIZE_LENGTH",
    "MAX_WINNERS", "MIN_DURATION_MINUTES", "MIN_WINNERS", "STATUS_ACTIVE",
    "STATUS_ENDED", "EntryDecision", "Giveaway", "GiveawayUnavailable",
    "add_entry", "clean_prize", "clamp_winner_count", "count_entries",
    "create_giveaway", "due_giveaways", "ends_at_from_now", "entry_decision",
    "finish_giveaway", "get_giveaway", "giveaways_ready_sync", "has_entry",
    "list_entries", "list_giveaways", "parse_duration_minutes", "parse_role_id",
    "pick_winners", "replace_winners", "set_message_id",
]
