from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

from stoney_verify import guild_config
from stoney_verify.commands_ext import public_member_cosmetics as mc
from stoney_verify.commands_ext.public_self_roles_group import _profile_card_color


class FakeRole:
    def __init__(self, guild, role_id, name, *, colour=None, position=0):
        self.guild = guild
        self.id = int(role_id)
        self.name = name
        self.colour = colour if colour is not None else discord.Color.default()
        self.position = int(position)
        self.members = []
        self.deleted = False
        self.create_kwargs = {}

    async def edit(self, **kwargs):
        if "position" in kwargs:
            self.position = int(kwargs["position"])
        return self

    async def delete(self, **kwargs):
        self.deleted = True
        if self in self.guild.roles:
            self.guild.roles.remove(self)
        for member in list(self.members):
            if self in member.roles:
                member.roles.remove(self)
        self.members = []


class FakeMember:
    def __init__(self, member_id, display_name="Member"):
        self.id = int(member_id)
        self.display_name = display_name
        self.roles = []
        self.top_role = None
        self.guild_permissions = SimpleNamespace(manage_roles=True, administrator=False)

    @property
    def color(self):
        colored = [role for role in self.roles if int(getattr(role.colour, "value", 0) or 0) != 0]
        if not colored:
            return discord.Color.default()
        return max(colored, key=lambda role: role.position).colour

    async def add_roles(self, *roles, reason=None):
        for role in roles:
            if role not in self.roles:
                self.roles.append(role)
            if self not in role.members:
                role.members.append(self)

    async def remove_roles(self, *roles, reason=None):
        for role in roles:
            if role in self.roles:
                self.roles.remove(role)
            if self in role.members:
                role.members.remove(self)


class FakeGuild:
    def __init__(self):
        self.id = 1514374173517152418
        self.name = "The 420 Lobby"
        self.features = {"ROLE_ICONS", "ENHANCED_ROLE_COLORS"}
        self.roles = []
        self.members_by_id = {}
        self._next_role_id = 900000000000000000
        everyone = FakeRole(self, 1, "@everyone", position=0)
        moderator = FakeRole(self, 2, "Moderator", position=155)
        verified = FakeRole(self, 3, "Verified", colour=discord.Color(0x343708), position=148)
        self.roles = [everyone, moderator, verified]
        bot_top = FakeRole(self, 4, "Dank Shield", position=163)
        self.roles.append(bot_top)
        self.me = FakeMember(999)
        self.me.top_role = bot_top

    def get_role(self, role_id):
        for role in self.roles:
            if int(role.id) == int(role_id):
                return role
        return None

    def get_member(self, member_id):
        return self.members_by_id.get(int(member_id))

    async def create_role(self, **kwargs):
        self._next_role_id += 1
        role = FakeRole(
            self,
            self._next_role_id,
            kwargs.get("name", "Role"),
            colour=kwargs.get("colour"),
            position=0,
        )
        role.create_kwargs = dict(kwargs)
        self.roles.append(role)
        return role


@pytest.fixture()
def store(monkeypatch):
    data: dict = {}

    async def fake_get(guild_id, *, refresh=False):
        return dict(data)

    async def fake_upsert(guild_id, patch):
        data.update(patch)
        return dict(data)

    monkeypatch.setattr(guild_config, "get_guild_config", fake_get)
    monkeypatch.setattr(guild_config, "upsert_guild_config", fake_upsert)
    # FakeMember is not a discord.Member subclass, so the isinstance gate
    # in the real helper cannot pass; hierarchy math is covered via
    # cosmetic_band_target_position against FakeGuild.me.top_role instead.
    monkeypatch.setattr(mc, "_bot_can_create_roles", lambda guild: (True, ""))
    return data


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    "name",
    [
        "Admin Helper",
        "moderator",
        "Mod Squad",
        "@everyone fan",
        "🌿 Kush King",
        "x",
        "fuckboy",
        "Dank Shield Official",
        "support desk",
        "discord.gg crew",
    ],
)
def test_name_blocker_rejects_unsafe_names(name):
    assert mc.member_cosmetic_name_blocker(name)


@pytest.mark.parametrize("name", ["Midnight Garden", "Purple Haze 2", "Cozy Corner", "Sunset Chaser"])
def test_name_blocker_allows_normal_names(name):
    assert mc.member_cosmetic_name_blocker(name) == ""


def test_hex_parse():
    assert mc.parse_member_cosmetic_hex("#7C3AED") == 0x7C3AED
    assert mc.parse_member_cosmetic_hex("27ae60") == 0x27AE60
    assert mc.parse_member_cosmetic_hex("red") is None
    assert mc.parse_member_cosmetic_hex("#12345") is None


def test_catalog_parse_roundtrip_and_malformed_skip():
    entry = mc.MemberCosmeticEntry(role_id=42, creator_id=7, name="Haze", color_value=0x123456, emoji="🌿", created_at="2026-12-05T00:00:00+00:00")
    config = {mc.MEMBER_COSMETIC_CATALOG_KEY: [entry.to_json(), "not json", {"role_id": "bad"}, entry.to_json()]}
    parsed = mc.parse_member_cosmetic_catalog(config)
    assert len(parsed) == 1
    assert parsed[0].role_id == 42
    assert parsed[0].emoji == "🌿"


def test_band_target_is_below_moderator(store):
    guild = FakeGuild()
    assert mc.cosmetic_band_target_position(guild, {}) == 154


