"""Ticket period statistics (Slice 2 continuation, 2027-01-02).

The dashboard ticket page had live queue stats but no period view.
These tests prove the bot-side computation that now backs the
``ticket_period_stats`` bot command:

- opened/closed counts are window-scoped, with a per-day series;
- average resolution time uses tickets closed in the window;
- average first response uses the first staff message in each opened
  ticket's message log (member messages and the opener's own messages
  never count as a staff response);
- per-staff handled counts attribute claims (opened rows) and closes
  (closed rows) from the ticket rows themselves;
- the fetch layer degrades honestly when storage is unavailable;
- the worker dispatch reaches the builder with the command's guild
  and the requested window.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify.tickets_new import period_stats as ps
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
END = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
START = END - timedelta(days=7)


def run(coro):
    return asyncio.run(coro)


def _ticket(tid, *, created, closed=None, status="open", claimed_by=None,
            claimed_by_name=None, closed_by=None, closed_by_name=None,
            category="support", owner="9001"):
    return {
        "id": tid,
        "guild_id": str(GID),
        "status": status,
        "category": category,
        "matched_category_slug": category,
        "created_at": created.isoformat(),
        "closed_at": closed.isoformat() if closed else None,
        "claimed_by": claimed_by,
        "claimed_by_name": claimed_by_name,
        "assigned_to": None,
        "assigned_to_name": None,
        "closed_by": closed_by,
        "closed_by_name": closed_by_name,
        "user_id": owner,
        "owner_id": owner,
    }


def _msg(tid, *, at, author="7001", mtype="staff"):
    return {
        "ticket_id": tid,
        "author_id": author,
        "author_name": "Someone",
        "message_type": mtype,
        "created_at": at.isoformat(),
    }


def _base_rows():
    t1_created = START + timedelta(days=1, hours=1)
    t2_created = START + timedelta(days=2, hours=2)
    t3_created = START - timedelta(days=3)  # opened before the window
    tickets = [
        _ticket("t1", created=t1_created, status="claimed",
                claimed_by="7001", claimed_by_name="Mod One", category="support"),
        _ticket("t2", created=t2_created, closed=t2_created + timedelta(hours=4),
                status="closed", claimed_by="7002", claimed_by_name="Mod Two",
                closed_by="7002", closed_by_name="Mod Two", category="billing"),
        _ticket("t3", created=t3_created, closed=START + timedelta(days=3, hours=1),
                status="closed", closed_by="7001", closed_by_name="Mod One"),
        _ticket("t4", created=START - timedelta(days=10), status="open"),  # untouched by window
    ]
    messages = [
        _msg("t1", at=t1_created + timedelta(minutes=5), author="9001", mtype="member"),
        _msg("t1", at=t1_created + timedelta(minutes=30), author="7001", mtype="staff"),
        _msg("t1", at=t1_created + timedelta(minutes=45), author="7002", mtype="staff"),
        _msg("t2", at=t2_created + timedelta(hours=1), author="7002", mtype="staff"),
        _msg("tX", at=t2_created, author="7002", mtype="staff"),  # unknown ticket ignored
    ]
    return tickets, messages


def test_counts_and_daily_series():
    tickets, messages = _base_rows()
    out = ps.compute_period_stats(tickets, messages, window_start=START, window_end=END)
    assert out["status"] == "ok"
    assert out["totals"]["opened"] == 2
    assert out["totals"]["closed"] == 2
    assert out["totals"]["still_open_from_window"] == 1
    assert len(out["daily"]) == 8  # noon-to-noon window spans 8 calendar dates
    by_date = {d["date"]: d for d in out["daily"]}
    assert by_date[(START + timedelta(days=1)).date().isoformat()]["opened"] == 1
    assert by_date[(START + timedelta(days=2)).date().isoformat()]["opened"] == 1
    assert by_date[(START + timedelta(days=3)).date().isoformat()]["closed"] == 1


def test_averages():
    tickets, messages = _base_rows()
    out = ps.compute_period_stats(tickets, messages, window_start=START, window_end=END)
    # Resolution: t2 = 4h, t3 = 6 days + 1h → avg = (14400 + 522000) / 2
    assert out["averages"]["resolution_seconds"] == pytest.approx(268200.0)
    assert out["averages"]["resolved_count"] == 2
    # First response: t1 = 30 min (member msg ignored), t2 = 1h → avg 45 min
    assert out["averages"]["first_response_seconds"] == pytest.approx(2700.0)
    assert out["averages"]["first_response_minutes"] == pytest.approx(45.0)
    assert out["averages"]["responded_count"] == 2


def test_per_staff_and_categories():
    tickets, messages = _base_rows()
    out = ps.compute_period_stats(tickets, messages, window_start=START, window_end=END)
    staff = {s["staff_id"]: s for s in out["per_staff"]}
    assert staff["7001"]["claimed"] == 1 and staff["7001"]["closed"] == 1
    assert staff["7001"]["handled"] == 2
    assert staff["7002"]["claimed"] == 1 and staff["7002"]["closed"] == 1
    cats = {c["category"]: c["opened"] for c in out["by_category"]}
    assert cats == {"support": 1, "billing": 1}


def test_empty_window_is_honest_zeros():
    out = ps.compute_period_stats([], [], window_start=START, window_end=END)
    assert out["totals"] == {"opened": 0, "closed": 0, "still_open_from_window": 0}
    assert out["averages"]["first_response_seconds"] is None
    assert out["averages"]["resolution_seconds"] is None
    assert out["per_staff"] == []


def test_opener_authored_staff_typed_message_is_not_a_response():
    created = START + timedelta(hours=1)
    tickets = [_ticket("t9", created=created, owner="9001")]
    messages = [_msg("t9", at=created + timedelta(minutes=3), author="9001", mtype="staff")]
    out = ps.compute_period_stats(tickets, messages, window_start=START, window_end=END)
    assert out["averages"]["responded_count"] == 0


def test_build_degrades_without_storage(monkeypatch):
    monkeypatch.setattr(ps, "_sb", lambda: None)
    out = run(ps.build_ticket_period_stats(GID, 30))
    assert out["status"] == "storage_unavailable"


def test_dispatch_reaches_builder(monkeypatch):
    guild = SimpleNamespace(id=GID)
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )
    seen = {}

    async def fake_build(guild_id, days=30):
        seen.update(guild_id=guild_id, days=days)
        return {"status": "ok"}

    monkeypatch.setattr(ps, "build_ticket_period_stats", fake_build)
    cmd = {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": "ticket_period_stats",
        "payload": {"days": 14},
        "requested_by": "424242",
    }
    result = run(worker.execute_command(cmd))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "days": 14}
