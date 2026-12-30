from __future__ import annotations

import asyncio
from pathlib import Path

import discord
import pytest

from stoney_verify import panic_mode_runtime as panic


class FakeRole:
    def __init__(self, role_id: int = 111) -> None:
        self.id = role_id


class FakeChannel:
    def __init__(self, channel_id: int, channel_type: discord.ChannelType, overwrite: discord.PermissionOverwrite | None = None) -> None:
        self.id = channel_id
        self.type = channel_type
        self._overwrites: dict[object, discord.PermissionOverwrite] = {}
        if overwrite is not None:
            self._overwrites["__everyone__"] = overwrite
        self.set_calls: list[object] = []

    @property
    def overwrites(self) -> dict[object, discord.PermissionOverwrite]:
        # Keyed by a stable sentinel in the fake; the runtime only checks
        # membership of the role object it was handed, so the guild wires
        # the real default_role object in below via bind().
        return self._overwrites

    def bind(self, role: FakeRole) -> None:
        if "__everyone__" in self._overwrites:
            self._overwrites[role] = self._overwrites.pop("__everyone__")

    def overwrites_for(self, role: object) -> discord.PermissionOverwrite:
        return self._overwrites.get(role, discord.PermissionOverwrite())

    async def set_permissions(self, target: object, *, overwrite: discord.PermissionOverwrite | None = None, reason: str | None = None) -> None:
        self.set_calls.append(overwrite)
        if overwrite is None:
            self._overwrites.pop(target, None)
        else:
            self._overwrites[target] = overwrite

    def pair_for(self, role: object) -> tuple[int, int]:
        allow, deny = self.overwrites_for(role).pair()
        return int(allow.value), int(deny.value)


class FakeGuild:
    def __init__(self, channels: list[FakeChannel]) -> None:
        self.id = 4242
        self.owner_id = 999
        self.default_role = FakeRole()
        self.channels = channels
        for channel in channels:
            channel.bind(self.default_role)
        self.invites_paused = False
        self.edit_calls: list[dict] = []

    async def edit(self, **kwargs: object) -> None:
        self.edit_calls.append(dict(kwargs))
        if "invites_disabled" in kwargs:
            self.invites_paused = bool(kwargs["invites_disabled"])
        if "invites_paused" in kwargs:
            self.invites_paused = bool(kwargs["invites_paused"])


