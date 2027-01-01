"""Dashboard revamp Slice 3 (2027-01-01): analytics_snapshot bot command.

The dashboard's Analytics page reads the bot's real aggregates through
the bot-command queue (the tables live in the bot's own Postgres).
These tests prove the worker dispatch reaches build_analytics_snapshot
with the command's guild + window, and that the snapshot shape matches
what the dashboard renders: KPIs, zero-filled per-day series, the
7x24 heatmap grid, top channels/members with resolved names, and the
daily CSV — plus the honest storage_unavailable / empty statuses.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import analytics_runtime as runtime
from stoney_verify.analytics_service import AnalyticsUnavailable
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
TODAY = datetime.now(timezone.utc).date()


def run(coro):
    return asyncio.run(coro)


class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self._channels: dict[int, object] = {}
        self._members: dict[int, object] = {}

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))

    def get_member(self, user_id: int):
        return self._members.get(int(user_id))


@pytest.fixture()
def fake_bot(monkeypatch):
    guild = FakeGuild()
    monkeypatch.setattr(worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None))
    return guild


def _cmd(action: str, payload: dict | None = None) -> dict:
    return {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": action,
        "payload": payload or {},
        "requested_by": "424242",
    }


def _wire(monkeypatch, *, daily=None, hourly=None, members=None, voice=None):
    async def fake_rollup(guild_id):
        return None

    async def fake_window(guild_id, *, days):
        return list(daily or []), list(hourly or [])

    async def fake_members(guild_id, *, days):
        return list(members or [])

    async def fake_voice(guild_id, *, days):
        return list(voice or [])

    monkeypatch.setattr(runtime, "rollup_recent", fake_rollup)
    monkeypatch.setattr(runtime, "fetch_window", fake_window)
    monkeypatch.setattr(runtime, "fetch_member_window", fake_members)
    monkeypatch.setattr(runtime, "fetch_voice_window", fake_voice)


def _sample_rows():
    day = TODAY - timedelta(days=1)
    daily = [
        {"day": day, "channel_id": 0, "messages": 0, "joins": 3, "leaves": 1},
        {"day": day, "channel_id": 111, "messages": 40, "joins": 0, "leaves": 0},
        {"day": day, "channel_id": 222, "messages": 10, "joins": 0, "leaves": 0},
    ]
    hourly = [{"day": day, "hour": 20, "messages": 25}, {"day": day, "hour": 21, "messages": 15}]
    members = [
        {"day": day, "user_id": 777, "messages": 30},
        {"day": day, "user_id": 888, "messages": 5},
    ]
    voice = [
        {"day": day, "channel_id": 222, "user_id": 777, "minutes": 95},
        {"day": day, "channel_id": 222, "user_id": 999, "minutes": 10},
    ]
    return daily, hourly, members, voice


def test_snapshot_shape_and_names(monkeypatch):
    daily, hourly, members, voice = _sample_rows()
    _wire(monkeypatch, daily=daily, hourly=hourly, members=members, voice=voice)
    guild = FakeGuild()
    guild._channels = {111: SimpleNamespace(name="hub-chat"), 222: SimpleNamespace(name="the-hotbox")}
    guild._members = {777: SimpleNamespace(id=777, display_name="leafy", name="leafy")}

    result = run(runtime.build_analytics_snapshot(guild, 30))

    assert result["status"] == "ok"
    assert result["window_days"] == 30
    assert result["kpis"] == {
        "messages": 50,
        "joins": 3,
        "leaves": 1,
        "net_growth": 2,
        "voice_minutes": 105,
        "active_members": 3,  # 777 + 888 posted; 999 voice-only
    }
    assert len(result["series"]) == 30
    yesterday = result["series"][-2]
    assert yesterday["messages"] == 50 and yesterday["joins"] == 3 and yesterday["leaves"] == 1
    assert result["series"][-1]["messages"] == 0  # today zero-filled
    grid = result["heatmap"]
    assert len(grid) == 7 and all(len(row) == 24 for row in grid)
    weekday = (TODAY - timedelta(days=1)).weekday()
    assert grid[weekday][20] == 25 and grid[weekday][21] == 15
    top = result["top_channels"]
    assert top[0]["name"] == "hub-chat" and top[0]["messages"] == 40
    assert top[1]["name"] == "the-hotbox" and top[1]["voice_minutes"] == 105
    assert result["top_members"][0] == {"user_id": "777", "name": "leafy", "messages": 30}
    assert "day,channel_id,messages,joins,leaves" in result["csv"]


def test_snapshot_top_voice_channel_represented(monkeypatch):
    # Voice-heavy server: the top voice channel has no counted messages
    # and the message list is full — it still takes a Top channels slot.
    day = TODAY - timedelta(days=1)
    daily = [
        {"day": day, "channel_id": cid, "messages": 10 - i, "joins": 0, "leaves": 0}
        for i, cid in enumerate([11, 22, 33, 44, 55])
    ]
    voice = [{"day": day, "channel_id": 99, "user_id": 777, "minutes": 300}]
    _wire(monkeypatch, daily=daily, voice=voice)
    guild = FakeGuild()
    guild._channels = {99: SimpleNamespace(name="the-hotbox")}
    result = run(runtime.build_analytics_snapshot(guild, 30))
    ids = [row["channel_id"] for row in result["top_channels"]]
    assert "99" in ids
    voice_row = next(row for row in result["top_channels"] if row["channel_id"] == "99")
    assert voice_row["voice_minutes"] == 300 and voice_row["name"] == "the-hotbox"


def test_snapshot_window_validation(monkeypatch):
    _wire(monkeypatch)
    guild = FakeGuild()
    result = run(runtime.build_analytics_snapshot(guild, 45))
    assert result["window_days"] == 30  # not an offered window -> default
    result = run(runtime.build_analytics_snapshot(guild, "365"))
    assert result["window_days"] == 365


def test_snapshot_empty_is_honest(monkeypatch):
    _wire(monkeypatch)
    result = run(runtime.build_analytics_snapshot(FakeGuild(), 7))
    assert result["status"] == "empty"
    assert result["kpis"]["messages"] == 0
    assert len(result["series"]) == 7


def test_snapshot_storage_unavailable(monkeypatch):
    async def boom(guild_id):
        raise AnalyticsUnavailable("nope")

    monkeypatch.setattr(runtime, "rollup_recent", boom)
    result = run(runtime.build_analytics_snapshot(FakeGuild(), 30))
    assert result == {"status": "storage_unavailable", "window_days": 30}


def test_dispatch_analytics_snapshot(fake_bot, monkeypatch):
    seen = {}

    async def fake_snapshot(guild, days=30):
        seen["guild_id"] = guild.id
        seen["days"] = days
        return {"status": "ok", "window_days": days}

    monkeypatch.setattr(runtime, "build_analytics_snapshot", fake_snapshot)
    result = run(worker.execute_command(_cmd("analytics_snapshot", {"days": 90})))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "days": 90}
