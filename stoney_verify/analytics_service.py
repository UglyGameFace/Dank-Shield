from __future__ import annotations

"""Historical analytics: daily aggregates per guild (G5).

What is counted, from the day this feature goes live (no backfill —
Discord history backfill is out of scope and the panel says so):

* messages — total per guild per day, and per channel per day;
* joins and leaves — per guild per day;
* messages per hour of day — for "busiest times".

Voice minutes are NOT counted by this slice. There is no generic
voice-activity hook in the codebase (voice state is owned by toke
sessions and live captions — the leveling slice reached the same
conclusion), so this slice ships message/join/leave aggregates and
does not bolt a parallel voice tracker onto a session feature.
Voice minutes DO arrive with the deepening voice sweep (Slice 6):
the shared voice tracker credits whole minutes into
``dank_analytics_voice_daily`` (per guild/day/channel/member) via
:func:`add_voice_minutes`; the message/join/leave aggregates above
stay exactly as they were.

Deepening Slice 5 (2026-12-31) adds: lookback windows beyond 30 days
(90 / 365 / all — the aggregates were always kept indefinitely, this
is panel windows only), a per-member daily aggregate
(``dank_analytics_member_daily``, rolled up from the ledger exactly
like the channel rows) so the panel can show top members, a
per-channel history view (the daily table was already per-channel;
this is a view over it), and an hour x weekday heatmap (the hourly
rows carry their day, so the weekday is derivable — no new storage).
Member counting needs the message author's id, so the ledger gains
an additive ``user_id`` column; events recorded before it existed
carry 0 and are left out of member totals — the panel says member
counts start when this shipped, never backfilled or guessed.

How counting works (idempotent by construction):

1. Each event is recorded once in ``dank_analytics_events`` under a
   unique ``event_key`` (the Discord message id for messages;
   guild+member+second for joins/leaves) with
   ``INSERT ... ON CONFLICT DO NOTHING`` — the same event can never
   be recorded twice, even across restarts or duplicate deliveries.
2. A *rollup* recomputes one guild-day's rows in
   ``dank_analytics_daily`` / ``dank_analytics_hourly`` from the
   ledger and replaces them with absolute values. Re-running a
   day's rollup therefore changes nothing twice. A day with no
   ledger events is left untouched, so rolling up an old day after
   its events were pruned can never erase its aggregates.

Storage is three new PostgreSQL tables (see
``postgres/migrations/202612300003_historical_analytics.sql``),
reached through the shared ``verification_reminder_postgres._connect``
helper exactly like the leveling and social-alerts ledgers. Sync
cores are wrapped in ``asyncio.to_thread``. A missing table raises
:class:`AnalyticsUnavailable`; callers count nothing in that case
(fail closed, never guess). Days and hours are UTC.

Per-day aggregate rows are tiny and kept indefinitely (the
``data_lifecycle.json`` entry says the same). The raw event ledger
is the rollup's source material; operators may prune ledger rows
older than a year — a pruned day's already-rolled-up aggregates stay,
because rollup never touches a day that has no events left.
"""

import asyncio
import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional

from .verification_reminder_postgres import _connect

EVENTS_TABLE = "public.dank_analytics_events"
DAILY_TABLE = "public.dank_analytics_daily"
HOURLY_TABLE = "public.dank_analytics_hourly"
MEMBER_DAILY_TABLE = "public.dank_analytics_member_daily"
VOICE_DAILY_TABLE = "public.dank_analytics_voice_daily"
GUILD_CHANNEL = 0  # channel_id of the guild-level daily row (joins/leaves)
KIND_MESSAGE = "message"
KIND_JOIN = "join"
KIND_LEAVE = "leave"
EMPTY_STATE_TEXT = "Not enough data yet — check back tomorrow."


class AnalyticsUnavailable(RuntimeError):
    """The analytics tables are missing/unreachable; count nothing."""


# ---------------------------------------------------------------------------
# Event keys + pure aggregation math
# ---------------------------------------------------------------------------

