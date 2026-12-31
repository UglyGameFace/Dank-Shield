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

Deepening Slice 4 (2026-12-31) adds, all optional and set at creation:
* **Bonus entries by role** — an entrant holding a bonus role counts
  extra times in the draw (their one entry row stays one row; the
  weight is applied at draw time from the roles they hold then).
* **Ignored roles** — a member holding any ignored role cannot enter,
  even if they also hold the required role.
* **Minimum Dank level** — entry requires at least that level in
  Dank's own leveling (nobody else in the competitor set can do
  this; it only exists because Dank has its own XP).
* **Winner role + winner DM** — winners can be granted a role and
  are DM'd their win (DM on by default; a closed DM is skipped
  quietly, the channel announcement still names them).
* **Scheduled start** — a giveaway can be created to start later;
  it sits in ``scheduled`` status (no entry message, no entries)
  until the worker claims the start, posts the entry message, and
  flips it to ``active``. Its end time counts from the start.
* Winners cap raised 20 -> 50 (Dyno parity).

Remainders R1 (2026-12-31) adds **edit-after-publish**: a manager can
change the prize, the winner count, or the end time of a giveaway
that has not been drawn yet (active or scheduled). Entries are never
touched by an edit. Every edit appends one entry to the giveaway's
``edit_history`` (JSONB list, newest last), which the panel shows.
An ended giveaway refuses edits — its winners are already drawn.
The edit is one conditional UPDATE under a row lock in the same
transaction, so it races safely with the draw worker's atomic
active -> ended claim: whichever lands first wins, and the other
side sees the new state. The end time lives on the same row the
worker reads for due draws, so an edited end time is picked up by
the existing worker — there is no second scheduler.
"""

import asyncio
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from .verification_reminder_postgres import _connect

GIVEAWAYS_TABLE = "public.dank_giveaways"
ENTRIES_TABLE = "public.dank_giveaway_entries"

MIN_WINNERS = 1
MAX_WINNERS = 50
MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 60 * 24 * 30  # 30 days
MAX_PRIZE_LENGTH = 200
MAX_BONUS_ENTRIES = 10
MAX_IGNORED_ROLES = 25
MAX_MIN_LEVEL = 1000
MAX_EDIT_HISTORY = 25

EDIT_ENDED_MESSAGE = (
    "This giveaway has already ended and its winners have been drawn, "
    "so it can't be edited. Start a new giveaway instead."
)

STATUS_ACTIVE = "active"
STATUS_ENDED = "ended"
STATUS_SCHEDULED = "scheduled"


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


def clean_role_ids(value: Any) -> tuple[int, ...]:
    """Parse a stored role-id list: positive ints, deduped, capped."""
    if not isinstance(value, (list, tuple)):
        return ()
    seen: list[int] = []
    for item in value:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in seen:
            seen.append(number)
        if len(seen) >= MAX_IGNORED_ROLES:
            break
    return tuple(seen)


def clean_bonus_entries(value: Any) -> dict[int, int]:
    """Parse the bonus-entries map (role id -> extra entries).

    Accepts the JSONB shape (string keys) or an in-memory dict with
    int keys. Extra entries are clamped to 1..MAX_BONUS_ENTRIES; a
    role with no positive bonus is dropped, never stored as noise.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else {}
        except ValueError:
            return {}
    if not isinstance(value, Mapping):
        return {}
    cleaned: dict[int, int] = {}
    for raw_role, raw_bonus in value.items():
        try:
            role_id = int(raw_role)
            bonus = int(raw_bonus)
        except (TypeError, ValueError):
            continue
        if role_id > 0 and bonus > 0:
            cleaned[role_id] = min(MAX_BONUS_ENTRIES, bonus)
    return cleaned


def clamp_min_level(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(MAX_MIN_LEVEL, number))