@pytest.fixture()
def config_store(monkeypatch: pytest.MonkeyPatch) -> dict:
    store: dict = {}
    patches: list[dict] = []

    async def fake_get(guild_id: int, **kwargs: object) -> dict:
        return dict(store)

    async def fake_upsert(guild_id: int, patch: dict) -> dict:
        patches.append(dict(patch))
        store.update(patch)
        return dict(store)

    async def fake_log(guild: object, embed: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(panic, "get_guild_config", fake_get)
    monkeypatch.setattr(panic, "upsert_guild_config", fake_upsert)
    monkeypatch.setattr(panic, "_post_modlog", fake_log)
    store["_patches"] = patches
    return store


def _guild() -> tuple[FakeGuild, FakeChannel, FakeChannel, FakeChannel]:
    text = FakeChannel(
        1001,
        discord.ChannelType.text,
        discord.PermissionOverwrite.from_pair(
            discord.Permissions(send_messages=True, add_reactions=True),
            discord.Permissions(read_message_history=True),
        ),
    )
    voice = FakeChannel(
        1002,
        discord.ChannelType.voice,
        discord.PermissionOverwrite.from_pair(
            discord.Permissions(connect=True, speak=True),
            discord.Permissions(stream=True),
        ),
    )
    plain = FakeChannel(1003, discord.ChannelType.text)  # no @everyone overwrite
    return FakeGuild([text, voice, plain]), text, voice, plain


def test_engage_denies_talking_and_pauses_invites(config_store: dict) -> None:
    guild, text, voice, plain = _guild()
    result = asyncio.run(panic.engage_panic_mode(guild, actor=None))

    assert result["status"] == "engaged"
    assert result["channels_changed"] == 3
    assert guild.invites_paused is True
    assert guild.edit_calls and guild.edit_calls[-1].get("invites_disabled") is True

    role = guild.default_role
    text_allow, text_deny = text.pair_for(role)
    assert text_deny & discord.Permissions(send_messages=True).value
    assert not (text_allow & discord.Permissions(send_messages=True).value)
    # Unrelated bits survive the engage.
    assert text_allow & discord.Permissions(add_reactions=True).value
    assert text_deny & discord.Permissions(read_message_history=True).value

    voice_allow, voice_deny = voice.pair_for(role)
    assert voice_deny & discord.Permissions(connect=True).value
    assert voice_deny & discord.Permissions(speak=True).value
    assert not (voice_allow & discord.Permissions(connect=True).value)


def test_snapshot_deny_restore_round_trip_is_byte_identical(config_store: dict) -> None:
    guild, text, voice, plain = _guild()
    role = guild.default_role
    before = {channel.id: channel.pair_for(role) for channel in guild.channels}
    before_had = {channel.id: (role in channel.overwrites) for channel in guild.channels}

    asyncio.run(panic.engage_panic_mode(guild, actor=None))
    result = asyncio.run(panic.lift_panic_mode(guild, actor=None))

    assert result["status"] == "lifted"
    assert guild.invites_paused is False
    for channel in guild.channels:
        assert channel.pair_for(role) == before[channel.id]
        assert (role in channel.overwrites) == before_had[channel.id]


def test_state_persists_via_upsert_guild_config(config_store: dict) -> None:
    guild, *_ = _guild()
    asyncio.run(panic.engage_panic_mode(guild, actor=None))

    patches = config_store["_patches"]
    assert patches, "engage must write through upsert_guild_config"
    engage_patch = patches[0]
    assert engage_patch[panic.PANIC_ACTIVE_KEY] is True
    snapshot = engage_patch[panic.PANIC_SNAPSHOT_KEY]
    assert set(snapshot) == {"1001", "1002", "1003"}
    assert snapshot["1003"]["had_overwrite"] is False
    assert config_store[panic.PANIC_ACTIVE_KEY] is True

    asyncio.run(panic.lift_panic_mode(guild, actor=None))
    assert config_store[panic.PANIC_ACTIVE_KEY] is False
    assert config_store[panic.PANIC_SNAPSHOT_KEY] == {}


def test_second_engage_is_idempotent_and_keeps_original_snapshot(config_store: dict) -> None:
    guild, text, voice, plain = _guild()
    asyncio.run(panic.engage_panic_mode(guild, actor=None))
    original_snapshot = dict(config_store[panic.PANIC_SNAPSHOT_KEY])
    calls_before = sum(len(channel.set_calls) for channel in guild.channels)

    result = asyncio.run(panic.engage_panic_mode(guild, actor=None))

    assert result["status"] == "already_engaged"
    assert config_store[panic.PANIC_SNAPSHOT_KEY] == original_snapshot
    assert sum(len(channel.set_calls) for channel in guild.channels) == calls_before


def test_lift_without_engage_is_safe_noop(config_store: dict) -> None:
    guild, *_ = _guild()
    result = asyncio.run(panic.lift_panic_mode(guild, actor=None))

    assert result["status"] == "not_engaged"
    assert result["channels_changed"] == 0
    assert guild.edit_calls == []
    assert all(channel.set_calls == [] for channel in guild.channels)
    assert config_store["_patches"] == []


def test_panel_wiring_has_panic_button_within_row_limits() -> None:
    source = Path("stoney_verify/commands_ext/public_protection_center.py").read_text(encoding="utf-8")
    assert 'custom_id="dank_protection:panic_mode"' in source
    assert '"panic_mode"' in source  # listed in a protection section

    from stoney_verify.commands_ext.public_protection_center import ProtectionCenterView

    view = ProtectionCenterView(author_id=1, cfg={}, spam={}, section="antinuke")
    custom_ids = [str(getattr(child, "custom_id", "")) for child in view.children]
    assert "dank_protection:panic_mode" in custom_ids
    rows: dict[int, int] = {}
    for child in view.children:
        row = int(getattr(child, "row", 0) or 0)
        rows[row] = rows.get(row, 0) + 1
    assert all(count <= 5 for count in rows.values())