def message_event_key(message_id: Any) -> str:
    return f"m:{int(message_id)}"


def member_event_key(kind: str, guild_id: Any, user_id: Any, when: datetime) -> str:
    stamp = int(when.astimezone(timezone.utc).timestamp())
    return f"{str(kind)[:1]}:{int(guild_id)}:{int(user_id)}:{stamp}"


@dataclass(frozen=True)
class AnalyticsEvent:
    event_key: str
    guild_id: int
    channel_id: int
    kind: str
    day: date
    hour: int
    user_id: int = 0


def event_from_message(message_id: Any, guild_id: Any, channel_id: Any, when: datetime, user_id: Any = 0) -> AnalyticsEvent:
    when = when.astimezone(timezone.utc)
    return AnalyticsEvent(
        event_key=message_event_key(message_id),
        guild_id=int(guild_id), channel_id=int(channel_id or 0),
        kind=KIND_MESSAGE, day=when.date(), hour=int(when.hour),
        user_id=int(user_id or 0),
    )


def event_from_member(kind: str, guild_id: Any, user_id: Any, when: datetime) -> AnalyticsEvent:
    when = when.astimezone(timezone.utc)
    return AnalyticsEvent(
        event_key=member_event_key(kind, guild_id, user_id, when),
        guild_id=int(guild_id), channel_id=GUILD_CHANNEL,
        kind=str(kind), day=when.date(), hour=int(when.hour),
        user_id=int(user_id or 0),
    )


@dataclass
class Rollup:
    """Absolute aggregates for one guild-day, computed from events."""

    daily: dict[int, dict[str, int]] = field(default_factory=dict)  # channel_id -> counts
    hourly: dict[int, int] = field(default_factory=dict)  # hour -> messages
    members: dict[int, int] = field(default_factory=dict)  # user_id -> messages (author known only)


def aggregate_events(events: Iterable[Mapping[str, Any]]) -> Rollup:
    """Pure: fold event rows into per-channel and per-hour counts."""
    rollup = Rollup()
    for event in events:
        kind = str(event.get("kind") or "")
        channel_id = int(event.get("channel_id") or 0)
        if kind == KIND_MESSAGE:
            row = rollup.daily.setdefault(channel_id, {"messages": 0, "joins": 0, "leaves": 0})
            row["messages"] += 1
            hour = int(event.get("hour") or 0)
            rollup.hourly[hour] = rollup.hourly.get(hour, 0) + 1
            user_id = int(event.get("user_id") or 0)
            if user_id:
                rollup.members[user_id] = rollup.members.get(user_id, 0) + 1
        elif kind in (KIND_JOIN, KIND_LEAVE):
            row = rollup.daily.setdefault(GUILD_CHANNEL, {"messages": 0, "joins": 0, "leaves": 0})
            row["joins" if kind == KIND_JOIN else "leaves"] += 1
    return rollup


