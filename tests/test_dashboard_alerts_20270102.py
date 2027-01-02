"""Dashboard social alerts wiring (2027-01-02): bot commands.

The dashboard's Engagement → Alerts tab reads and writes social
alerts through the bot-command queue: follows live in the bot's
Postgres (dank_social_follows) and the on/off switch + alert channel
in the guild config (social_alerts_settings_v1), neither of which the
dashboard can touch directly. These tests prove:

- the snapshot returns the parsed settings, the resolved alert
  channel name, the stored follows, the follow cap, and an honest
  per-source capability block (Twitch dormant without env keys);
- a follows-storage outage degrades the snapshot to
  follows_available False (settings still returned) instead of
  failing the whole command, and a config read failure degrades to
  storage_unavailable;
- add classifies the pasted input through the service's own
  classify_input (YouTube @handles rejected with its explanation),
  stores through the service, and verifies on read-back — including
  the already-following and cap-reached paths;
- remove verifies the follow is gone on read-back;
- the master switch and the alert channel write through the guild
  config and verify on read-back (the Discord panel's own save path);
- the worker dispatch reaches every function with the command's
  guild, and malformed payloads raise.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stoney_verify import social_alerts_dashboard as ad
from stoney_verify.social_alerts_service import (
    FollowCapReached,
    SocialAlertsUnavailable,
)
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
ALERT_CHANNEL = 3001
ACTOR = 424242
YT_CHANNEL_ID = "UC0123456789abcdefghijkl"  # UC + 22 chars


def run(coro):
    return asyncio.run(coro)


def _text_channel(name: str):
    async def _send(*args, **kwargs):
        return None

    return SimpleNamespace(name=name, send=_send)


class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self._channels = {ALERT_CHANNEL: _text_channel("announcements")}

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))


def _follow(source_type: str, source_key: str, display_name: str = "") -> dict:
    return {
        "guild_id": GID,
        "source_type": source_type,
        "source_key": source_key,
        "feed_url": f"https://example.com/{source_key}",
        "display_name": display_name or source_key,
        "last_polled_at": None,
        "alert_template": "",
        "ping_role_id": 0,
        "keywords": "",
        "twitch_end_mode": "summary",
        "live_message_id": 0,
        "live_channel_id": 0,
        "live_stream_id": "",
        "live_title": "",
    }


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


class FakeFollowStore:
    def __init__(self, initial: list | None = None):
        self.follows: list[dict] = list(initial or [])

    async def list(self, guild_id: int):
        assert int(guild_id) == GID
        return [dict(f) for f in self.follows]

    async def add(self, guild_id: int, spec, created_by: int):
        assert int(guild_id) == GID
        for f in self.follows:
            if f["source_type"] == spec.source_type and f["source_key"] == spec.source_key:
                return False
        row = _follow(spec.source_type, spec.source_key, spec.display_name)
        row["feed_url"] = spec.feed_url
        self.follows.append(row)
        return True

    async def remove(self, guild_id: int, source_type: str, source_key: str):
        assert int(guild_id) == GID
        before = len(self.follows)
        self.follows = [
            f for f in self.follows
            if not (f["source_type"] == source_type and f["source_key"] == source_key)
        ]
        return len(self.follows) != before


@pytest.fixture()
def stores(monkeypatch):
    config = FakeConfigStore(
        {"social_alerts_settings_v1": {"enabled": True, "channel_id": ALERT_CHANNEL}}
    )
    follows = FakeFollowStore([_follow("bluesky", "someone.bsky.social")])
    monkeypatch.setattr(ad, "get_guild_config", config.get)
    monkeypatch.setattr(ad, "upsert_guild_config", config.upsert)
    monkeypatch.setattr(ad, "list_follows", follows.list)
    monkeypatch.setattr(ad, "add_follow", follows.add)
    monkeypatch.setattr(ad, "remove_follow", follows.remove)
    monkeypatch.setattr(ad, "twitch_configured", lambda: False)
    return config, follows


def test_snapshot_shape(stores):
    snap = run(ad.build_alerts_snapshot(FakeGuild()))
    assert snap["status"] == "ok"
    assert snap["settings"] == {"enabled": True, "channel_id": ALERT_CHANNEL}
    assert snap["channel_name"] == "announcements"
    assert snap["follows_available"] is True
    assert snap["max_follows"] == 25
    assert snap["follows"][0]["source_type"] == "bluesky"
    assert snap["follows"][0]["source_key"] == "someone.bsky.social"
    assert snap["follows"][0]["keywords"] == []
    # Honest capability block: RSS/YouTube/Bluesky live, Twitch dormant.
    assert snap["sources"]["rss"]["available"] is True
    assert snap["sources"]["youtube"]["available"] is True
    assert snap["sources"]["bluesky"]["available"] is True
    assert snap["sources"]["twitch"]["available"] is False
    assert "TWITCH_CLIENT_ID" in snap["sources"]["twitch"]["note"]


def test_snapshot_follows_outage_degrades(stores, monkeypatch):
    async def boom(guild_id):
        raise SocialAlertsUnavailable("down")

    monkeypatch.setattr(ad, "list_follows", boom)
    snap = run(ad.build_alerts_snapshot(FakeGuild()))
    assert snap["status"] == "ok"  # settings still served
    assert snap["follows_available"] is False
    assert snap["follows"] == []


def test_snapshot_config_outage(monkeypatch):
    async def boom(guild_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(ad, "get_guild_config", boom)
    snap = run(ad.build_alerts_snapshot(FakeGuild()))
    assert snap == {"status": "storage_unavailable"}


def test_add_feed_classifies_and_verifies(stores):
    _config, follows = stores
    result = run(ad.add_alert_feed(FakeGuild(), YT_CHANNEL_ID, ACTOR))
    assert result["status"] == "ok"
    assert result["feed"]["source_type"] == "youtube"
    assert result["feed"]["source_key"] == YT_CHANNEL_ID
    assert result["feed"]["feed_url"].endswith(f"channel_id={YT_CHANNEL_ID}")
    assert len(follows.follows) == 2
    assert result["snapshot"]["follows"][-1]["source_key"] == YT_CHANNEL_ID


def test_add_feed_already_following(stores):
    result = run(ad.add_alert_feed(FakeGuild(), "bluesky:someone.bsky.social", ACTOR))
    assert result["status"] == "exists"
    assert result["feed"]["source_type"] == "bluesky"


def test_add_feed_rejects_youtube_handle(stores):
    _config, follows = stores
    result = run(ad.add_alert_feed(FakeGuild(), "https://www.youtube.com/@someone", ACTOR))
    assert result["status"] == "invalid"
    assert "API key" in result["error"]
    assert len(follows.follows) == 1  # nothing written


def test_add_feed_cap_reached(stores, monkeypatch):
    async def capped(guild_id, spec, created_by):
        raise FollowCapReached("This server already follows 25 creators.")

    monkeypatch.setattr(ad, "add_follow", capped)
    result = run(ad.add_alert_feed(FakeGuild(), "https://example.com/feed.xml", ACTOR))
    assert result["status"] == "cap_reached"


def test_remove_feed_verifies(stores):
    _config, follows = stores
    result = run(ad.remove_alert_feed(FakeGuild(), "bluesky", "someone.bsky.social"))
    assert result["status"] == "ok"
    assert follows.follows == []
    assert result["snapshot"]["follows"] == []


def test_remove_feed_not_found(stores):
    result = run(ad.remove_alert_feed(FakeGuild(), "rss", "https://nope.example.com/feed"))
    assert result["status"] == "not_found"


def test_remove_feed_rejects_unknown_source(stores):
    result = run(ad.remove_alert_feed(FakeGuild(), "myspace", "someone"))
    assert result["status"] == "invalid"


def test_set_enabled_flips_and_preserves_channel(stores):
    config, _follows = stores
    result = run(ad.set_alerts_enabled(FakeGuild(), False))
    assert result["status"] == "ok"
    assert result["settings"] == {"enabled": False, "channel_id": ALERT_CHANNEL}
    assert config.config["social_alerts_settings_v1"]["enabled"] is False


def test_set_channel_validates_and_verifies(stores):
    guild = FakeGuild()
    guild._channels[3002] = _text_channel("going-live")
    result = run(ad.set_alerts_channel(guild, 3002))
    assert result["status"] == "ok"
    assert result["settings"] == {"enabled": True, "channel_id": 3002}
    assert result["snapshot"]["channel_name"] == "going-live"


def test_set_channel_rejects_voice_channel(stores):
    guild = FakeGuild()
    guild._channels[3003] = SimpleNamespace(name="voice-hangout")  # no send attr
    result = run(ad.set_alerts_channel(guild, 3003))
    assert result["status"] == "invalid"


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
        "requested_by": str(ACTOR),
    }


def test_dispatch_snapshot(fake_bot, monkeypatch):
    seen = {}

    async def fake_snapshot(guild):
        seen["guild_id"] = guild.id
        return {"status": "ok"}

    monkeypatch.setattr(ad, "build_alerts_snapshot", fake_snapshot)
    result = run(worker.execute_command(_cmd("alerts_snapshot")))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID}


def test_dispatch_add_feed_passes_actor(fake_bot, monkeypatch):
    seen = {}

    async def fake_add(guild, raw_input, created_by):
        seen.update(guild_id=guild.id, raw=raw_input, actor=created_by)
        return {"status": "ok"}

    monkeypatch.setattr(ad, "add_alert_feed", fake_add)
    result = run(worker.execute_command(_cmd("alerts_add_feed", {"input": "twitch:someone"})))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "raw": "twitch:someone", "actor": ACTOR}


def test_dispatch_add_feed_requires_input(fake_bot):
    with pytest.raises(RuntimeError, match="requires payload.input"):
        run(worker.execute_command(_cmd("alerts_add_feed", {})))


def test_dispatch_remove_feed(fake_bot, monkeypatch):
    seen = {}

    async def fake_remove(guild, source_type, source_key):
        seen.update(guild_id=guild.id, type=source_type, key=source_key)
        return {"status": "ok"}

    monkeypatch.setattr(ad, "remove_alert_feed", fake_remove)
    result = run(
        worker.execute_command(
            _cmd("alerts_remove_feed", {"source_type": "rss", "source_key": "https://x.example.com/f"})
        )
    )
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "type": "rss", "key": "https://x.example.com/f"}


def test_dispatch_set_enabled(fake_bot, monkeypatch):
    seen = {}

    async def fake_set(guild, enabled):
        seen.update(guild_id=guild.id, enabled=enabled)
        return {"status": "ok"}

    monkeypatch.setattr(ad, "set_alerts_enabled", fake_set)
    result = run(worker.execute_command(_cmd("alerts_set_enabled", {"enabled": True})))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "enabled": True}


def test_dispatch_set_enabled_requires_bool(fake_bot):
    with pytest.raises(RuntimeError, match="requires payload.enabled"):
        run(worker.execute_command(_cmd("alerts_set_enabled", {"enabled": "yes"})))


def test_dispatch_set_channel(fake_bot, monkeypatch):
    seen = {}

    async def fake_set_channel(guild, channel_id):
        seen.update(guild_id=guild.id, channel_id=channel_id)
        return {"status": "ok"}

    monkeypatch.setattr(ad, "set_alerts_channel", fake_set_channel)
    result = run(worker.execute_command(_cmd("alerts_set_channel", {"channel_id": ALERT_CHANNEL})))
    assert result["status"] == "ok"
    assert seen == {"guild_id": GID, "channel_id": ALERT_CHANNEL}
