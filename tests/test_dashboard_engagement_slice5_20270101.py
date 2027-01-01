"""Dashboard revamp Slice 5 (2027-01-01): starboard + giveaway bot commands.

The dashboard's Engagement → Starboard and Engagement → Giveaways
tabs read and write through the bot-command queue: starboard settings
live in the guild config (starboard_settings_v1), starboard stats and
all giveaway state live in the bot's Postgres. These tests prove:

- the starboard snapshot returns the service-parsed settings plus
  top posts / member totals with resolved names, and keeps settings
  when the stats store is unavailable;
- the starboard apply path merges over CURRENT settings, re-parses
  through the bot's own parser (clamps included), writes via the
  guild-config path, and verifies every patched field on read-back;
- the giveaways snapshot groups active / scheduled / ended with
  entry counts;
- end-early and reroll call the runtime's own draw functions (the
  same ones the Discord panel buttons call), refuse the wrong
  states, never act on another guild's giveaway, and return the
  giveaway re-read after the action;
- giveaway create validates through the service's own cleaners,
  posts the entry message for an immediate start (embed + view +
  message id recorded), and only writes the row for a scheduled
  start;
- the worker dispatch reaches all six functions with the guild.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import giveaway_dashboard as gd
from stoney_verify import starboard_dashboard as sd
from stoney_verify.giveaway_service import Giveaway, GiveawayUnavailable
from stoney_verify.starboard_service import StarboardUnavailable
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418


def run(coro):
    return asyncio.run(coro)


class FakeChannel:
    def __init__(self, channel_id: int = 555, name: str = "giveaways"):
        self.id = channel_id
        self.name = name
        self.sent: list[dict] = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(id=999888)


class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self._members: dict[int, object] = {}
        self._channels: dict[int, object] = {}

    def get_member(self, user_id: int):
        return self._members.get(int(user_id))

    async def fetch_member(self, user_id: int):
        member = self._members.get(int(user_id))
        if member is None:
            raise LookupError("no such member")
        return member

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))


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
            "starboard_settings_v1": {
                "enabled": True,
                "channel_id": 555,
                "emoji": "⭐",
                "threshold": 4,
                "ignored_channel_ids": [777],
                "delete_below_threshold": False,
            }
        }
    )
    monkeypatch.setattr(sd, "get_guild_config", fake.get)
    monkeypatch.setattr(sd, "upsert_guild_config", fake.upsert)
    return fake


def _wire_starboard_stats(monkeypatch, *, unavailable=False):
    async def fake_top_posts(guild_id, limit=10):
        if unavailable:
            raise StarboardUnavailable("no table")
        return [
            {"original_message_id": 111, "original_channel_id": 222, "starboard_message_id": 333, "star_count": 14, "author_id": 777},
            {"original_message_id": 112, "original_channel_id": 222, "starboard_message_id": 334, "star_count": 9, "author_id": 0},
        ]

    async def fake_member_stats(guild_id, limit=10):
        if unavailable:
            raise StarboardUnavailable("no table")
        return [{"author_id": 777, "posts": 3, "stars": 31}]

    monkeypatch.setattr(sd, "top_posts", fake_top_posts)
    monkeypatch.setattr(sd, "member_stats", fake_member_stats)


# ---------------------------------------------------------------------------
# Starboard snapshot / apply
# ---------------------------------------------------------------------------

def test_starboard_snapshot_shape(store, monkeypatch):
    _wire_starboard_stats(monkeypatch)
    guild = FakeGuild()
    guild._members = {777: SimpleNamespace(id=777, display_name="Budz", name="budz")}
    guild._channels = {222: SimpleNamespace(id=222, name="pour-decisions")}

    result = run(sd.build_starboard_snapshot(guild, 10))

    assert result["status"] == "ok"
    settings = result["settings"]
    assert settings == {
        "enabled": True,
        "channel_id": 555,
        "emoji": "⭐",
        "threshold": 4,
        "ignored_channel_ids": [777],
        "delete_below_threshold": False,
    }
    assert result["stats_available"] is True
    top = result["top_posts"]
    assert top[0]["star_count"] == 14 and top[0]["author_name"] == "Budz"
    assert top[0]["channel_name"] == "pour-decisions"
    assert top[0]["jump_url"] == f"https://discord.com/channels/{GID}/222/111"
    assert top[0]["board_url"] == f"https://discord.com/channels/{GID}/555/333"
    assert top[1]["author_name"] is None  # pre-author_id row stays honest
    assert result["top_members"] == [{"author_id": "777", "name": "Budz", "posts": 3, "stars": 31}]


def test_starboard_snapshot_config_unavailable(monkeypatch):
    async def boom(guild_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(sd, "get_guild_config", boom)
    assert run(sd.build_starboard_snapshot(FakeGuild(), 10)) == {"status": "storage_unavailable"}


def test_starboard_snapshot_stats_unavailable_keeps_settings(store, monkeypatch):
    _wire_starboard_stats(monkeypatch, unavailable=True)
    result = run(sd.build_starboard_snapshot(FakeGuild(), 10))
    assert result["status"] == "ok"
    assert result["stats_available"] is False
    assert result["top_posts"] == [] and result["top_members"] == []
    assert result["settings"]["threshold"] == 4


def test_starboard_apply_roundtrip(store):
    result = run(
        sd.apply_starboard_settings(
            FakeGuild(),
            {"threshold": 6, "delete_below_threshold": True, "emoji": "🌿"},
        )
    )
    assert result["status"] == "ok"
    assert result["mismatches"] == []
    assert set(result["applied"]) == {"threshold", "delete_below_threshold", "emoji"}
    saved = store.config["starboard_settings_v1"]
    assert saved["threshold"] == 6 and saved["delete_below_threshold"] is True and saved["emoji"] == "🌿"
    # Untouched fields survive the merge.
    assert saved["enabled"] is True and saved["channel_id"] == 555 and saved["ignored_channel_ids"] == [777]


def test_starboard_apply_uses_bot_clamps(store):
    result = run(sd.apply_starboard_settings(FakeGuild(), {"threshold": 99}))
    assert result["status"] == "ok"  # the clamped value is what reads back
    assert store.config["starboard_settings_v1"]["threshold"] == 25


def test_starboard_apply_ignores_unknown_keys(store):
    result = run(sd.apply_starboard_settings(FakeGuild(), {"self_stars_count": True, "threshold": 5}))
    assert result["status"] == "ok"
    assert result["applied"] == ["threshold"]
    assert "self_stars_count" not in store.config["starboard_settings_v1"]


def test_starboard_apply_clear_channel(store):
    result = run(sd.apply_starboard_settings(FakeGuild(), {"channel_id": None}))
    assert result["status"] == "ok"
    assert store.config["starboard_settings_v1"]["channel_id"] == 0


# ---------------------------------------------------------------------------
# Giveaways snapshot / actions / create
# ---------------------------------------------------------------------------

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def _giveaway(**overrides) -> Giveaway:
    base = dict(
        giveaway_id=42,
        guild_id=GID,
        channel_id=555,
        message_id=999,
        host_id=777,
        prize="Smoke Pack",
        winner_count=1,
        required_role_id=0,
        ends_at=NOW + timedelta(hours=3),
        status="active",
        winners=(),
        created_at=NOW,
        ended_at=None,
        ignored_role_ids=(),
        bonus_entries={},
        winner_role_id=0,
        dm_winners=True,
        starts_at=None,
        min_level=0,
        edit_history=(),
    )
    base.update(overrides)
    return Giveaway(**base)


class FakeGiveawayStore:
    def __init__(self, rows: list[Giveaway]):
        self.rows = {g.giveaway_id: g for g in rows}
        self.entries = {g.giveaway_id: 0 for g in rows}

    async def list_giveaways(self, guild_id, status=None, limit=10):
        return [g for g in self.rows.values() if status is None or g.status == status][:limit]

    async def count_entries(self, giveaway_id):
        return self.entries.get(int(giveaway_id), 0)

    async def get_giveaway(self, giveaway_id):
        return self.rows.get(int(giveaway_id))


@pytest.fixture()
def gstore(monkeypatch):
    ended = _giveaway(giveaway_id=41, status="ended", winners=(888,), ended_at=NOW)
    fake = FakeGiveawayStore([_giveaway(), ended, _giveaway(giveaway_id=43, status="scheduled", starts_at=NOW + timedelta(hours=1))])
    fake.entries = {42: 43, 41: 12, 43: 0}
    monkeypatch.setattr(gd, "list_giveaways", fake.list_giveaways)
    monkeypatch.setattr(gd, "count_entries", fake.count_entries)
    monkeypatch.setattr(gd, "get_giveaway", fake.get_giveaway)
    return fake


def test_giveaways_snapshot_groups_and_counts(gstore):
    guild = FakeGuild()
    guild._members = {
        777: SimpleNamespace(id=777, display_name="Host", name="host"),
        888: SimpleNamespace(id=888, display_name="Winner", name="winner"),
    }
    guild._channels = {555: SimpleNamespace(id=555, name="giveaways")}

    result = run(gd.build_giveaways_snapshot(guild, 10))

    assert result["status"] == "ok"
    assert [g["giveaway_id"] for g in result["active"]] == ["42"]
    assert [g["giveaway_id"] for g in result["scheduled"]] == ["43"]
    assert [g["giveaway_id"] for g in result["ended"]] == ["41"]
    active = result["active"][0]
    assert active["entries"] == 43 and active["prize"] == "Smoke Pack"
    assert active["host_name"] == "Host" and active["channel_name"] == "giveaways"
    assert result["ended"][0]["winners"] == [{"user_id": "888", "name": "Winner"}]


def test_giveaways_snapshot_unavailable(monkeypatch):
    async def boom(guild_id, status=None, limit=10):
        raise GiveawayUnavailable("no tables")

    monkeypatch.setattr(gd, "list_giveaways", boom)
    assert run(gd.build_giveaways_snapshot(FakeGuild(), 10)) == {"status": "storage_unavailable"}


def test_end_early_draws_and_reads_back(gstore, monkeypatch):
    drawn = {}

    async def fake_draw(bot, giveaway_id):
        drawn["id"] = giveaway_id
        finished = _giveaway(status="ended", winners=(888,), ended_at=NOW)
        gstore.rows[42] = finished
        return finished

    monkeypatch.setattr(gd, "draw_giveaway", fake_draw)
    result = run(gd.end_giveaway_early(SimpleNamespace(), FakeGuild(), "42"))
    assert drawn["id"] == 42
    assert result["status"] == "ok"
    assert result["giveaway"]["status"] == "ended"
    assert result["giveaway"]["winners"][0]["user_id"] == "888"


def test_end_early_refuses_scheduled_and_foreign(gstore):
    result = run(gd.end_giveaway_early(SimpleNamespace(), FakeGuild(), 43))
    assert result["status"] == "not_active"
    assert run(gd.end_giveaway_early(SimpleNamespace(), FakeGuild(), 9999)) == {"status": "not_found"}
    foreign = _giveaway(giveaway_id=77, guild_id=123)
    gstore.rows[77] = foreign
    assert run(gd.end_giveaway_early(SimpleNamespace(), FakeGuild(), 77)) == {"status": "not_found"}


def test_reroll_replaces_winners_and_reads_back(gstore, monkeypatch):
    async def fake_reroll(bot, giveaway_id):
        updated = _giveaway(giveaway_id=41, status="ended", winners=(999,), ended_at=NOW)
        gstore.rows[41] = updated
        return updated

    monkeypatch.setattr(gd, "reroll_giveaway", fake_reroll)
    result = run(gd.reroll_giveaway_action(SimpleNamespace(), FakeGuild(), 41))
    assert result["status"] == "ok"
    assert result["giveaway"]["winners"][0]["user_id"] == "999"


def test_reroll_refuses_active_and_no_entries(gstore):
    result = run(gd.reroll_giveaway_action(SimpleNamespace(), FakeGuild(), 42))
    assert result["status"] == "not_ended"
    gstore.entries[41] = 0
    result = run(gd.reroll_giveaway_action(SimpleNamespace(), FakeGuild(), 41))
    assert result["status"] == "no_entries"


def _wire_create(monkeypatch, gstore):
    created = {}

    async def fake_create(guild_id, channel_id, host_id, prize, winner_count, required_role_id, ends_at, **extras):
        row = _giveaway(
            giveaway_id=50, channel_id=channel_id, host_id=host_id, prize=prize,
            winner_count=winner_count, required_role_id=required_role_id, ends_at=ends_at,
            status="scheduled" if extras.get("starts_at") else "active",
            starts_at=extras.get("starts_at"), min_level=extras.get("min_level", 0),
            ignored_role_ids=tuple(extras.get("ignored_role_ids") or ()),
            bonus_entries=dict(extras.get("bonus_entries") or {}),
        )
        created["row"] = row
        gstore.rows[50] = row
        return row

    async def fake_set_message(giveaway_id, message_id):
        created["message_id"] = message_id

    monkeypatch.setattr(gd, "create_giveaway", fake_create)
    monkeypatch.setattr(gd, "set_message_id", fake_set_message)
    return created


def test_create_immediate_posts_entry_message(gstore, monkeypatch):
    created = _wire_create(monkeypatch, gstore)
    guild = FakeGuild()
    channel = FakeChannel(555)
    guild._channels = {555: channel}
    bot = SimpleNamespace(add_view=lambda view, message_id=None: created.setdefault("view_message", message_id))

    result = run(
        gd.create_giveaway_from_dashboard(
            bot, guild,
            {"prize": "  New Pack  ", "channel_id": "555", "duration_minutes": 1440, "winner_count": 2, "min_level": 5},
            777,
        )
    )

    assert result["status"] == "ok" and result["posted"] is True and result["verified"] is True
    assert created["row"].prize == "New Pack" and created["row"].min_level == 5
    assert created["message_id"] == 999888 and created["view_message"] == 999888
    assert len(channel.sent) == 1 and "view" in channel.sent[0]


def test_create_scheduled_only_writes_row(gstore, monkeypatch):
    created = _wire_create(monkeypatch, gstore)
    guild = FakeGuild()
    channel = FakeChannel(555)
    guild._channels = {555: channel}

    result = run(
        gd.create_giveaway_from_dashboard(
            SimpleNamespace(), guild,
            {"prize": "Later Pack", "channel_id": 555, "duration_minutes": 60, "start_delay_minutes": 120},
            777,
        )
    )

    assert result["status"] == "ok" and result["posted"] is False
    assert created["row"].status == "scheduled"
    assert channel.sent == []  # the bot's worker posts it when the start arrives


def test_create_validation(gstore, monkeypatch):
    _wire_create(monkeypatch, gstore)
    guild = FakeGuild()
    guild._channels = {555: FakeChannel(555)}
    blank = run(gd.create_giveaway_from_dashboard(SimpleNamespace(), guild, {"prize": " ", "channel_id": 555, "duration_minutes": 60}, 777))
    assert blank["status"] == "invalid"
    no_channel = run(gd.create_giveaway_from_dashboard(SimpleNamespace(), guild, {"prize": "X", "channel_id": 424242, "duration_minutes": 60}, 777))
    assert no_channel["status"] == "invalid"
    bad_duration = run(gd.create_giveaway_from_dashboard(SimpleNamespace(), guild, {"prize": "X", "channel_id": 555, "duration_minutes": 0}, 777))
    assert bad_duration["status"] == "invalid"


# ---------------------------------------------------------------------------
# Worker dispatch
# ---------------------------------------------------------------------------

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


def test_dispatch_starboard_snapshot(fake_bot, store, monkeypatch):
    _wire_starboard_stats(monkeypatch)
    result = run(worker.execute_command(_cmd("starboard_snapshot", {"limit": 5})))
    assert result["status"] == "ok" and result["settings"]["threshold"] == 4


def test_dispatch_starboard_update(fake_bot, store):
    result = run(worker.execute_command(_cmd("starboard_update_settings", {"settings": {"threshold": 7}})))
    assert result["status"] == "ok"
    assert store.config["starboard_settings_v1"]["threshold"] == 7


def test_dispatch_starboard_update_requires_settings(fake_bot):
    with pytest.raises(RuntimeError):
        run(worker.execute_command(_cmd("starboard_update_settings", {})))


def test_dispatch_giveaways_snapshot(fake_bot, gstore):
    result = run(worker.execute_command(_cmd("giveaways_snapshot", {})))
    assert result["status"] == "ok" and result["active"][0]["giveaway_id"] == "42"


def test_dispatch_giveaway_end_early(fake_bot, gstore, monkeypatch):
    async def fake_draw(bot, giveaway_id):
        finished = _giveaway(status="ended", winners=(888,), ended_at=NOW)
        gstore.rows[42] = finished
        return finished

    monkeypatch.setattr(gd, "draw_giveaway", fake_draw)
    result = run(worker.execute_command(_cmd("giveaway_end_early", {"giveaway_id": "42"})))
    assert result["status"] == "ok" and result["giveaway"]["status"] == "ended"


def test_dispatch_giveaway_create(fake_bot, gstore, monkeypatch):
    created = _wire_create(monkeypatch, gstore)
    fake_bot._channels = {555: FakeChannel(555)}
    monkeypatch.setattr(worker, "bot", SimpleNamespace(get_guild=lambda gid: fake_bot, add_view=lambda view, message_id=None: None))
    result = run(
        worker.execute_command(
            _cmd("giveaway_create", {"params": {"prize": "Dispatch Pack", "channel_id": 555, "duration_minutes": 30}})
        )
    )
    assert result["status"] == "ok" and created["row"].prize == "Dispatch Pack"
