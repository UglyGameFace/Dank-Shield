"""Dashboard revamp Slice 2 (2027-01-01): protection bot commands.

The dashboard's Protection page drives panic / raid / quarantine
through the bot-command queue. These tests prove the worker dispatch
reaches the bot's own functions (panic_mode_runtime, security depth
runtime) with the command's guild + payload, and that the shared
quarantine restore + manual raid engage/lift behave against fakes.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from stoney_verify import panic_mode_runtime as panic_runtime
from stoney_verify import security_depth_runtime as runtime
from stoney_verify.services import security_depth_service as svc
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Worker dispatch
# ---------------------------------------------------------------------------

class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self._roles: dict[int, object] = {}
        self._members: dict[int, object] = {}

    def get_role(self, role_id: int):
        return self._roles.get(int(role_id))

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


def test_dispatch_panic_engage_calls_bot_panic(fake_bot, monkeypatch):
    seen = {}

    async def fake_engage(guild, *, actor=None):
        seen["guild_id"] = guild.id
        seen["actor_id"] = actor.id
        seen["actor_name"] = actor.name
        return {"status": "engaged", "channels_changed": 3}

    monkeypatch.setattr(panic_runtime, "engage_panic_mode", fake_engage)
    result = run(worker.execute_command(_cmd("panic_engage", {"actor_name": "Owner"})))
    assert result["status"] == "engaged"
    assert seen == {"guild_id": GID, "actor_id": 424242, "actor_name": "Owner"}


def test_dispatch_panic_lift_calls_bot_panic(fake_bot, monkeypatch):
    async def fake_lift(guild, *, actor=None):
        return {"status": "lifted", "channels_changed": 3}

    monkeypatch.setattr(panic_runtime, "lift_panic_mode", fake_lift)
    result = run(worker.execute_command(_cmd("panic_lift")))
    assert result["status"] == "lifted"


def test_dispatch_raid_engage_and_lift(fake_bot, monkeypatch):
    async def fake_engage(guild, *, actor_label=""):
        return {"status": "engaged", "actor_label": actor_label}

    async def fake_lift(guild):
        return {"status": "lifted"}

    # execute_command imports these from security_depth_runtime at call
    # time; patch the source module.
    monkeypatch.setattr(runtime, "engage_raid_mode", fake_engage)
    monkeypatch.setattr(runtime, "lift_raid_mode", fake_lift)
    engaged = run(worker.execute_command(_cmd("raid_engage", {"actor_name": "Owner"})))
    assert engaged["status"] == "engaged"
    lifted = run(worker.execute_command(_cmd("raid_lift")))
    assert lifted["status"] == "lifted"


def test_dispatch_quarantine_restore_requires_user_id(fake_bot):
    with pytest.raises(RuntimeError):
        run(worker.execute_command(_cmd("quarantine_restore", {})))


def test_dispatch_quarantine_restore_calls_shared_restore(fake_bot, monkeypatch):
    async def fake_restore(guild, user_id):
        return {"status": "restored", "granted": ["Member"], "skipped": [], "user_id": user_id}

    monkeypatch.setattr(runtime, "restore_quarantine_roles", fake_restore)
    result = run(worker.execute_command(_cmd("quarantine_restore", {"user_id": "777"})))
    assert result["status"] == "restored"
    assert result["user_id"] == 777


def test_dispatch_unknown_action_still_rejected(fake_bot):
    with pytest.raises(RuntimeError):
        run(worker.execute_command(_cmd("panic_now_please")))


# ---------------------------------------------------------------------------
# Shared quarantine restore
# ---------------------------------------------------------------------------

def _wire_restore(monkeypatch, *, save, member):
    async def fake_fetch(guild_id, user_id):
        return save

    marked = {}

    async def fake_mark(guild_id, user_id):
        marked["guild_id"] = guild_id
        marked["user_id"] = user_id

    monkeypatch.setattr(runtime.svc, "fetch_quarantine", fake_fetch)
    monkeypatch.setattr(runtime.svc, "mark_quarantine_restored", fake_mark)
    monkeypatch.setattr(runtime, "_role_blocker", lambda guild, role: None if role else "role missing")
    return marked


def test_restore_quarantine_roles_grants_and_marks(monkeypatch):
    role = SimpleNamespace(id=55, name="Member")
    member = SimpleNamespace(id=777, roles=[], add_roles=AsyncMock())
    guild = FakeGuild()
    guild._roles = {55: role}
    guild._members = {777: member}
    marked = _wire_restore(
        monkeypatch,
        save={"role_ids": [55], "restored_at": None},
        member=member,
    )
    result = run(runtime.restore_quarantine_roles(guild, 777))
    assert result["status"] == "restored"
    assert result["granted"] == ["Member"]
    member.add_roles.assert_awaited_once()
    assert marked == {"guild_id": GID, "user_id": 777}


def test_restore_quarantine_roles_member_absent_keeps_save(monkeypatch):
    guild = FakeGuild()
    marked = _wire_restore(
        monkeypatch,
        save={"role_ids": [55], "restored_at": None},
        member=None,
    )
    result = run(runtime.restore_quarantine_roles(guild, 777))
    assert result["status"] == "member_absent"
    assert marked == {}


def test_restore_quarantine_roles_already_closed(monkeypatch):
    guild = FakeGuild()
    _wire_restore(monkeypatch, save=None, member=None)
    result = run(runtime.restore_quarantine_roles(guild, 777))
    assert result["status"] == "already_closed"


# ---------------------------------------------------------------------------
# Manual raid engage / lift
# ---------------------------------------------------------------------------

def _wire_raid(monkeypatch, config):
    writes: list[dict] = []

    async def fake_get(guild_id):
        return dict(config)

    async def fake_upsert(guild_id, patch):
        writes.append(patch)
        config.update(patch)

    async def fake_pause(guild, paused):
        writes.append({"invites_paused": paused})

    async def fake_modlog(guild, embed):
        writes.append({"modlog": embed.title})

    monkeypatch.setattr(runtime, "get_guild_config", fake_get)
    monkeypatch.setattr(runtime, "upsert_guild_config", fake_upsert)
    monkeypatch.setattr(runtime.panic_mode_runtime, "_set_invites_paused", fake_pause)
    monkeypatch.setattr(runtime, "_post_modlog", fake_modlog)
    return writes


def test_engage_raid_mode_writes_until_and_pauses_invites(monkeypatch):
    config: dict = {svc.SETTINGS_KEY: {"raid_duration_minutes": 45, "raid_min_account_age_days": 7}}
    writes = _wire_raid(monkeypatch, config)
    result = run(runtime.engage_raid_mode(SimpleNamespace(id=GID), actor_label="Owner"))
    assert result["status"] == "engaged"
    until = svc.parse_until(result["until"])
    assert until is not None and until > datetime.now(timezone.utc)
    assert {"invites_paused": True} in writes
    assert svc.raid_active(config, now=datetime.now(timezone.utc)) is True


def test_engage_raid_mode_idempotent(monkeypatch):
    until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    config: dict = {svc.RAID_UNTIL_KEY: until}
    _wire_raid(monkeypatch, config)
    result = run(runtime.engage_raid_mode(SimpleNamespace(id=GID)))
    assert result["status"] == "already_active"


def test_lift_raid_mode_clears_state(monkeypatch):
    until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    config: dict = {svc.RAID_UNTIL_KEY: until}
    writes = _wire_raid(monkeypatch, config)
    result = run(runtime.lift_raid_mode(SimpleNamespace(id=GID)))
    assert result["status"] == "lifted"
    assert config[svc.RAID_UNTIL_KEY] == ""
    assert {"invites_paused": False} in writes


def test_lift_raid_mode_not_active(monkeypatch):
    config: dict = {}
    _wire_raid(monkeypatch, config)
    result = run(runtime.lift_raid_mode(SimpleNamespace(id=GID)))
    assert result["status"] == "not_active"


# ---------------------------------------------------------------------------
# Quarantine list (dashboard reads it through the bot — the table lives
# in the bot's own Postgres, not in the dashboard's Supabase)
# ---------------------------------------------------------------------------

class _ListCursor:
    def __init__(self, rows):
        self._rows = rows
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.queries.append((sql, params))

    def fetchall(self):
        return self._rows


class _ListConnection:
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _ListCursor(self._rows)


def test_list_quarantine_sync_shapes_rows(monkeypatch):
    stamp = datetime(2027, 1, 1, 9, 30, tzinfo=timezone.utc)
    rows = [(777, [55, 56], "tripped anti-nuke", stamp), (888, [], "honeypot", stamp)]
    monkeypatch.setattr(svc, "_connect", lambda: _ListConnection(rows))
    out = svc.list_quarantine_sync(GID)
    assert out[0] == {"user_id": 777, "role_ids": [55, 56], "reason": "tripped anti-nuke", "created_at": stamp.isoformat()}
    assert out[1]["role_ids"] == []


def test_list_quarantine_entries_resolves_names(monkeypatch):
    async def fake_list(guild_id):
        return [{"user_id": 777, "role_ids": [55], "reason": "anti-nuke", "created_at": "2027-01-01T09:30:00+00:00"}]

    monkeypatch.setattr(runtime.svc, "list_quarantine", fake_list)
    guild = FakeGuild()
    guild._members = {777: SimpleNamespace(id=777, display_name="newleaf_99", name="newleaf_99")}
    result = run(runtime.list_quarantine_entries(guild))
    assert result["status"] == "ok"
    assert result["entries"][0]["username"] == "newleaf_99"
    assert result["entries"][0]["role_count"] == 1


def test_dispatch_quarantine_list(fake_bot, monkeypatch):
    async def fake_entries(guild):
        return {"status": "ok", "entries": [{"user_id": "777"}]}

    monkeypatch.setattr(runtime, "list_quarantine_entries", fake_entries)
    result = run(worker.execute_command(_cmd("quarantine_list")))
    assert result["status"] == "ok"
    assert result["entries"][0]["user_id"] == "777"
