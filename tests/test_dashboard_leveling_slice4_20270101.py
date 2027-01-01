"""Dashboard revamp Slice 4 (2027-01-01): leveling bot commands.

The dashboard's Engagement → Leveling page reads and writes leveling
through the bot-command queue: settings live in the guild config
(leveling_settings_v1) and XP rows in the bot's Postgres, neither of
which the dashboard can touch directly. These tests prove:

- the snapshot returns the service-parsed settings (payload shape),
  the leaderboard with resolved names + level progress, the static
  choice lists, and the fixed message-XP rule labelled as fixed;
- the apply path merges a patch over the CURRENT settings (runtime
  state like the announce shuffle-bag survives), re-parses through
  the bot's own parser (clamps included), writes via the guild-config
  path, and verifies every patched field on read-back;
- the worker dispatch reaches both functions with the command's guild.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from stoney_verify import leveling_dashboard as ld
from stoney_verify.leveling_service import LevelingUnavailable
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418


def run(coro):
    return asyncio.run(coro)


class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self._members: dict[int, object] = {}

    def get_member(self, user_id: int):
        return self._members.get(int(user_id))

    async def fetch_member(self, user_id: int):
        member = self._members.get(int(user_id))
        if member is None:
            raise LookupError("no such member")
        return member


class FakeConfigStore:
    """In-memory stand-in for guild_config get/upsert."""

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
        {
            "leveling_settings_v1": {
                "enabled": True,
                "voice_xp_per_minute": 5,
                "rewards": {"10": 555},
                "announce_pack": "general",
                "announce_pack_bag": [3, 7],
                "announce_pack_last": 1,
            }
        }
    )
    monkeypatch.setattr(ld, "get_guild_config", fake.get)
    monkeypatch.setattr(ld, "upsert_guild_config", fake.upsert)
    return fake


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


def _wire_leaderboard(monkeypatch, rows=None, *, unavailable=False):
    async def fake_leaderboard(guild_id, *, limit=10):
        if unavailable:
            raise LevelingUnavailable("no table")
        return list(rows or [])

    monkeypatch.setattr(ld, "leaderboard", fake_leaderboard)


def test_snapshot_shape_settings_and_leaderboard(store, monkeypatch):
    _wire_leaderboard(
        monkeypatch,
        rows=[
            {"rank": 1, "user_id": 777, "xp": 250},
            {"rank": 2, "user_id": 888, "xp": 100},
        ],
    )
    guild = FakeGuild()
    guild._members = {777: SimpleNamespace(id=777, display_name="leafy", name="leafy")}

    result = run(ld.build_leveling_snapshot(guild, 10))

    assert result["status"] == "ok"
    settings = result["settings"]
    assert settings["enabled"] is True
    assert settings["voice_xp_per_minute"] == 5
    assert settings["rewards"] == {"10": 555}
    assert settings["message_xp"] == {"min": 15, "max": 25, "cooldown_seconds": 60}
    assert settings["announce_pack_label"] == "General"
    assert settings["double_xp_status"] is None
    board = result["leaderboard"]
    assert result["leaderboard_available"] is True
    assert board[0]["user_id"] == "777" and board[0]["name"] == "leafy"
    # xp 250 -> level 2 (100), 150 into the level, 200 needed -> 75%.
    assert board[0]["level"] == 2 and board[0]["progress_pct"] == 75
    assert board[1]["name"] is None  # unresolvable member stays honest
    pack_keys = {row["key"] for row in result["packs"]}
    assert {"general", "stoner_gaming"} <= pack_keys
    color_keys = {row["key"] for row in result["rank_card_colors"]}
    assert "gold" in color_keys


def test_snapshot_config_unavailable(store, monkeypatch):
    async def boom(guild_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(ld, "get_guild_config", boom)
    result = run(ld.build_leveling_snapshot(FakeGuild(), 10))
    assert result == {"status": "storage_unavailable"}


def test_snapshot_leaderboard_unavailable_keeps_settings(store, monkeypatch):
    _wire_leaderboard(monkeypatch, unavailable=True)
    result = run(ld.build_leveling_snapshot(FakeGuild(), 10))
    assert result["status"] == "ok"
    assert result["leaderboard_available"] is False
    assert result["leaderboard"] == []
    assert result["settings"]["enabled"] is True


def test_apply_roundtrip_and_preserves_runtime_state(store):
    result = run(
        ld.apply_leveling_settings(
            FakeGuild(),
            {"voice_xp_per_minute": 9, "global_multiplier": 1.5, "announce_mode": "dm"},
        )
    )
    assert result["status"] == "ok"
    assert result["mismatches"] == []
    assert set(result["applied"]) == {"voice_xp_per_minute", "global_multiplier", "announce_mode"}
    saved = store.config["leveling_settings_v1"]
    assert saved["voice_xp_per_minute"] == 9
    assert saved["global_multiplier"] == 1.5
    assert saved["announce_mode"] == "dm"
    # Untouched fields survive the merge — rewards and the shuffle bag.
    assert saved["rewards"] == {"10": 555}
    assert saved["announce_pack_bag"] == [3, 7]
    assert saved["announce_pack_last"] == 1
    assert result["settings"]["voice_xp_per_minute"] == 9


def test_apply_uses_bot_clamps(store):
    result = run(
        ld.apply_leveling_settings(
            FakeGuild(),
            {"voice_xp_per_minute": 999, "global_multiplier": 99},
        )
    )
    assert result["status"] == "ok"  # clamped values are what read back
    assert store.config["leveling_settings_v1"]["voice_xp_per_minute"] == 100
    assert store.config["leveling_settings_v1"]["global_multiplier"] == 5.0


def test_apply_pack_switch_resets_bag(store):
    result = run(ld.apply_leveling_settings(FakeGuild(), {"announce_pack": "gaming"}))
    assert result["status"] == "ok"
    saved = store.config["leveling_settings_v1"]
    assert saved["announce_pack"] == "gaming"
    assert saved["announce_pack_bag"] == []
    assert saved["announce_pack_last"] == -1


def test_apply_ignores_uneditable_keys(store):
    result = run(
        ld.apply_leveling_settings(
            FakeGuild(),
            {"announce_pack_bag": [1, 2, 3], "bogus_key": True, "enabled": False},
        )
    )
    assert result["status"] == "ok"
    assert result["applied"] == ["enabled"]
    saved = store.config["leveling_settings_v1"]
    assert saved["announce_pack_bag"] == [3, 7]  # patch could not touch it
    assert "bogus_key" not in saved
    assert saved["enabled"] is False


def test_apply_double_xp_start_and_clear(store):
    before = time.time()
    result = run(
        ld.apply_leveling_settings(
            FakeGuild(),
            {"double_xp_action": "start", "double_xp_hours": 3, "double_xp_multiplier": 2.0},
        )
    )
    assert result["status"] == "ok"
    window = store.config["leveling_settings_v1"]["double_xp"]
    assert before - 2 <= window["start_ts"] <= time.time() + 2
    assert abs(window["end_ts"] - window["start_ts"] - 3 * 3600) < 2
    assert window["multiplier"] == 2.0
    assert result["settings"]["double_xp_status"]["state"] == "active"

    result = run(ld.apply_leveling_settings(FakeGuild(), {"double_xp_action": "clear"}))
    assert result["status"] == "ok"
    assert "double_xp" not in store.config["leveling_settings_v1"]


def test_dispatch_leveling_snapshot(fake_bot, monkeypatch):
    seen = {}

    async def fake_snapshot(guild, limit=10):
        seen["guild_id"] = guild.id
        seen["limit"] = limit
        return {"status": "ok"}

    monkeypatch.setattr(ld, "build_leveling_snapshot", fake_snapshot)
    result = run(worker.execute_command(_cmd("leveling_snapshot", {"limit": 15})))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "limit": 15}


def test_dispatch_leveling_update_settings(fake_bot, monkeypatch):
    seen = {}

    async def fake_apply(guild, patch):
        seen["guild_id"] = guild.id
        seen["patch"] = patch
        return {"status": "ok", "applied": list(patch), "mismatches": []}

    monkeypatch.setattr(ld, "apply_leveling_settings", fake_apply)
    result = run(
        worker.execute_command(
            _cmd("leveling_update_settings", {"settings": {"enabled": True}})
        )
    )
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "patch": {"enabled": True}}


def test_dispatch_leveling_update_requires_settings(fake_bot):
    with pytest.raises(RuntimeError, match="requires payload.settings"):
        run(worker.execute_command(_cmd("leveling_update_settings", {})))
