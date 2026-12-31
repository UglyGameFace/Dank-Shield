from __future__ import annotations

"""Historical analytics: daily aggregates per guild (G5).

What is counted, from the day this feature goes live (no backfill —
Discord history backfill is out of scope and the panel says so):

* messages — total per guild per day, and per channel per day;
* joins and leaves — per guild per day;
* messages per hour of day — for "busiest times".

Voice minutes are NOT counted. There is no generic voice-activity
hook in the codebase (voice state is owned by toke sessions and live
captions — the leveling slice reached the same conclusion), so this
slice ships message/join/leave aggregates and does not bolt a
parallel voice tracker onto a session feature.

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


def event_from_message(message_id: Any, guild_id: Any, channel_id: Any, when: datetime) -> AnalyticsEvent:
    when = when.astimezone(timezone.utc)
    return AnalyticsEvent(
        event_key=message_event_key(message_id),
        guild_id=int(guild_id), channel_id=int(channel_id or 0),
        kind=KIND_MESSAGE, day=when.date(), hour=int(when.hour),
    )


def event_from_member(kind: str, guild_id: Any, user_id: Any, when: datetime) -> AnalyticsEvent:
    when = when.astimezone(timezone.utc)
    return AnalyticsEvent(
        event_key=member_event_key(kind, guild_id, user_id, when),
        guild_id=int(guild_id), channel_id=GUILD_CHANNEL,
        kind=str(kind), day=when.date(), hour=int(when.hour),
    )


@dataclass
class Rollup:
    """Absolute aggregates for one guild-day, computed from events."""

    daily: dict[int, dict[str, int]] = field(default_factory=dict)  # channel_id -> counts
    hourly: dict[int, int] = field(default_factory=dict)  # hour -> messages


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
            for table in (EVENTS_TABLE, DAILY_TABLE, HOURLY_TABLE):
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
                f"insert into {EVENTS_TABLE} (event_key, guild_id, channel_id, kind, day, hour) "
                "values (%s, %s, %s, %s, %s, %s) on conflict (event_key) do nothing",
                (event.event_key, event.guild_id, event.channel_id, event.kind, event.day, event.hour),
            )
            return int(cur.rowcount or 0) > 0
    except Exception as exc:
        raise AnalyticsUnavailable("analytics storage not ready") from exc


def _fetch_events_sync(guild_id: int, day: date) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select channel_id, kind, hour from {EVENTS_TABLE} where guild_id=%s and day=%s",
                (int(guild_id), day),
            )
            return [
                {"channel_id": int(r[0] or 0), "kind": str(r[1] or ""), "hour": int(r[2] or 0)}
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


async def fetch_window(guild_id: int, *, days: int, now: datetime | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(daily rows, hourly rows) for the last ``days`` days including today."""
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    since = today - timedelta(days=max(1, int(days)) - 1)
    daily = await asyncio.to_thread(_fetch_daily_sync, int(guild_id), since)
    hourly = await asyncio.to_thread(_fetch_hourly_sync, int(guild_id), since)
    return daily, hourly


__all__ = [
    "AnalyticsUnavailable", "AnalyticsEvent", "AnalyticsSummary", "Rollup",
    "EVENTS_TABLE", "DAILY_TABLE", "HOURLY_TABLE", "EMPTY_STATE_TEXT",
    "KIND_MESSAGE", "KIND_JOIN", "KIND_LEAVE",
    "aggregate_events", "analytics_ready_sync", "daily_csv", "dead_channels",
    "event_from_member", "event_from_message", "fetch_window", "format_hour",
    "record_event", "rollup_day", "rollup_day_sync", "rollup_recent", "summarize",
]