def test_create_happy_path_positions_equips_and_saves(store):
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    guild.members_by_id[111] = member

    result = run(mc.create_member_cosmetic_role(guild, member, name="Midnight Garden", color_value=0x7C3AED, emoji="🌿"))

    assert result.ok
    assert result.role is not None
    assert result.role.position == 154
    assert result.role.create_kwargs["display_icon"] == "🌿"
    assert int(result.role.create_kwargs["permissions"].value) == 0
    assert result.role in member.roles
    entries = mc.parse_member_cosmetic_catalog(store)
    assert len(entries) == 1
    assert entries[0].creator_id == 111
    assert entries[0].name == "Midnight Garden"


def test_create_dedupes_normalized_name_and_equips(store):
    guild = FakeGuild()
    first = FakeMember(111, "First")
    second = FakeMember(222, "Second")
    guild.members_by_id.update({111: first, 222: second})

    first_result = run(mc.create_member_cosmetic_role(guild, first, name="Midnight Garden", color_value=0x7C3AED))
    role_count = len(guild.roles)
    second_result = run(mc.create_member_cosmetic_role(guild, second, name="  midnight   GARDEN ", color_value=0x111111))

    assert first_result.ok
    assert second_result.ok and second_result.deduped
    assert len(guild.roles) == role_count
    assert first_result.role in second.roles


def test_equip_swap_removes_other_catalog_roles_only(store):
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    guild.members_by_id[111] = member

    first = run(mc.create_member_cosmetic_role(guild, member, name="First Haze", color_value=0x111111))
    second = run(mc.create_member_cosmetic_role(guild, member, name="Second Haze", color_value=0x222222))

    assert first.ok and second.ok
    assert first.role not in member.roles
    assert second.role in member.roles


def test_per_member_cap(store):
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    guild.members_by_id[111] = member
    for index in range(mc.MEMBER_COSMETIC_MAX_PER_MEMBER):
        result = run(mc.create_member_cosmetic_role(guild, member, name=f"Haze {index}", color_value=0x111111 + index))
        assert result.ok
    blocked = run(mc.create_member_cosmetic_role(guild, member, name="One Too Many", color_value=0x999999))
    assert not blocked.ok
    assert "already have" in blocked.message


def test_global_catalog_cap(store):
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    guild.members_by_id[111] = member
    seeded = []
    for index in range(mc.MEMBER_COSMETIC_MAX_CATALOG):
        role = FakeRole(guild, 5000 + index, f"Seeded {index}", colour=discord.Color(0x111111))
        guild.roles.append(role)
        seeded.append(mc.MemberCosmeticEntry(role_id=role.id, creator_id=555, name=f"Seeded {index}", color_value=0x111111))
    store[mc.MEMBER_COSMETIC_CATALOG_KEY] = [entry.to_json() for entry in seeded]

    blocked = run(mc.create_member_cosmetic_role(guild, member, name="Fresh Haze", color_value=0x222222))
    assert not blocked.ok
    assert "catalog is full" in blocked.message


def test_guild_role_reserve_guard(store):
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    guild.members_by_id[111] = member
    while len(guild.roles) < mc.MEMBER_COSMETIC_GUILD_ROLE_LIMIT - mc.MEMBER_COSMETIC_GUILD_ROLE_RESERVE:
        guild.roles.append(FakeRole(guild, 7000 + len(guild.roles), f"Filler {len(guild.roles)}"))
    blocked = run(mc.create_member_cosmetic_role(guild, member, name="Fresh Haze", color_value=0x222222))
    assert not blocked.ok
    assert "role limit" in blocked.message


def test_create_rejects_blocked_name_and_black(store):
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    guild.members_by_id[111] = member
    before = len(guild.roles)
    blocked = run(mc.create_member_cosmetic_role(guild, member, name="Staff Helper", color_value=0x222222))
    assert not blocked.ok
    black = run(mc.create_member_cosmetic_role(guild, member, name="Void Haze", color_value=0))
    assert not black.ok
    assert len(guild.roles) == before
    assert mc.parse_member_cosmetic_catalog(store) == []


def test_takedown_deletes_role_and_unequips(store):
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    guild.members_by_id[111] = member
    created = run(mc.create_member_cosmetic_role(guild, member, name="Doomed Haze", color_value=0x333333))
    assert created.ok
    assert created.role in member.roles

    result = run(mc.takedown_member_cosmetic_role(guild, created.role.id))
    assert result.ok
    assert created.role.deleted
    assert created.role not in member.roles
    assert mc.parse_member_cosmetic_catalog(store) == []


def test_load_prunes_missing_roles(store):
    ghost = mc.MemberCosmeticEntry(role_id=424242, creator_id=7, name="Ghost", color_value=0x111111)
    store[mc.MEMBER_COSMETIC_CATALOG_KEY] = [ghost.to_json()]
    guild = FakeGuild()
    entries, _config = run(mc.load_member_cosmetic_catalog(guild))
    assert entries == []
    assert mc.parse_member_cosmetic_catalog(store) == []


def test_profile_card_color_follows_top_colored_role():
    guild = FakeGuild()
    member = FakeMember(111, "Creator")
    plain = FakeMember(222, "Plain")
    cosmetic = FakeRole(guild, 42, "Midnight Garden", colour=discord.Color(0x7C3AED), position=154)
    verified = guild.get_role(3)
    member.roles = [verified, cosmetic]
    assert _profile_card_color(member) == discord.Color(0x7C3AED)
    assert _profile_card_color(plain) == discord.Color.blurple()