# ---------------------------------------------------------------------------
# Summary math (pure; the panel words these, it never shows raw tables)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AnalyticsSummary:
    days_with_data: int
    total_messages: int
    joins: int
    leaves: int
    top_channels: tuple[tuple[int, int], ...]  # (channel_id, messages), busiest first
    busiest_hour: Optional[int]
    busiest_weekday: Optional[str]

    @property
    def net_growth(self) -> int:
        return int(self.joins) - int(self.leaves)

    @property
    def has_data(self) -> bool:
        return self.days_with_data > 0


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def summarize(daily_rows: Iterable[Mapping[str, Any]], hourly_rows: Iterable[Mapping[str, Any]]) -> AnalyticsSummary:
    """Pure: plain-numbers summary over already-fetched aggregate rows."""
    total_messages = 0
    joins = 0
    leaves = 0
    days: set[Any] = set()
    per_channel: dict[int, int] = {}
    per_weekday: dict[int, int] = {}
    for row in daily_rows:
        day = row.get("day")
        if day is not None:
            days.add(day)
        channel_id = int(row.get("channel_id") or 0)
        messages = int(row.get("messages") or 0)
        if channel_id == GUILD_CHANNEL:
            joins += int(row.get("joins") or 0)
            leaves += int(row.get("leaves") or 0)
        else:
            total_messages += messages
            if messages:
                per_channel[channel_id] = per_channel.get(channel_id, 0) + messages
                if isinstance(day, date):
                    per_weekday[day.weekday()] = per_weekday.get(day.weekday(), 0) + messages
    busiest_hour: Optional[int] = None
    best = 0
    for row in hourly_rows:
        messages = int(row.get("messages") or 0)
        if messages > best:
            best = messages
            busiest_hour = int(row.get("hour") or 0)
    top = tuple(sorted(per_channel.items(), key=lambda item: (-item[1], item[0]))[:5])
    busiest_weekday = None
    if per_weekday:
        busiest_weekday = _WEEKDAYS[max(per_weekday.items(), key=lambda item: (item[1], -item[0]))[0]]
    return AnalyticsSummary(
        days_with_data=len(days), total_messages=total_messages,
        joins=joins, leaves=leaves, top_channels=top,
        busiest_hour=busiest_hour, busiest_weekday=busiest_weekday,
    )


def dead_channels(
    channel_ids: Iterable[int],
    daily_rows: Iterable[Mapping[str, Any]],
    *,
    today: date,
    quiet_days: int = 7,
) -> list[int]:
    """Pure: channels with no messages in the last ``quiet_days`` days.

    A channel that has never had a counted message counts as dead —
    analytics only started when this feature went live, and the panel
    words it that way.
    """
    cutoff = today - timedelta(days=max(1, int(quiet_days)))
    active: set[int] = set()
    for row in daily_rows:
        channel_id = int(row.get("channel_id") or 0)
        day = row.get("day")
        if channel_id and int(row.get("messages") or 0) > 0 and isinstance(day, date) and day > cutoff:
            active.add(channel_id)
    return [int(cid) for cid in channel_ids if int(cid) not in active]


def summarize_members(member_rows: Iterable[Mapping[str, Any]], *, limit: int = 10) -> tuple[tuple[int, int], ...]:
    """Pure: top members by messages over already-fetched member rows."""
    per_member: dict[int, int] = {}
    for row in member_rows:
        user_id = int(row.get("user_id") or 0)
        messages = int(row.get("messages") or 0)
        if user_id and messages:
            per_member[user_id] = per_member.get(user_id, 0) + messages
    return tuple(sorted(per_member.items(), key=lambda item: (-item[1], item[0]))[: max(1, int(limit))])


def channel_history(daily_rows: Iterable[Mapping[str, Any]], channel_id: int, *, today: date, recent_days: int = 7) -> dict[str, Any]:
    """Pure: one channel's story over the fetched window — total,
    active days, its busiest day, and the last ``recent_days`` days
    day by day (days with no row count as 0)."""
    total = 0
    active_days = 0
    best_day: Optional[date] = None
    best_count = 0
    per_day: dict[date, int] = {}
    for row in daily_rows:
        if int(row.get("channel_id") or 0) != int(channel_id):
            continue
        messages = int(row.get("messages") or 0)
        day = row.get("day")
        total += messages
        if messages > 0:
            active_days += 1
            if isinstance(day, date):
                per_day[day] = per_day.get(day, 0) + messages
                if messages > best_count:
                    best_count = messages
                    best_day = day
    recent = []
    for offset in range(max(1, int(recent_days)) - 1, -1, -1):
        day = today - timedelta(days=offset)
        recent.append((day, per_day.get(day, 0)))
    return {
        "total": total, "active_days": active_days,
        "best_day": best_day, "best_count": best_count, "recent": recent,
    }


_HEAT_GLYPHS = " ·▂▅█"


