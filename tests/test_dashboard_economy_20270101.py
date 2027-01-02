"""Dashboard economy wiring (2027-01-01): bot commands.

The dashboard's Engagement → Economy tab reads and writes the economy
through the bot-command queue: settings live in the guild config
(economy_settings_v1) and balances in the bot's Postgres, neither of
which the dashboard can touch directly. These tests prove:

- the snapshot returns the service-parsed settings (payload shape),
  the clamp bounds, guild totals and the richest members with
  resolved names;
- a storage outage degrades the snapshot to balances_available False
  (settings still returned) instead of failing the whole command;
- the apply path merges a patch over the CURRENT settings, re-parses
  through the bot's own parser (clamps included), writes via the
  guild-config path, and verifies every patched field on read-back;
- unknown patch keys are ignored, never written;
- the worker dispatch reaches both functions with the command's guild.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stoney_verify import economy_dashboard as ed
from stoney_verify.economy_service import EconomyUnavailable
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
BOT_ID = 1458458091468226630


def run(coro):
    return asyncio.run(coro)


class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self.me = SimpleNamespace(id=BOT_ID)
        self._members: dict[int, object] = {}

    def get_member(self, user_id: int):
        return self._members.get(int(user_id))

    async def fetch_member(self, user_id: int):
        member = self._members.get(int(user_id))
        if member is None:
            raise LookupError("no such member")
        return member


class FakeConfigStore:
    def __init__(self, initial: dict | None = None):
        self.config: dict = dict(initial or {})

    async def get(self, guild_id: int):
        assert int(guild_id) == GID
        return dict(self.config)

    async def upsert(self, guild_id: int, patch: dict):
        assert int(guild_id) == GID
        self.config.update(patch)
        return dict(self.config)


@pytest.fixture()
def store(monkeypatch):
    fake = FakeConfigStore(
        {"economy_settings_v1": {"enabled": True, "currency_name": "buds", "daily_amount": 250}}
    )
    monkeypatch.setattr(ed, "get_guild_config", fake.get)
    monkeypatch.setattr(ed, "upsert_guild_config", fake.upsert)
    return fake


@pytest.fixture()
def balances(monkeypatch):
    async def fake_totals(guild_id):
        assert int(guild_id) == GID
        return {"accounts": 42, "circulation": 98765}

    async def fake_leaderboard(guild_id, user_id, limit=10):
        assert int(user_id) == BOT_ID  # the bot itself is the caller
        return ([(777, 5000), (888, 3200)], None, 0)

    monkeypatch.setattr(ed, "economy_totals", fake_totals)
    monkeypatch.setattr(ed, "leaderboard", fake_leaderboard)
    return True


def test_snapshot_shape(store, balances):
    guild = FakeGuild()
    guild._members[777] = SimpleNamespace(display_name="Rich One", name="rich")
    snap = run(ed.build_economy_snapshot(guild, 10))
    assert snap["status"] == "ok"
    assert snap["settings"]["enabled"] is True
    assert snap["settings"]["currency_name"] == "buds"
    assert snap["settings"]["daily_amount"] == 250
    assert snap["settings"]["weekly_amount"] == 700  # service default
    assert snap["bounds"]["daily_amount"] == [1, 100000]
    assert snap["balances_available"] is True
    assert snap["totals"] == {"accounts": 42, "circulation": 98765}
    assert snap["leaderboard"][0] == {
        "rank": 1, "user_id": "777", "name": "Rich One", "balance": 5000,
    }
    assert snap["leaderboard"][1]["name"] is None  # unresolved member


def test_snapshot_storage_outage_degrades(store, monkeypatch):
    async def boom(guild_id):
        raise EconomyUnavailable("down")

    monkeypatch.setattr(ed, "economy_totals", boom)
    snap = run(ed.build_economy_snapshot(FakeGuild(), 10))
    assert snap["status"] == "ok"  # settings still served
    assert snap["balances_available"] is False
    assert snap["leaderboard"] == []


def test_apply_merges_and_verifies(store, balances):
    result = run(
        ed.apply_economy_settings(
            FakeGuild(), {"daily_amount": 500, "gambling_enabled": False}
        )
    )
    assert result["status"] == "ok"
    assert sorted(result["applied"]) == ["daily_amount", "gambling_enabled"]
    assert result["settings"]["daily_amount"] == 500
    assert result["settings"]["gambling_enabled"] is False
    # Untouched fields survive the merge.
    assert result["settings"]["currency_name"] == "buds"
    assert result["settings"]["enabled"] is True
    # And the write actually landed in the store.
    assert store.config["economy_settings_v1"]["daily_amount"] == 500


def test_apply_clamps_through_service_parser(store):
    result = run(ed.apply_economy_settings(FakeGuild(), {"earn_amount": 10**9}))
    assert result["status"] == "ok"
    assert result["settings"]["earn_amount"] == 1000  # MAX_EARN_AMOUNT


def test_apply_ignores_unknown_keys(store):
    result = run(
        ed.apply_economy_settings(FakeGuild(), {"drop_table": True, "daily_amount": 300})
    )
    assert result["applied"] == ["daily_amount"]
    assert "drop_table" not in store.config["economy_settings_v1"]


@pytest.fixture()
def fake_bot(monkeypatch):
    guild = FakeGuild()
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )
    return guild


def _cmd(action: str, payload: dict | None = None) -> dict:
    return {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": action,
        "payload": payload or {},
        "requested_by": "424242",
    }


def test_dispatch_economy_snapshot(fake_bot, monkeypatch):
    seen = {}

    async def fake_snapshot(guild, limit=10):
        seen["guild_id"] = guild.id
        seen["limit"] = limit
        return {"status": "ok"}

    monkeypatch.setattr(ed, "build_economy_snapshot", fake_snapshot)
    result = run(worker.execute_command(_cmd("economy_snapshot", {"limit": 15})))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "limit": 15}


def test_dispatch_economy_update_settings(fake_bot, monkeypatch):
    seen = {}

    async def fake_apply(guild, patch):
        seen["guild_id"] = guild.id
        seen["patch"] = patch
        return {"status": "ok", "applied": list(patch), "mismatches": []}

    monkeypatch.setattr(ed, "apply_economy_settings", fake_apply)
    result = run(
        worker.execute_command(
            _cmd("economy_update_settings", {"settings": {"enabled": True}})
        )
    )
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "patch": {"enabled": True}}


def test_dispatch_economy_update_requires_settings(fake_bot):
    with pytest.raises(RuntimeError, match="requires payload.settings"):
        run(worker.execute_command(_cmd("economy_update_settings", {})))
