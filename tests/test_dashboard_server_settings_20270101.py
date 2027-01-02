"""Dashboard server settings (2027-01-01): bot commands.

The dashboard's Server Settings page edits the server's basics — the
staff role and the modlog channel — through the bot-command queue:
both are top-level keys in the canonical guild config that the
dashboard cannot write directly. These tests prove:

- the snapshot returns the current ids with Discord names resolved;
- a config read failure degrades to storage_unavailable;
- the apply path validates ids against the guild (role must exist,
  channel must exist and be able to receive messages), writes via the
  guild-config path, clears via the config store's clear path on a
  null patch value, and verifies every patched field on read-back;
- unknown patch keys are ignored, never written;
- the worker dispatch reaches both functions with the command's guild.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stoney_verify import server_settings_dashboard as sd
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
STAFF_ROLE = 2001
MODLOG = 3001


def run(coro):
    return asyncio.run(coro)


def _text_channel(name: str):
    async def _send(*args, **kwargs):
        return None

    return SimpleNamespace(name=name, send=_send)


class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self._roles = {STAFF_ROLE: SimpleNamespace(name="Staff")}
        self._channels = {MODLOG: _text_channel("staff-logs")}

    def get_role(self, role_id: int):
        return self._roles.get(int(role_id))

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))


class FakeConfigStore:
    def __init__(self, initial: dict | None = None):
        self.config: dict = dict(initial or {})

    async def get(self, guild_id: int):
        assert int(guild_id) == GID
        return dict(self.config)

    async def upsert(self, guild_id: int, patch: dict):
        assert int(guild_id) == GID
        for key, value in patch.items():
            if key.startswith("__"):
                continue
            self.config[key] = value
        return dict(self.config)

    async def clear(self, guild_id: int, keys, *, source: str = ""):
        assert int(guild_id) == GID
        for key in keys:
            self.config.pop(key, None)
        return dict(self.config)


@pytest.fixture()
def store(monkeypatch):
    fake = FakeConfigStore({"staff_role_id": STAFF_ROLE, "modlog_channel_id": MODLOG})
    monkeypatch.setattr(sd, "get_guild_config", fake.get)
    monkeypatch.setattr(sd, "upsert_guild_config", fake.upsert)
    monkeypatch.setattr(sd, "clear_guild_config_keys", fake.clear)
    return fake


def test_snapshot_shape(store):
    snap = run(sd.build_server_settings_snapshot(FakeGuild()))
    assert snap["status"] == "ok"
    assert snap["settings"] == {"staff_role_id": STAFF_ROLE, "modlog_channel_id": MODLOG}
    assert snap["names"] == {"staff_role": "Staff", "modlog_channel": "staff-logs"}


def test_snapshot_storage_unavailable(monkeypatch):
    async def boom(guild_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(sd, "get_guild_config", boom)
    snap = run(sd.build_server_settings_snapshot(FakeGuild()))
    assert snap == {"status": "storage_unavailable"}


def test_apply_sets_and_verifies(store):
    guild = FakeGuild()
    guild._roles[2002] = SimpleNamespace(name="Moderator")
    result = run(sd.apply_server_settings(guild, {"staff_role_id": 2002}))
    assert result["status"] == "ok"
    assert result["applied"] == ["staff_role_id"]
    assert result["settings"]["staff_role_id"] == 2002
    assert result["names"]["staff_role"] == "Moderator"
    # Untouched field survives; the write actually landed.
    assert result["settings"]["modlog_channel_id"] == MODLOG
    assert store.config["staff_role_id"] == 2002


def test_apply_clears_on_null(store):
    result = run(sd.apply_server_settings(FakeGuild(), {"modlog_channel_id": None}))
    assert result["status"] == "ok"
    assert result["settings"]["modlog_channel_id"] is None
    assert "modlog_channel_id" not in store.config


def test_apply_rejects_unknown_role(store):
    result = run(sd.apply_server_settings(FakeGuild(), {"staff_role_id": 9999}))
    assert result["status"] == "invalid"
    assert "not a role" in result["error"]
    assert store.config["staff_role_id"] == STAFF_ROLE  # nothing written


def test_apply_rejects_voice_channel(store):
    guild = FakeGuild()
    guild._channels[3002] = SimpleNamespace(name="voice-hangout")  # no send attr
    result = run(sd.apply_server_settings(guild, {"modlog_channel_id": 3002}))
    assert result["status"] == "invalid"
    assert store.config["modlog_channel_id"] == MODLOG


def test_apply_ignores_unknown_keys(store):
    result = run(
        sd.apply_server_settings(FakeGuild(), {"drop_table": 1, "staff_role_id": STAFF_ROLE})
    )
    assert result["applied"] == ["staff_role_id"]
    assert "drop_table" not in store.config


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


def test_dispatch_snapshot(fake_bot, monkeypatch):
    seen = {}

    async def fake_snapshot(guild):
        seen["guild_id"] = guild.id
        return {"status": "ok"}

    monkeypatch.setattr(sd, "build_server_settings_snapshot", fake_snapshot)
    result = run(worker.execute_command(_cmd("server_settings_snapshot")))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID}


def test_dispatch_update_settings(fake_bot, monkeypatch):
    seen = {}

    async def fake_apply(guild, patch):
        seen["guild_id"] = guild.id
        seen["patch"] = patch
        return {"status": "ok", "applied": list(patch), "mismatches": []}

    monkeypatch.setattr(sd, "apply_server_settings", fake_apply)
    result = run(
        worker.execute_command(
            _cmd("server_settings_update", {"settings": {"staff_role_id": STAFF_ROLE}})
        )
    )
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "patch": {"staff_role_id": STAFF_ROLE}}


def test_dispatch_update_requires_settings(fake_bot):
    with pytest.raises(RuntimeError, match="requires payload.settings"):
        run(worker.execute_command(_cmd("server_settings_update", {})))