def heatmap_grid(hourly_rows: Iterable[Mapping[str, Any]]) -> list[list[int]]:
    """Pure: 7 rows (Monday..Sunday) x 24 hours of message counts."""
    grid = [[0] * 24 for _ in range(7)]
    for row in hourly_rows:
        day = row.get("day")
        if not isinstance(day, date):
            continue
        hour = int(row.get("hour") or 0)
        if 0 <= hour < 24:
            grid[day.weekday()][hour] += int(row.get("messages") or 0)
    return grid


def render_heatmap(hourly_rows: Iterable[Mapping[str, Any]]) -> str:
    """Pure: the heatmap as plain text rows for a code block.

    Each row is a weekday, each column an hour (UTC); the block
    characters get fuller as the hour gets busier."""
    grid = heatmap_grid(hourly_rows)
    peak = max((max(row) for row in grid), default=0)
    lines = ["     0     6     12    18"]
    for weekday, row in enumerate(grid):
        cells = ""
        for count in row:
            if not peak or count <= 0:
                cells += _HEAT_GLYPHS[0] if count <= 0 else _HEAT_GLYPHS[1]
            else:
                level = 1 + min(3, int(count / peak * 3.999))
                cells += _HEAT_GLYPHS[level]
        lines.append(f"{_WEEKDAYS[weekday][:3]}  {cells}")
    return "\n".join(lines)


def daily_csv(daily_rows: Iterable[Mapping[str, Any]]) -> str:
    """Pure: the CSV export — one row per guild-day-channel aggregate."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["day", "channel_id", "messages", "joins", "leaves"])
    for row in sorted(daily_rows, key=lambda r: (str(r.get("day")), int(r.get("channel_id") or 0))):
        writer.writerow([
            row.get("day"), int(row.get("channel_id") or 0),
            int(row.get("messages") or 0), int(row.get("joins") or 0), int(row.get("leaves") or 0),
        ])
    return buffer.getvalue()


def format_hour(hour: int) -> str:
    """Plain-English hour label, e.g. 0 -> '12 AM', 13 -> '1 PM' (UTC)."""
    hour = int(hour) % 24
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12} {suffix}"


# ---------------------------------------------------------------------------
# Postgres storage (sync cores + async wrappers; module-level seams so
# tests can substitute an in-memory store like leveling/social alerts)
# ---------------------------------------------------------------------------

def _validate_guild(guild_id: Any) -> int:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    return guild_id


def analytics_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            for table in (EVENTS_TABLE, DAILY_TABLE, HOURLY_TABLE, MEMBER_DAILY_TABLE, VOICE_DAILY_TABLE):
                cur.execute(
                    "select has_table_privilege(current_user, %s, 'SELECT') "
                    "and has_table_privilege(current_user, %s, 'INSERT') "
                    "and has_table_privilege(current_user, %s, 'UPDATE') "
                    "and has_table_privilege(current_user, %s, 'DELETE')",
                    (table, table, table, table),
                )
                row = cur.fetchone()
                if not (row and row[0] is True):
                    return False
            return True
    except Exception:
        return False


def _record_event_sync(event: AnalyticsEvent) -> bool:
    """Insert one event; True only when it was genuinely new."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {EVENTS_TABLE} (event_key, guild_id, channel_id, kind, day, hour, user_id) "
                "values (%s, %s, %s, %s, %s, %s, %s) on conflict (event_key) do nothing",
                (event.event_key, event.guild_id, event.channel_id, event.kind, event.day, event.hour, int(event.user_id or 0)),
            )
            return int(cur.rowcount or 0) > 0
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


