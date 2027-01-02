"""Slice 2 (second wave): auto-close a ticket when its opener leaves.

Behavioural tests for the ticket automation worker's opener-leave path:
- the new setting is opt-in (default off) in both the worker and the
  admin surface normalizers;
- "opener left" requires positive evidence (owner id present, not in the
  member cache, Discord answers NotFound to a fetch) — a missing owner
  id or a transient fetch error must never close a ticket;
- with the setting on and the opener gone, _process_ticket closes the
  ticket with the opener-left reason and counts it separately;
- with the setting off, a departed opener's ticket is left to the normal
  reminder / inactivity flow.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

from stoney_verify.workers import ticket_automation_worker as worker
from stoney_verify.commands_ext import ticket_automation_admin as admin


def _not_found() -> discord.NotFound:
    response = SimpleNamespace(status=404, reason="Not Found")
    return discord.NotFound(response, "Unknown Member")


def _guild(*, cached_member=None, fetch_result=None, fetch_error=None):
    async def _fetch_member(_owner_id):
        if fetch_error is not None:
            raise fetch_error
        return fetch_result

    return SimpleNamespace(
        id=1234,
        get_member=lambda _owner_id: cached_member,
        fetch_member=_fetch_member,
        me=None,
    )


def test_setting_defaults_off_and_normalizes_on():
    assert worker._normalize_settings({})["close_on_opener_leave_enabled"] is False
    assert worker._normalize_settings(
        {"close_on_opener_leave_enabled": True}
    )["close_on_opener_leave_enabled"] is True
    assert admin._normalize_settings({})["close_on_opener_leave_enabled"] is False
    assert admin._normalize_settings(
        {"close_on_opener_leave_enabled": "yes"}
    )["close_on_opener_leave_enabled"] is True


def test_opener_has_left_requires_positive_evidence():
    member = SimpleNamespace(id=42)

    async def scenario():
        # No owner id on the row: never evidence.
        assert await worker._opener_has_left(_guild(fetch_error=_not_found()), {}) is False
        # Cached member: still in the guild.
        assert await worker._opener_has_left(
            _guild(cached_member=member), {"owner_id": 42}
        ) is False
        # Fetch finds the member (cache was just cold): still in the guild.
        assert await worker._opener_has_left(
            _guild(fetch_result=member), {"owner_id": 42}
        ) is False
        # Discord says the member does not exist: left.
        assert await worker._opener_has_left(
            _guild(fetch_error=_not_found()), {"owner_id": 42}
        ) is True
        # Transient failure is not evidence of leaving.
        assert await worker._opener_has_left(
            _guild(fetch_error=RuntimeError("gateway blip")), {"owner_id": 42}
        ) is False

    asyncio.run(scenario())


def _wire_process_ticket(monkeypatch, *, opener_left: bool):
    closes = []

    channel = SimpleNamespace(id=777, mention="#ticket-1")

    async def _resolve_channel(_guild, _row):
        return channel

    async def _no_repair(_guild, _channel, _row):
        return False

    async def _fake_close(_guild, _channel, _row, _idle, _settings, *, reason_override=None):
        closes.append(reason_override)
        return True

    monkeypatch.setattr(worker, "_resolve_ticket_channel", _resolve_channel)
    monkeypatch.setattr(worker, "_repair_stale_closed_drift", _no_repair)
    monkeypatch.setattr(worker, "_ticket_effectively_closed", lambda _c, _r: False)
    monkeypatch.setattr(worker, "_auto_close_ticket", _fake_close)
    monkeypatch.setattr(worker, "_get_ticket_state_sync", lambda *a, **k: {})
    monkeypatch.setattr(worker, "_upsert_ticket_state_sync", lambda *a, **k: True)

    async def _left(_guild, _row):
        return opener_left

    monkeypatch.setattr(worker, "_opener_has_left", _left)
    return closes


def _row():
    return {
        "status": "open",
        "channel_id": 777,
        "owner_id": 42,
        "ticket_number": 7,
        "last_activity_at": "2027-01-02T00:00:00+00:00",
    }


def test_process_ticket_closes_when_opener_left_and_setting_on(monkeypatch):
    closes = _wire_process_ticket(monkeypatch, opener_left=True)
    settings = worker._normalize_settings(
        {"enabled": True, "close_on_opener_leave_enabled": True}
    )
    summary = asyncio.run(worker._process_ticket(_guild(), _row(), settings))
    assert closes == ["Auto-closed because the ticket opener left the server."]
    assert summary["auto_closed"] == 1
    assert summary["opener_left_closed"] == 1
    assert summary["inactivity_reminders"] == 0


def test_process_ticket_leaves_departed_opener_alone_when_setting_off(monkeypatch):
    closes = _wire_process_ticket(monkeypatch, opener_left=True)
    settings = worker._normalize_settings({"enabled": True})
    summary = asyncio.run(worker._process_ticket(_guild(), _row(), settings))
    assert closes == []
    assert summary["opener_left_closed"] == 0


def test_process_ticket_does_not_close_present_opener(monkeypatch):
    closes = _wire_process_ticket(monkeypatch, opener_left=False)
    settings = worker._normalize_settings(
        {"enabled": True, "close_on_opener_leave_enabled": True}
    )
    summary = asyncio.run(worker._process_ticket(_guild(), _row(), settings))
    assert closes == []
    assert summary["opener_left_closed"] == 0


def test_migration_adds_the_settings_column():
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[1]
        / "supabase/migrations/20270102130000_ticket_automation_opener_leave.sql"
    ).read_text(encoding="utf-8")
    assert "close_on_opener_leave_enabled" in sql
    assert "default false" in sql