def clean_edit_history(value: Any) -> tuple[dict[str, Any], ...]:
    """Parse the stored edit-history list (JSONB or in-memory).

    Each entry keeps ``editor_id`` (int), ``edited_at`` (ISO text)
    and ``changes`` (list of plain-words change strings). Junk is
    dropped, never guessed at; the list is capped at the newest
    ``MAX_EDIT_HISTORY`` entries."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else []
        except ValueError:
            return ()
    if not isinstance(value, (list, tuple)):
        return ()
    cleaned: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        try:
            editor_id = int(item.get("editor_id") or 0)
        except (TypeError, ValueError):
            editor_id = 0
        changes = [str(c) for c in (item.get("changes") or []) if str(c).strip()]
        if not changes:
            continue
        cleaned.append({
            "editor_id": editor_id,
            "edited_at": str(item.get("edited_at") or ""),
            "changes": changes,
        })
    return tuple(cleaned[-MAX_EDIT_HISTORY:])


def _format_end(value: Any) -> str:
    return value.strftime("%b %d %H:%M UTC") if isinstance(value, datetime) else str(value or "")


@dataclass(frozen=True)
class EditPlan:
    allowed: bool
    message: str
    prize: str = ""
    winner_count: int = 0
    ends_at: Optional[datetime] = None
    changes: tuple[str, ...] = ()


def plan_giveaway_edit(
    giveaway: "Giveaway",
    *,
    prize: Any = None,
    winner_count: Any = None,
    ends_at: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> EditPlan:
    """Pure edit validation for one not-yet-drawn giveaway.

    ``None`` for a field means "leave it as it is". Anything invalid
    refuses the whole edit with a plain-words message and changes
    nothing — edits are never silently clamped. The winner count
    must stay within 1..MAX_WINNERS and never below the number of
    winners already drawn."""
    if giveaway.status == STATUS_ENDED:
        return EditPlan(False, EDIT_ENDED_MESSAGE)
    if giveaway.status not in (STATUS_ACTIVE, STATUS_SCHEDULED):
        return EditPlan(False, "This giveaway can't be edited in its current state.")
    moment = now or datetime.now(timezone.utc)
    changes: list[str] = []
    new_prize = giveaway.prize
    if prize is not None:
        cleaned = clean_prize(prize)
        if not cleaned:
            return EditPlan(False, "Give the giveaway a prize first — the prize can't be blank.")
        if cleaned != giveaway.prize:
            changes.append(f"Prize: {giveaway.prize} → {cleaned}")
            new_prize = cleaned
    new_winners = int(giveaway.winner_count)
    if winner_count is not None:
        parsed: Optional[int] = None
        if isinstance(winner_count, bool):
            parsed = None
        elif isinstance(winner_count, int):
            parsed = winner_count
        else:
            try:
                parsed = int(str(winner_count).strip())
            except (TypeError, ValueError):
                parsed = None
        if parsed is None or parsed < MIN_WINNERS or parsed > MAX_WINNERS:
            return EditPlan(False, f"The winner count must be a whole number between {MIN_WINNERS} and {MAX_WINNERS}. Nothing was changed.")
        if parsed < len(giveaway.winners):
            return EditPlan(False, f"The winner count can't go below the {len(giveaway.winners)} winner(s) already drawn. Nothing was changed.")
        if parsed != new_winners:
            changes.append(f"Winners: {new_winners} → {parsed}")
            new_winners = parsed
    new_ends = giveaway.ends_at
    if ends_at is not None:
        if giveaway.status == STATUS_SCHEDULED and giveaway.starts_at is not None and ends_at <= giveaway.starts_at:
            return EditPlan(False, "The new end time must be after this giveaway starts. Nothing was changed.")
        if giveaway.status == STATUS_ACTIVE and ends_at <= moment:
            return EditPlan(False, "The new end time must be in the future — give a time from now, like 30, 2h, or 1d. Nothing was changed.")
        if ends_at != giveaway.ends_at:
            changes.append(f"End time: {_format_end(giveaway.ends_at)} → {_format_end(ends_at)}")
            new_ends = ends_at
    if not changes:
        return EditPlan(False, "Nothing changed — change the prize, the winner count, or the time left first.")
    return EditPlan(True, "Giveaway updated.", prize=new_prize, winner_count=new_winners, ends_at=new_ends, changes=tuple(changes))


def entry_weight(bonus_entries: Mapping[int, int], member_role_ids: Sequence[int]) -> int:
    """Draw weight for one entrant: 1 + the bonuses of every bonus
    role they hold. Everyone always weighs at least 1."""
    roles = {int(r) for r in member_role_ids}
    return 1 + sum(int(bonus) for role_id, bonus in bonus_entries.items() if int(role_id) in roles)


# ---------------------------------------------------------------------------
# Entry rules (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EntryDecision:
    allowed: bool
    reason: str  # "entered" | "already_entered" | "bot" | "ended" | "missing_role" | "ignored_role" | "min_level" | "not_started" | "not_found"
    message: str


def entry_decision(
    *,
    status: Optional[str],
    is_bot: bool,
    required_role_id: int = 0,
    member_role_ids: Sequence[int] = (),
    already_entered: bool = False,
    ignored_role_ids: Sequence[int] = (),
    min_level: int = 0,
    member_level: Optional[int] = None,
) -> EntryDecision:
    """Pure guard chain for one Enter press (storage write comes after)."""
    if status is None:
        return EntryDecision(False, "not_found", "This giveaway could not be found.")
    if is_bot:
        return EntryDecision(False, "bot", "Bots can't enter giveaways.")
    if status == STATUS_SCHEDULED:
        return EntryDecision(False, "not_started", "This giveaway hasn't started yet.")
    if status != STATUS_ACTIVE:
        return EntryDecision(False, "ended", "This giveaway has ended.")
    roles = {int(r) for r in member_role_ids}
    if int(required_role_id or 0) and int(required_role_id) not in roles:
        return EntryDecision(False, "missing_role", "You need the required role to enter this giveaway.")
    if roles & {int(r) for r in ignored_role_ids}:
        return EntryDecision(False, "ignored_role", "A role you have is on this giveaway's ignored list, so you can't enter it.")
    if int(min_level or 0) > 0 and (member_level is None or int(member_level) < int(min_level)):
        return EntryDecision(False, "min_level", f"You need to be at least level {int(min_level)} in this server to enter this giveaway.")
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


def pick_winners_weighted(
    entry_user_ids: Sequence[int],
    winner_count: int,
    weights: Mapping[int, int],
    *,
    exclude: Sequence[int] = (),
    rng: random.Random | None = None,
) -> list[int]:
    """Weighted draw for bonus entries: each entrant's chance scales
    with their weight (1 + their bonus-role extras). Same reroll
    exclusion rule as :func:`pick_winners`. Sampling is without
    replacement — a member can still only win once per draw."""
    pool = list(dict.fromkeys(int(u) for u in entry_user_ids))
    count = clamp_winner_count(winner_count)
    excluded = {int(u) for u in exclude}
    if excluded:
        remaining = [u for u in pool if u not in excluded]
        if len(remaining) >= count:
            pool = remaining
    picker = rng or random.Random()
    winners: list[int] = []
    remaining = list(pool)
    while remaining and len(winners) < count:
        total = sum(max(1, int(weights.get(u, 1))) for u in remaining)
        pick = picker.uniform(0, total)
        upto = 0.0
        chosen = remaining[-1]
        for user_id in remaining:
            upto += max(1, int(weights.get(user_id, 1)))
            if pick <= upto:
                chosen = user_id
                break
        winners.append(chosen)
        remaining.remove(chosen)
    return winners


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
    ignored_role_ids: tuple[int, ...] = ()
    bonus_entries: Mapping[int, int] = field(default_factory=dict)
    winner_role_id: int = 0
    dm_winners: bool = True
    starts_at: Optional[datetime] = None
    min_level: int = 0
    edit_history: tuple[Mapping[str, Any], ...] = ()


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
        ignored_role_ids=clean_role_ids(row[13]),
        bonus_entries=clean_bonus_entries(row[14]),
        winner_role_id=int(row[15] or 0),
        dm_winners=row[16] is not False,
        starts_at=row[17],
        min_level=clamp_min_level(row[18]),
        edit_history=clean_edit_history(row[19]) if len(row) > 19 else (),
    )


_COLUMNS = (
    "giveaway_id, guild_id, channel_id, message_id, host_id, prize, "
    "winner_count, required_role_id, ends_at, status, winners, "
    "created_at, ended_at, ignored_role_ids, bonus_entries, "
    "winner_role_id, dm_winners, starts_at, min_level, edit_history"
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
    *,
    ignored_role_ids: Sequence[int] = (),
    bonus_entries: Mapping[int, int] | None = None,
    winner_role_id: int = 0,
    dm_winners: bool = True,
    starts_at: Optional[datetime] = None,
    min_level: int = 0,
) -> Giveaway:
    status = STATUS_SCHEDULED if starts_at is not None else STATUS_ACTIVE
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {GIVEAWAYS_TABLE} "
                "(guild_id, channel_id, host_id, prize, winner_count, required_role_id, ends_at, "
                "status, ignored_role_ids, bonus_entries, winner_role_id, dm_winners, starts_at, min_level) "
                f"values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning {_COLUMNS}",
                (int(guild_id), int(channel_id), int(host_id), clean_prize(prize),
                 clamp_winner_count(winner_count), int(required_role_id or 0), ends_at,
                 status, list(clean_role_ids(ignored_role_ids)),
                 json.dumps({str(k): v for k, v in clean_bonus_entries(bonus_entries or {}).items()}),
                 int(winner_role_id or 0), bool(dm_winners), starts_at,
                 clamp_min_level(min_level)),
            )
            return _row_to_giveaway(cur.fetchone())
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _due_starts_sync(now: datetime, limit: int = 25) -> list[Giveaway]:
    """Scheduled giveaways whose start time has arrived."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select {_COLUMNS} from {GIVEAWAYS_TABLE} "
                "where status=%s and starts_at is not null and starts_at <= %s "
                "order by starts_at asc limit %s",
                (STATUS_SCHEDULED, now, int(limit)),
            )
            return [_row_to_giveaway(row) for row in cur.fetchall()]
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