def _fetch_events_sync(guild_id: int, day: date) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select channel_id, kind, hour, user_id from {EVENTS_TABLE} where guild_id=%s and day=%s",
                (int(guild_id), day),
            )
            return [
                {"channel_id": int(r[0] or 0), "kind": str(r[1] or ""), "hour": int(r[2] or 0), "user_id": int(r[3] or 0)}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


def _replace_day_sync(guild_id: int, day: date, rollup: Rollup) -> None:
    """Replace one guild-day's aggregate rows with absolute values."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(f"delete from {DAILY_TABLE} where guild_id=%s and day=%s", (int(guild_id), day))
            cur.execute(f"delete from {HOURLY_TABLE} where guild_id=%s and day=%s", (int(guild_id), day))
            for channel_id, counts in sorted(rollup.daily.items()):
                cur.execute(
                    f"insert into {DAILY_TABLE} (guild_id, day, channel_id, messages, joins, leaves) "
                    "values (%s, %s, %s, %s, %s, %s)",
                    (int(guild_id), day, int(channel_id), counts["messages"], counts["joins"], counts["leaves"]),
                )
            for hour, messages in sorted(rollup.hourly.items()):
                cur.execute(
                    f"insert into {HOURLY_TABLE} (guild_id, day, hour, messages) values (%s, %s, %s, %s)",
                    (int(guild_id), day, int(hour), int(messages)),
                )
            cur.execute(f"delete from {MEMBER_DAILY_TABLE} where guild_id=%s and day=%s", (int(guild_id), day))
            for user_id, messages in sorted(rollup.members.items()):
                cur.execute(
                    f"insert into {MEMBER_DAILY_TABLE} (guild_id, day, user_id, messages) "
                    "values (%s, %s, %s, %s)",
                    (int(guild_id), day, int(user_id), int(messages)),
                )
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


def rollup_day_sync(guild_id: int, day: date) -> int:
    """Recompute one guild-day from the ledger. Idempotent: a re-run
    replaces the day's rows with the same absolute values. A day with
    no events is left untouched and returns 0."""
    guild_id = _validate_guild(guild_id)
    events = _fetch_events_sync(guild_id, day)
    if not events:
        return 0
    rollup = aggregate_events(events)
    _replace_day_sync(guild_id, day, rollup)
    return len(events)


def _fetch_daily_sync(guild_id: int, since: date) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select day, channel_id, messages, joins, leaves from {DAILY_TABLE} "
                "where guild_id=%s and day>=%s order by day asc, channel_id asc",
                (int(guild_id), since),
            )
            return [
                {"day": r[0], "channel_id": int(r[1] or 0), "messages": int(r[2] or 0),
                 "joins": int(r[3] or 0), "leaves": int(r[4] or 0)}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


def _fetch_hourly_sync(guild_id: int, since: date) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select day, hour, messages from {HOURLY_TABLE} "
                "where guild_id=%s and day>=%s order by day asc, hour asc",
                (int(guild_id), since),
            )
            return [{"day": r[0], "hour": int(r[1] or 0), "messages": int(r[2] or 0)} for r in cur.fetchall()]
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


async def record_event(event: AnalyticsEvent) -> bool:
    return await asyncio.to_thread(_record_event_sync, event)


async def rollup_day(guild_id: int, day: date) -> int:
    return await asyncio.to_thread(rollup_day_sync, int(guild_id), day)


async def rollup_recent(guild_id: int, *, now: datetime | None = None) -> None:
    """Roll up today and yesterday (UTC) so a panel press is fresh."""
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    for day in (today - timedelta(days=1), today):
        await rollup_day(guild_id, day)


def _fetch_member_daily_sync(guild_id: int, since: date) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select day, user_id, messages from {MEMBER_DAILY_TABLE} "
                "where guild_id=%s and day>=%s order by day asc, user_id asc",
                (int(guild_id), since),
            )
            return [
                {"day": r[0], "user_id": int(r[1] or 0), "messages": int(r[2] or 0)}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


async def fetch_window(guild_id: int, *, days: int, now: datetime | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(daily rows, hourly rows) for the last ``days`` days including today."""
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    since = today - timedelta(days=max(1, int(days)) - 1)
    daily = await asyncio.to_thread(_fetch_daily_sync, int(guild_id), since)
    hourly = await asyncio.to_thread(_fetch_hourly_sync, int(guild_id), since)
    return daily, hourly


async def fetch_member_window(guild_id: int, *, days: int, now: datetime | None = None) -> list[dict[str, Any]]:
    """Per-member daily rows for the last ``days`` days including today."""
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    since = today - timedelta(days=max(1, int(days)) - 1)
    return await asyncio.to_thread(_fetch_member_daily_sync, int(guild_id), since)


# ---------------------------------------------------------------------------
# Voice minutes (deepening Slice 6): fed by the shared voice tracker
# ---------------------------------------------------------------------------

def add_voice_minutes_sync(guild_id: int, day: date, channel_id: int, user_id: int, minutes: int) -> None:
    """Accumulate whole voice minutes for one member in one channel-day."""
    if int(minutes) <= 0:
        return
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {VOICE_DAILY_TABLE} (guild_id, day, channel_id, user_id, minutes) "
                "values (%s, %s, %s, %s, %s) "
                "on conflict (guild_id, day, channel_id, user_id) "
                "do update set minutes = " + VOICE_DAILY_TABLE + ".minutes + excluded.minutes, updated_at = now()",
                (int(guild_id), day, int(channel_id), int(user_id), int(minutes)),
            )
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


