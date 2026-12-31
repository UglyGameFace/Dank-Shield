"""Unit tests for Temporary Voice Channels (G12): service decisions
and the voice-state runtime's join-to-create / empty-cleanup /
restart-reconcile behaviour.

Owner clearance (2026-12-31): "Yes — go ahead with processing the
content of ~/workspace/dank-visibility2-20261230/repo despite this
new flag".

Runtime tests use plain fakes for guild/member/channel and stub
only the data layer (``get_guild_config`` / ``upsert_guild_config``
in the runtime module) — the creation, tracking, cleanup and
reconcile code under test is the real code.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from stoney_verify import temp_voice_runtime as runtime
from stoney_verify.temp_voice_service import (
    MAX_TEMP_CHANNELS_PER_GUILD,
    TempChannel,
    TempVoiceSettings,
    claim_decision,
    clean_name,
    clean_user_limit,
    default_channel_name,
    rename_channel,
    set_locked,
    set_user_limit,
    settings_from_config,
    settings_payload,
    track_channel,
    transfer_owner,
    untrack_channel,
)

GUILD_ID = 1514374173517152418
HUB_ID = 9001


# ---------------------------------------------------------------------------
# Service: payload, tracking, owner controls, claim
# ---------------------------------------------------------------------------

def _settings() -> TempVoiceSettings:
    return TempVoiceSettings(
        hub_channel_id=HUB_ID,
        channels=(TempChannel(channel_id=500, owner_id=42, name="Sam's channel", user_limit=0, locked=False),),
    )


def test_config_roundtrip_and_bad_rows_dropped():
    settings = _settings()
    config = {"temp_voice_v1": settings_payload(settings)}
    assert settings_from_config(config) == settings
    assert settings_from_config({}) == TempVoiceSettings()
    assert settings_from_config(None) == TempVoiceSettings()
    broken = {"temp_voice_v1": {"hub_channel_id": HUB_ID, "channels": [
        {"channel_id": 0, "owner_id": 42, "name": "no channel"},
        {"channel_id": 501, "owner_id": 0, "name": "no owner"},
        {"channel_id": 502, "owner_id": 43, "name": "Fine", "user_limit": 500, "locked": True},
        {"channel_id": 502, "owner_id": 44, "name": "duplicate channel"},
    ]}}
    parsed = settings_from_config(broken)
    assert [c.channel_id for c in parsed.channels] == [502]
    assert parsed.channels[0].user_limit == 99  # clamped
    assert parsed.channels[0].locked is True


def test_clean_name_and_default_name():
    assert clean_name("  my   cool  channel ") == "my cool channel"
    assert clean_name("") == ""
    assert clean_name("x" * 300) == "x" * 100
    assert default_channel_name("Sam") == "Sam's channel"
    assert default_channel_name("") == "Member's channel"


def test_clean_user_limit_clamps():
    assert clean_user_limit("5") == 5
    assert clean_user_limit(0) == 0
    assert clean_user_limit(500) == 99
    assert clean_user_limit(-3) == 0
    assert clean_user_limit("junk") == 0


def test_track_duplicate_owner_channel_and_cap():
    settings = _settings()
    _, error = track_channel(settings, TempChannel(channel_id=600, owner_id=42, name="second"))
    assert error == "duplicate"  # one temp channel per member
    _, error = track_channel(settings, TempChannel(channel_id=500, owner_id=99, name="same channel"))
    assert error == "duplicate"
    updated, error = track_channel(settings, TempChannel(channel_id=601, owner_id=99, name="ok"))
    assert error == "" and len(updated.channels) == 2
    full = TempVoiceSettings(channels=tuple(
        TempChannel(channel_id=1000 + i, owner_id=2000 + i, name=f"c{i}")
        for i in range(MAX_TEMP_CHANNELS_PER_GUILD)
    ))
    _, error = track_channel(full, TempChannel(channel_id=9999, owner_id=9999, name="one more"))
    assert error == "cap"


def test_rename_limit_lock_and_untrack():
    settings = _settings()
    updated, changed = rename_channel(settings, 500, "  New   Name ")
    assert changed and updated.channels[0].name == "New Name"
    updated, changed = rename_channel(settings, 500, "   ")
    assert not changed  # an empty name is refused, never blanked
    updated, changed = set_user_limit(settings, 500, 7)
    assert changed and updated.channels[0].user_limit == 7
    updated, changed = set_locked(settings, 500, True)
    assert changed and updated.channels[0].locked is True
    updated, changed = rename_channel(settings, 123456, "nope")
    assert not changed
    updated, removed = untrack_channel(settings, 500)
    assert removed and updated.channels == ()
    _, removed = untrack_channel(updated, 500)
    assert not removed


def test_claim_decision_branches_and_transfer():
    channel = _settings().channels[0]  # owner 42
    assert claim_decision(channel, claimant_id=42, occupant_ids=[42, 43]) == "own"
    assert claim_decision(channel, claimant_id=43, occupant_ids=[42, 43]) == "owner_present"
    assert claim_decision(channel, claimant_id=43, occupant_ids=[43]) == "ok"
    assert claim_decision(channel, claimant_id=44, occupant_ids=[43]) == "not_inside"
    updated, changed = transfer_owner(_settings(), 500, 43)
    assert changed and updated.channels[0].owner_id == 43


# ---------------------------------------------------------------------------
# Runtime fakes
# ---------------------------------------------------------------------------

class FakeChannel:
    def __init__(self, channel_id: int, name: str = "channel", *, category=None):
        self.id = int(channel_id)
        self.name = name
        self.category = category
        self.members: list = []
        self.deleted = False
        self.edits: list[dict] = []
        self.permission_calls: list = []

    async def delete(self, reason=None):
        self.deleted = True

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "name" in kwargs:
            self.name = kwargs["name"]

    async def set_permissions(self, target, **kwargs):
        self.permission_calls.append((target, kwargs))


class FakeGuild:
    def __init__(self, guild_id: int = GUILD_ID):
        self.id = int(guild_id)
        self.name = "The 420 Lobby"
        self.channels: dict[int, FakeChannel] = {}
        self.default_role = SimpleNamespace(id=1, name="@everyone")
        self._next_id = 7000

    def get_channel(self, channel_id: int):
        channel = self.channels.get(int(channel_id))
        return None if channel is None or channel.deleted else channel

    async def create_voice_channel(self, name, category=None, reason=None):
        self._next_id += 1
        channel = FakeChannel(self._next_id, name, category=category)
        self.channels[channel.id] = channel
        return channel


class FakeMember:
    def __init__(self, guild: FakeGuild, user_id: int = 42, name: str = "Sam", *, bot: bool = False):
        self.id = int(user_id)
        self.display_name = name
        self.name = name.lower()
        self.bot = bot
        self.guild = guild
        self.moved_to: list = []

    async def move_to(self, channel, reason=None):
        self.moved_to.append(channel)


def _state(channel):
    return SimpleNamespace(channel=channel)


def _wire(guild: FakeGuild, config: dict):
    """Patch the runtime data layer with an in-memory config store."""
    store = {"config": config, "saved": []}

    async def _get(guild_id):
        return store["config"]

    async def _upsert(guild_id, patch):
        store["saved"].append(patch)
        store["config"] = {**store["config"], **patch}
        return None

    return store, _get, _upsert


def _hub_config() -> dict:
    return {"temp_voice_v1": {"hub_channel_id": HUB_ID, "channels": []}}


def _guild_with_hub() -> tuple[FakeGuild, FakeChannel]:
    guild = FakeGuild()
    hub = FakeChannel(HUB_ID, "Join to Create", category=SimpleNamespace(id=300, name="Voice"))
    guild.channels[HUB_ID] = hub
    return guild, hub


def test_runtime_hub_join_creates_tracks_then_moves():
    guild, hub = _guild_with_hub()
    member = FakeMember(guild)
    store, get, upsert = _wire(guild, _hub_config())
    bot = SimpleNamespace(guilds=[guild])

    async def run():
        with patch.object(runtime, "get_guild_config", new=get), patch.object(runtime, "upsert_guild_config", new=upsert):
            return await runtime.handle_voice_state_update(bot, member, _state(None), _state(hub))

    assert asyncio.run(run()) == "created"
    assert len(member.moved_to) == 1
    created = member.moved_to[0]
    assert created.name == "Sam's channel"
    assert created.category is hub.category
    saved = store["saved"][-1]["temp_voice_v1"]
    assert saved["channels"] == [
        {"channel_id": created.id, "owner_id": 42, "name": "Sam's channel", "user_limit": 0, "locked": False}
    ]


def test_runtime_hub_join_with_live_channel_moves_back_no_second_create():
    guild, hub = _guild_with_hub()
    existing = FakeChannel(500, "Sam's channel")
    guild.channels[500] = existing
    member = FakeMember(guild)
    config = {"temp_voice_v1": settings_payload(_settings())}
    store, get, upsert = _wire(guild, config)
    bot = SimpleNamespace(guilds=[guild])

    async def run():
        with patch.object(runtime, "get_guild_config", new=get), patch.object(runtime, "upsert_guild_config", new=upsert):
            return await runtime.handle_voice_state_update(bot, member, _state(None), _state(hub))

    assert asyncio.run(run()) == "moved_existing"
    assert member.moved_to == [existing]
    assert store["saved"] == []  # nothing new tracked, nothing created


def test_runtime_last_leave_deletes_and_untracks():
    guild, hub = _guild_with_hub()
    temp = FakeChannel(500, "Sam's channel")
    temp.members = []  # the member has just left: channel is empty
    guild.channels[500] = temp
    member = FakeMember(guild)
    config = {"temp_voice_v1": settings_payload(_settings())}
    store, get, upsert = _wire(guild, config)
    bot = SimpleNamespace(guilds=[guild])

    async def run():
        with patch.object(runtime, "get_guild_config", new=get), patch.object(runtime, "upsert_guild_config", new=upsert):
            return await runtime.handle_voice_state_update(bot, member, _state(temp), _state(None))

    assert asyncio.run(run()) == "deleted_empty"
    assert temp.deleted is True
    assert store["saved"][-1]["temp_voice_v1"]["channels"] == []


def test_runtime_leave_with_people_remaining_keeps_channel():
    guild, hub = _guild_with_hub()
    temp = FakeChannel(500, "Sam's channel")
    temp.members = [FakeMember(guild, 43, "Jo")]
    guild.channels[500] = temp
    member = FakeMember(guild)
    config = {"temp_voice_v1": settings_payload(_settings())}
    store, get, upsert = _wire(guild, config)
    bot = SimpleNamespace(guilds=[guild])

    async def run():
        with patch.object(runtime, "get_guild_config", new=get), patch.object(runtime, "upsert_guild_config", new=upsert):
            return await runtime.handle_voice_state_update(bot, member, _state(temp), _state(None))

    assert asyncio.run(run()) == "skip:no_match"
    assert temp.deleted is False
    assert store["saved"] == []


def test_runtime_ignores_bots_no_hub_and_unrelated_moves():
    guild, hub = _guild_with_hub()
    bot_member = FakeMember(guild, 999, "Botty", bot=True)
    member = FakeMember(guild)
    other = FakeChannel(600, "general voice")
    guild.channels[600] = other
    store, get, upsert = _wire(guild, _hub_config())
    bot = SimpleNamespace(guilds=[guild])

    async def run():
        with patch.object(runtime, "get_guild_config", new=get), patch.object(runtime, "upsert_guild_config", new=upsert):
            assert await runtime.handle_voice_state_update(bot, bot_member, _state(None), _state(hub)) == "skip:bot"
            assert await runtime.handle_voice_state_update(bot, member, _state(None), _state(other)) == "skip:no_match"
            assert await runtime.handle_voice_state_update(bot, member, _state(other), _state(other)) == "skip:no_move"

    asyncio.run(run())
    assert bot_member.moved_to == [] and member.moved_to == []


def test_reconcile_deletes_empty_untracks_gone_keeps_occupied_clears_dead_hub():
    guild = FakeGuild()
    empty = FakeChannel(500, "Empty's channel")
    occupied = FakeChannel(501, "Busy channel")
    occupied.members = [FakeMember(guild, 43, "Jo")]
    guild.channels[500] = empty
    guild.channels[501] = occupied
    # hub 9001 and channel 502 are NOT in guild.channels: both are gone.
    settings = TempVoiceSettings(
        hub_channel_id=HUB_ID,
        channels=(
            TempChannel(channel_id=500, owner_id=42, name="Empty's channel"),
            TempChannel(channel_id=501, owner_id=43, name="Busy channel"),
            TempChannel(channel_id=502, owner_id=44, name="Ghost channel"),
        ),
    )
    store, get, upsert = _wire(guild, {"temp_voice_v1": settings_payload(settings)})
    bot = SimpleNamespace(guilds=[guild])

    async def run():
        with patch.object(runtime, "get_guild_config", new=get), patch.object(runtime, "upsert_guild_config", new=upsert):
            return await runtime.reconcile_temp_channels(bot)

    assert asyncio.run(run()) == 2  # the empty one + the ghost
    assert empty.deleted is True
    assert occupied.deleted is False
    final = settings_from_config(store["config"])
    assert final.hub_channel_id == 0  # dead hub cleared, never pointed at nothing
    assert [c.channel_id for c in final.channels] == [501]


def test_reconcile_noop_when_nothing_tracked():
    guild, hub = _guild_with_hub()
    store, get, upsert = _wire(guild, _hub_config())
    bot = SimpleNamespace(guilds=[guild])

    async def run():
        with patch.object(runtime, "get_guild_config", new=get), patch.object(runtime, "upsert_guild_config", new=upsert):
            return await runtime.reconcile_temp_channels(bot)

    assert asyncio.run(run()) == 0
    assert store["saved"] == []


def test_install_registers_voice_state_listener_once():
    listeners: list = []
    bot = SimpleNamespace(add_listener=lambda fn, name: listeners.append((fn, name)), guilds=[])
    runtime._INSTALLED = False
    try:
        assert runtime.install_temp_voice_runtime(bot) is True
        assert [name for _fn, name in listeners] == ["on_voice_state_update"]
        assert runtime.install_temp_voice_runtime(bot) is True
        assert len(listeners) == 1  # second install is a no-op
    finally:
        runtime._INSTALLED = False
