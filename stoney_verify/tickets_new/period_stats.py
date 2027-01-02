# stoney_verify/tickets_new/period_stats.py
from __future__ import annotations

"""Ticket period statistics for the dashboard (Slice 2 continuation).

The dashboard's ticket page already has live queue stats (what is open
right now). What it did not have is *period* statistics — how the queue
performed over a window:

- tickets opened and closed inside the window (plus a per-day series),
- average first-response time (first staff message in the ticket's own
  message log, measured from ticket creation),
- average resolution time (creation → close, for tickets closed in the
  window),
- per-staff handled counts (claims + closes attributed on the ticket
  rows themselves),
- opened counts broken down by ticket category.

Everything is computed from the two canonical ticket tables the bot
already owns — ``tickets`` and ``ticket_messages`` in Supabase — and the
result is exposed through the bot-command queue as
``ticket_period_stats``, the same pattern as the analytics snapshot:
the dashboard cannot read those tables, so the bot builds the payload.

The computation core (:func:`compute_period_stats`) is pure — rows in,
payload out — so the numbers are unit-testable without a database.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from .repository import TICKETS_TABLE, TICKET_MESSAGES_TABLE, _result_rows, _run_db_op, _sb

_MEMBER_MESSAGE_TYPES = frozenset({"member", "user", "owner", "requester"})
_PAGE_SIZE = 1000
_MAX_MESSAGE_ROWS = 5000


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def _staff_key(row: Dict[str, Any], id_key: str, name_key: str) -> tuple[str, str]:
    staff_id = str(row.get(id_key) or "").strip()
    staff_name = str(row.get(name_key) or "").strip()
    return staff_id, staff_name


def compute_period_stats(
    ticket_rows: Sequence[Dict[str, Any]],
    message_rows: Sequence[Dict[str, Any]],
    *,
    window_start: datetime,
    window_end: datetime,
) -> Dict[str, Any]:
    """Pure period-statistics computation over raw ticket/message rows."""
    start = window_start.astimezone(timezone.utc)
    end = window_end.astimezone(timezone.utc)

    opened: List[Dict[str, Any]] = []
    closed: List[Dict[str, Any]] = []
    for row in ticket_rows or []:
        if not isinstance(row, dict):
            continue
        created = _parse_dt(row.get("created_at"))
        closed_at = _parse_dt(row.get("closed_at"))
        if created is not None and start <= created < end:
            opened.append(row)
        if closed_at is not None and start <= closed_at < end:
            closed.append(row)

    # Per-day opened/closed series across the whole window.
    daily: Dict[str, Dict[str, Any]] = {}
    day = start.date()
    last_day = (end - timedelta(microseconds=1)).date()
    while day <= last_day:
        daily[day.isoformat()] = {"date": day.isoformat(), "opened": 0, "closed": 0}
        day += timedelta(days=1)
    for row in opened:
        created = _parse_dt(row.get("created_at"))
        if created is not None and created.date().isoformat() in daily:
            daily[created.date().isoformat()]["opened"] += 1
    for row in closed:
        closed_at = _parse_dt(row.get("closed_at"))
        if closed_at is not None and closed_at.date().isoformat() in daily:
            daily[closed_at.date().isoformat()]["closed"] += 1

    # Average resolution time for tickets closed in the window.
    resolution_seconds: List[float] = []
    for row in closed:
        created = _parse_dt(row.get("created_at"))
        closed_at = _parse_dt(row.get("closed_at"))
        if created is not None and closed_at is not None and closed_at >= created:
            resolution_seconds.append((closed_at - created).total_seconds())

    # First staff response per opened ticket, from the message log.
    opened_by_id: Dict[str, Dict[str, Any]] = {}
    for row in opened:
        ticket_id = str(row.get("id") or "").strip()
        if ticket_id:
            opened_by_id[ticket_id] = row
    first_response_at: Dict[str, datetime] = {}
    for msg in message_rows or []:
        if not isinstance(msg, dict):
            continue
        ticket_id = str(msg.get("ticket_id") or "").strip()
        ticket = opened_by_id.get(ticket_id)
        if ticket is None:
            continue
        msg_type = str(msg.get("message_type") or "staff").strip().lower()
        if msg_type in _MEMBER_MESSAGE_TYPES:
            continue
        owner_id = str(ticket.get("owner_id") or ticket.get("user_id") or "").strip()
        author_id = str(msg.get("author_id") or "").strip()
        if owner_id and author_id and author_id == owner_id:
            continue
        created = _parse_dt(ticket.get("created_at"))
        msg_at = _parse_dt(msg.get("created_at"))
        if created is None or msg_at is None or msg_at < created:
            continue
        current = first_response_at.get(ticket_id)
        if current is None or msg_at < current:
            first_response_at[ticket_id] = msg_at
    response_seconds: List[float] = []
    for ticket_id, responded_at in first_response_at.items():
        created = _parse_dt(opened_by_id[ticket_id].get("created_at"))
        if created is not None and responded_at >= created:
            response_seconds.append((responded_at - created).total_seconds())

    # Per-staff handled counts, attributed on the ticket rows.
    staff: Dict[str, Dict[str, Any]] = {}

    def _bump(staff_id: str, staff_name: str, field: str) -> None:
        if not staff_id:
            return
        entry = staff.setdefault(
            staff_id,
            {"staff_id": staff_id, "staff_name": staff_name or staff_id, "claimed": 0, "closed": 0, "handled": 0},
        )
        if staff_name:
            entry["staff_name"] = staff_name
        entry[field] += 1
        entry["handled"] = entry["claimed"] + entry["closed"]

    for row in opened:
        staff_id, staff_name = _staff_key(row, "claimed_by", "claimed_by_name")
        if not staff_id:
            staff_id, staff_name = _staff_key(row, "assigned_to", "assigned_to_name")
        _bump(staff_id, staff_name, "claimed")
    for row in closed:
        staff_id, staff_name = _staff_key(row, "closed_by", "closed_by_name")
        _bump(staff_id, staff_name, "closed")
    per_staff = sorted(staff.values(), key=lambda e: (-e["handled"], e["staff_name"].lower()))

    by_category: Dict[str, int] = {}
    for row in opened:
        slug = str(row.get("matched_category_slug") or row.get("category") or "").strip().lower()
        if slug:
            by_category[slug] = by_category.get(slug, 0) + 1

    def _avg(values: List[float]) -> Optional[float]:
        if not values:
            return None
        return round(sum(values) / len(values), 1)

    avg_response = _avg(response_seconds)
    avg_resolution = _avg(resolution_seconds)
    return {
        "status": "ok",
        "window": {
            "start": _iso(start),
            "end": _iso(end),
            "days": max(1, (end - start).days),
        },
        "totals": {
            "opened": len(opened),
            "closed": len(closed),
            "still_open_from_window": len(
                [r for r in opened if str(r.get("status") or "").strip().lower() in {"open", "claimed"}]
            ),
        },
        "averages": {
            "first_response_seconds": avg_response,
            "first_response_minutes": round(avg_response / 60, 1) if avg_response is not None else None,
            "resolution_seconds": avg_resolution,
            "resolution_minutes": round(avg_resolution / 60, 1) if avg_resolution is not None else None,
            "responded_count": len(response_seconds),
            "resolved_count": len(resolution_seconds),
        },
        "daily": [daily[key] for key in sorted(daily)],
        "per_staff": per_staff,
        "by_category": [
            {"category": slug, "opened": count}
            for slug, count in sorted(by_category.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }


# ============================================================
# Fetch layer (Supabase, via the repository's own helpers)
# ============================================================

_TICKET_COLUMNS = (
    "id,guild_id,status,category,category_id,matched_category_slug,"
    "created_at,closed_at,claimed_by,claimed_by_name,assigned_to,"
    "assigned_to_name,closed_by,closed_by_name,user_id,owner_id"
)


def _select_window_tickets_sync(sb: Any, guild_id: str, column: str, start_iso: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    offset = 0
    while True:
        resp = (
            sb.table(TICKETS_TABLE)
            .select(_TICKET_COLUMNS)
            .eq("guild_id", guild_id)
            .gte(column, start_iso)
            .order("created_at", desc=False)
            .range(offset, offset + _PAGE_SIZE - 1)
            .execute()
        )
        page = _result_rows(resp)
        rows.extend(page)
        if len(page) < _PAGE_SIZE:
            return rows
        offset += _PAGE_SIZE


def _fetch_window_tickets_sync(sb: Any, guild_id: str, start_iso: str) -> List[Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {}
    for column in ("created_at", "closed_at"):
        for row in _select_window_tickets_sync(sb, guild_id, column, start_iso):
            key = str(row.get("id") or "") or f"{row.get('channel_id')}:{row.get('created_at')}"
            merged[key] = row
    return list(merged.values())


def _fetch_messages_sync(sb: Any, ticket_ids: Sequence[str]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    ids = [str(t) for t in ticket_ids if str(t or "").strip()]
    for i in range(0, len(ids), 100):
        chunk = ids[i : i + 100]
        resp = (
            sb.table(TICKET_MESSAGES_TABLE)
            .select("ticket_id,author_id,author_name,message_type,created_at")
            .in_("ticket_id", chunk)
            .order("created_at", desc=False)
            .limit(_MAX_MESSAGE_ROWS)
            .execute()
        )
        rows.extend(_result_rows(resp))
    return rows


async def build_ticket_period_stats(guild_id: int | str, days: int = 30) -> Dict[str, Any]:
    """Bot-command entry point: fetch the window's rows and compute."""
    gid = str(guild_id or "").strip()
    if not gid:
        return {"status": "invalid", "error": "guild_id is required."}
    try:
        window_days = max(1, min(int(days or 30), 365))
    except (TypeError, ValueError):
        window_days = 30

    sb = _sb()
    if sb is None:
        return {"status": "storage_unavailable"}

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=window_days)
    start_iso = start.isoformat()

    try:
        ticket_rows = await _run_db_op(
            f"ticket period stats tickets guild={gid}",
            lambda: _fetch_window_tickets_sync(sb, gid, start_iso),
        )
    except Exception as exc:
        print(f"⚠️ period_stats ticket fetch failed guild={gid}: {repr(exc)}")
        return {"status": "storage_unavailable"}

    opened_ids = [
        str(r.get("id"))
        for r in ticket_rows
        if isinstance(r, dict)
        and r.get("id") is not None
        and (_parse_dt(r.get("created_at")) is not None)
        and start <= _parse_dt(r.get("created_at")) < end  # type: ignore[operator]
    ]
    message_rows: List[Dict[str, Any]] = []
    if opened_ids:
        try:
            message_rows = await _run_db_op(
                f"ticket period stats messages guild={gid}",
                lambda: _fetch_messages_sync(sb, opened_ids),
            )
        except Exception as exc:
            # First-response is the only consumer of messages; the rest
            # of the payload stays honest and complete without it.
            print(f"⚠️ period_stats message fetch failed guild={gid}: {repr(exc)}")
            message_rows = []

    payload = compute_period_stats(ticket_rows, message_rows, window_start=start, window_end=end)
    payload["guild_id"] = gid
    payload["generated_at"] = end.isoformat()
    return payload


__all__ = [
    "build_ticket_period_stats",
    "compute_period_stats",
]