def _claim_start_sync(giveaway_id: int) -> Optional[Giveaway]:
    """Atomically claim a scheduled giveaway's start: scheduled ->
    active. Only the claiming caller posts the entry message, so the
    worker and a startup reconcile can never start it twice."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {GIVEAWAYS_TABLE} set status=%s "
                f"where giveaway_id=%s and status=%s returning {_COLUMNS}",
                (STATUS_ACTIVE, int(giveaway_id), STATUS_SCHEDULED),
            )
            row = cur.fetchone()
            return _row_to_giveaway(row) if row is not None else None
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


@dataclass(frozen=True)
class EditResult:
    giveaway: Optional[Giveaway]
    edited: bool
    message: str


def _edit_giveaway_sync(
    giveaway_id: int,
    *,
    editor_id: int,
    prize: Any = None,
    winner_count: Any = None,
    duration_minutes: Any = None,
    now: Optional[datetime] = None,
) -> EditResult:
    """Apply one edit to a not-yet-drawn giveaway, atomically.

    The row is locked (``for update``) and re-checked inside the
    transaction, then written with a conditional UPDATE that still
    requires a not-drawn status — so an edit can never land on a
    giveaway the draw worker has just claimed, and the worker (which
    reads ``ends_at`` from this same row on its next pass) is the
    only scheduler involved. Entries are never touched."""
    moment = now or datetime.now(timezone.utc)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select {_COLUMNS} from {GIVEAWAYS_TABLE} where giveaway_id=%s for update",
                (int(giveaway_id),),
            )
            row = cur.fetchone()
            if row is None:
                return EditResult(None, False, "This giveaway could not be found.")
            current = _row_to_giveaway(row)
            ends_at: Optional[datetime] = None
            if duration_minutes is not None:
                try:
                    minutes = int(duration_minutes)
                except (TypeError, ValueError):
                    minutes = 0
                if minutes < MIN_DURATION_MINUTES or minutes > MAX_DURATION_MINUTES:
                    return EditResult(current, False, "The time left must be between 1 minute and 30 days — like 30, 2h, or 1d. Nothing was changed.")
                base = current.starts_at if (current.status == STATUS_SCHEDULED and current.starts_at is not None) else moment
                ends_at = base + timedelta(minutes=minutes)
            plan = plan_giveaway_edit(current, prize=prize, winner_count=winner_count, ends_at=ends_at, now=moment)
            if not plan.allowed:
                return EditResult(current, False, plan.message)
            entry = {
                "editor_id": int(editor_id),
                "edited_at": moment.isoformat(),
                "changes": list(plan.changes),
            }
            history = [dict(item) for item in current.edit_history] + [entry]
            history = history[-MAX_EDIT_HISTORY:]
            cur.execute(
                f"update {GIVEAWAYS_TABLE} set prize=%s, winner_count=%s, ends_at=%s, edit_history=%s::jsonb "
                f"where giveaway_id=%s and status in (%s, %s) returning {_COLUMNS}",
                (plan.prize, plan.winner_count, plan.ends_at, json.dumps(history),
                 int(giveaway_id), STATUS_ACTIVE, STATUS_SCHEDULED),
            )
            updated = cur.fetchone()
            if updated is None:  # the draw claimed it first
                return EditResult(current, False, EDIT_ENDED_MESSAGE)
            return EditResult(_row_to_giveaway(updated), True, plan.message)
    except GiveawayUnavailable:
        raise
    except Exception as exc:
        raise GiveawayUnavailable("giveaway storage not ready") from exc


async def create_giveaway(
    guild_id: int, channel_id: int, host_id: int, prize: str,
    winner_count: int, required_role_id: int, ends_at: datetime,
    **extras: Any,
) -> Giveaway:
    return await asyncio.to_thread(
        _create_giveaway_sync, _validate_guild(guild_id), int(channel_id), int(host_id),
        prize, winner_count, int(required_role_id or 0), ends_at, **extras,
    )


async def due_starts(now: Optional[datetime] = None, limit: int = 25) -> list[Giveaway]:
    return await asyncio.to_thread(_due_starts_sync, now or datetime.now(timezone.utc), int(limit))


async def claim_start(giveaway_id: int) -> Optional[Giveaway]:
    return await asyncio.to_thread(_claim_start_sync, int(giveaway_id))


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


async def edit_giveaway(
    giveaway_id: int,
    *,
    editor_id: int,
    prize: Any = None,
    winner_count: Any = None,
    duration_minutes: Any = None,
    now: Optional[datetime] = None,
) -> EditResult:
    return await asyncio.to_thread(
        _edit_giveaway_sync, int(giveaway_id), editor_id=int(editor_id),
        prize=prize, winner_count=winner_count,
        duration_minutes=duration_minutes, now=now,
    )


def ends_at_from_now(minutes: int, *, now: Optional[datetime] = None) -> datetime:
    base = now or datetime.now(timezone.utc)
    return base + timedelta(minutes=max(MIN_DURATION_MINUTES, min(MAX_DURATION_MINUTES, int(minutes))))


__all__ = [
    "ENTRIES_TABLE", "GIVEAWAYS_TABLE", "MAX_BONUS_ENTRIES",
    "MAX_DURATION_MINUTES", "MAX_IGNORED_ROLES", "MAX_MIN_LEVEL",
    "MAX_PRIZE_LENGTH",
    "MAX_WINNERS", "MIN_DURATION_MINUTES", "MIN_WINNERS", "STATUS_ACTIVE",
    "STATUS_ENDED", "STATUS_SCHEDULED", "EDIT_ENDED_MESSAGE", "EditPlan",
    "EditResult", "EntryDecision", "Giveaway",
    "GiveawayUnavailable",
    "add_entry", "claim_start", "clean_bonus_entries", "clean_edit_history",
    "clean_prize",
    "clean_role_ids", "clamp_min_level", "clamp_winner_count", "count_entries",
    "create_giveaway", "due_giveaways", "due_starts", "edit_giveaway",
    "ends_at_from_now",
    "entry_decision", "entry_weight",
    "finish_giveaway", "get_giveaway", "giveaways_ready_sync", "has_entry",
    "list_entries", "list_giveaways", "parse_duration_minutes", "parse_role_id",
    "plan_giveaway_edit",
    "pick_winners", "pick_winners_weighted", "replace_winners", "set_message_id",
]
