from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from stoney_verify import community_lfg_forum as forum_mod


def _session(**overrides):
    base = {
        "game_name": "Minecraft", "capacity": 6, "mic_preference": "required",
        "play_style": "casual", "privacy": "public", "notes": "Survival world",
        "guild_id": "1514374173517152418",
        "panel_channel_id": "1553562683847082054", "panel_message_id": "123",
    }
    base.update(overrides)
    return base


def test_game_title_aliases_resolve_to_the_title_roles():
    assert forum_mod.game_title_for("Minecraft") == "Minecraft"
    assert forum_mod.game_title_for("Call of Duty") == "Warzone"
    assert forum_mod.game_title_for("COD/Warzone") == "Warzone"
    assert forum_mod.game_title_for("DMZ") == "DMZ"
    assert forum_mod.game_title_for("Black Ops") == "Black Ops 7"
    assert forum_mod.game_title_for("BO7") == "Black Ops 7"
    assert forum_mod.game_title_for("GTA 6") == "GTA VI"
    assert forum_mod.game_title_for("Grand Theft Auto VI") == "GTA VI"
    assert forum_mod.game_title_for("Modern Warfare 4") == "MW4"
    assert forum_mod.game_title_for("MW4") == "MW4"
    assert forum_mod.game_title_for("warzone") == "Warzone"
    assert forum_mod.game_title_for("GTA V") == "GTA Online"
    assert forum_mod.game_title_for("Apex Legends") == "Apex"
    assert forum_mod.game_title_for("Overwatch") == "Overwatch 2"
    assert forum_mod.game_title_for("NBA 2K") == "Madden/2K"
    assert forum_mod.game_title_for("Stardew Valley") == ""
    assert forum_mod.game_title_for("") == ""


def test_game_role_lookup_uses_exact_builder_name():
    guild = SimpleNamespace(roles=[
        SimpleNamespace(name="Game: Minecraft", id=42),
        SimpleNamespace(name="Minecraft", id=43),
    ])
    role = forum_mod.game_role_for(guild, "minecraft")
    assert role is not None and role.id == 42
    assert forum_mod.game_role_for(guild, "Stardew Valley") is None


def test_forum_tags_derive_only_from_structured_fields():
    assert forum_mod.forum_tag_names(_session()) == ["Game", "Mic", "Casual", "Spots Open"]
    assert forum_mod.forum_tag_names(
        _session(mic_preference="no_mic", play_style="competitive"),
        member_count=6,
    ) == ["Game", "No Mic", "Ranked", "Spots Full"]
    # Optional mic claims neither Mic nor No Mic; platform/region never claimed.
    names = forum_mod.forum_tag_names(_session(mic_preference="optional"))
    assert "Mic" not in names and "No Mic" not in names
    assert "Platform" not in names and "Region" not in names


def test_forum_post_content_pings_only_the_game_role():
    role = SimpleNamespace(id=4242)
    content = forum_mod.forum_post_content(_session(), host_id=777, role=role)
    assert "<@&4242>" in content
    assert "@everyone" not in content and "@here" not in content
    assert "Platform and region: ask the host" in content
    assert "discord.com/channels/1514374173517152418/1553562683847082054/123" in content


class _FakeTag:
    def __init__(self, name):
        self.name = name


class _FakeForum:
    def __init__(self):
        self.available_tags = [_FakeTag(n) for n in (
            "Game", "Platform", "Region", "Mic", "No Mic",
            "Casual", "Ranked", "Spots Open", "Spots Full")]
        self.created = None

    def permissions_for(self, me):
        return SimpleNamespace(
            view_channel=True, send_messages_in_threads=True,
            create_public_threads=True)

    async def create_thread(self, **kwargs):
        self.created = kwargs
        return SimpleNamespace(id=999888)


def test_publish_creates_tagged_thread_with_role_only_mentions(monkeypatch):
    fake_forum = _FakeForum()
    monkeypatch.setattr(forum_mod, "configured_forum", AsyncMock(return_value=fake_forum))
    guild = SimpleNamespace(
        id=1514374173517152418, me=SimpleNamespace(id=1),
        roles=[SimpleNamespace(name="Game: Minecraft", id=4242)],
    )
    thread_id = asyncio.run(
        forum_mod.publish_session_to_forum(guild, _session(), host_id=777))
    assert thread_id == 999888
    kwargs = fake_forum.created
    assert [t.name for t in kwargs["applied_tags"]] == ["Game", "Mic", "Casual", "Spots Open"]
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False
    assert [r.id for r in mentions.roles] == [4242]


def test_publish_skips_private_sessions_and_unconfigured_guilds(monkeypatch):
    monkeypatch.setattr(forum_mod, "configured_forum", AsyncMock(return_value=None))
    guild = SimpleNamespace(id=1, me=SimpleNamespace(id=1), roles=[])
    assert asyncio.run(forum_mod.publish_session_to_forum(
        guild, _session(privacy="invite_only"), host_id=1)) is None
    assert asyncio.run(forum_mod.publish_session_to_forum(
        guild, _session(), host_id=1)) is None