def _fetch_voice_daily_sync(guild_id: int, since: date) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select day, channel_id, user_id, minutes from {VOICE_DAILY_TABLE} "
                "where guild_id=%s and day>=%s order by day asc, channel_id asc, user_id asc",
                (int(guild_id), since),
            )
            return [
                {"day": r[0], "channel_id": int(r[1] or 0), "user_id": int(r[2] or 0), "minutes": int(r[3] or 0)}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


def summarize_voice(voice_rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Pure: total voice minutes, busiest voice channel, top member."""
    total = 0
    per_channel: dict[int, int] = {}
    per_member: dict[int, int] = {}
    for row in voice_rows:
        minutes = int(row.get("minutes") or 0)
        if minutes <= 0:
            continue
        total += minutes
        channel_id = int(row.get("channel_id") or 0)
        user_id = int(row.get("user_id") or 0)
        if channel_id:
            per_channel[channel_id] = per_channel.get(channel_id, 0) + minutes
        if user_id:
            per_member[user_id] = per_member.get(user_id, 0) + minutes
    top_channel = max(per_channel.items(), key=lambda item: (item[1], -item[0]), default=None)
    top_member = max(per_member.items(), key=lambda item: (item[1], -item[0]), default=None)
    return {
        "total_minutes": total,
        "top_channel": top_channel,
        "top_member": top_member,
        "active_members": len(per_member),
    }


async def add_voice_minutes(guild_id: int, day: date, channel_id: int, user_id: int, minutes: int) -> None:
    return await asyncio.to_thread(add_voice_minutes_sync, guild_id, day, channel_id, user_id, minutes)


async def fetch_voice_window(guild_id: int, *, days: int, now: datetime | None = None) -> list[dict[str, Any]]:
    """Per-channel/per-member voice rows for the last ``days`` days."""
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    since = today - timedelta(days=max(1, int(days)) - 1)
    return await asyncio.to_thread(_fetch_voice_daily_sync, int(guild_id), since)


__all__ = [
    "AnalyticsUnavailable", "AnalyticsEvent", "AnalyticsSummary", "Rollup",
    "EVENTS_TABLE", "DAILY_TABLE", "HOURLY_TABLE", "MEMBER_DAILY_TABLE",
    "VOICE_DAILY_TABLE",
    "EMPTY_STATE_TEXT",
    "KIND_MESSAGE", "KIND_JOIN", "KIND_LEAVE",
    "add_voice_minutes", "add_voice_minutes_sync", "aggregate_events",
    "analytics_ready_sync", "channel_history",
    "daily_csv", "dead_channels",
    "event_from_member", "event_from_message", "fetch_member_window",
    "fetch_voice_window", "fetch_window", "format_hour", "heatmap_grid",
    "render_heatmap",
    "record_event", "rollup_day", "rollup_day_sync", "rollup_recent",
    "summarize", "summarize_members", "summarize_voice",
]
