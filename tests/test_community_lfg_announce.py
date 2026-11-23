from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from stoney_verify import community_lfg_announce as announce_mod

RETIRED_FORUM_ID = "1572485230357647370"
ROOT = Path(__file__).resolve().parents[1]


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
    assert announce_mod.game_title_for("Minecraft") == "Minecraft"
    assert announce_mod.game_title_for("Call of Duty") == "Warzone"
    assert announce_mod.game_title_for("COD/Warzone") == "Warzone"
    assert announce_mod.game_title_for("DMZ") == "DMZ"
    assert announce_mod.game_title_for("Black Ops") == "Black Ops 7"
    assert announce_mod.game_title_for("BO7") == "Black Ops 7"
    assert announce_mod.game_title_for("GTA 6") == "GTA VI"
    assert announce_mod.game_title_for("Grand Theft Auto VI") == "GTA VI"
    assert announce_mod.game_title_for("Modern Warfare 4") == "MW4"
    assert announce_mod.game_title_for("MW4") == "MW4"
    assert announce_mod.game_title_for("warzone") == "Warzone"
    assert announce_mod.game_title_for("GTA V") == "GTA Online"
    assert announce_mod.game_title_for("Apex Legends") == "Apex"
    assert announce_mod.game_title_for("Overwatch") == "Overwatch 2"
    assert announce_mod.game_title_for("NBA 2K") == "Madden/2K"
    assert announce_mod.game_title_for("Stardew Valley") == ""
    assert announce_mod.game_title_for("") == ""


def test_game_role_lookup_uses_exact_builder_name():
    guild = SimpleNamespace(roles=[
        SimpleNamespace(name="Game: Minecraft", id=42),
        SimpleNamespace(name="Minecraft", id=43),
    ])
    role = announce_mod.game_role_for(guild, "minecraft")
    assert role is not None and role.id == 42
    assert announce_mod.game_role_for(guild, "Stardew Valley") is None


def test_announcement_content_pings_only_the_game_role():
    role = SimpleNamespace(id=4242)
    content = announce_mod.announcement_content(_session(), host_id=777, role=role)
    assert "<@&4242>" in content
    assert "@everyone" not in content and "@here" not in content
    # Platform/region stay honest: sessions carry neither, so ask the host.
    assert "Platform and region: ask the host." in content
    assert "discord.com/channels/1514374173517152418/1553562683847082054/123" in content


class _FakeTextChannel:
    """Stands in for discord.TextChannel; deliberately has NO create_thread."""

    def __init__(self, channel_id=1553562496328273961):
        self.id = channel_id
        self.sent = None

    def permissions_for(self, me):
        return SimpleNamespace(view_channel=True, send_messages=True)

    async def send(self, **kwargs):
        self.sent = kwargs
        return SimpleNamespace(id=999888, channel=SimpleNamespace(id=self.id))


def test_publish_posts_plain_message_to_text_channel_with_role_only_mentions(monkeypatch):
    fake_channel = _FakeTextChannel()
    monkeypatch.setattr(
        announce_mod, "configured_announce_channel",
        AsyncMock(return_value=fake_channel))
    guild = SimpleNamespace(
        id=1514374173517152418, me=SimpleNamespace(id=1),
        roles=[SimpleNamespace(name="Game: Minecraft", id=4242)],
    )
    message = asyncio.run(
        announce_mod.publish_session_announcement(guild, _session(), host_id=777))
    assert message is not None and message.id == 999888
    kwargs = fake_channel.sent
    assert kwargs is not None
    # A plain channel message: no thread creation, no applied tags.
    assert "applied_tags" not in kwargs
    assert "<@&4242>" in kwargs["content"]
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False
    assert [r.id for r in mentions.roles] == [4242]


def test_publish_skips_private_sessions_and_unconfigured_guilds(monkeypatch):
    monkeypatch.setattr(
        announce_mod, "configured_announce_channel",
        AsyncMock(return_value=None))
    guild = SimpleNamespace(id=1, me=SimpleNamespace(id=1), roles=[])
    assert asyncio.run(announce_mod.publish_session_announcement(
        guild, _session(privacy="invite_only"), host_id=1)) is None
    assert asyncio.run(announce_mod.publish_session_announcement(
        guild, _session(), host_id=1)) is None


def test_configured_channel_rejects_forum_channels(monkeypatch):
    # A forum channel under the announce key must NOT be used: announcements
    # are plain text-channel messages now.
    fake_forum = SimpleNamespace(id=42)
    guild = SimpleNamespace(id=7, get_channel=lambda cid: fake_forum)
    cfg = {"settings": {announce_mod.CONFIG_KEY: {"channel_id": "42"}}}
    monkeypatch.setattr(announce_mod, "get_guild_config", AsyncMock(return_value=cfg))
    assert asyncio.run(announce_mod.configured_announce_channel(guild)) is None


def test_no_code_path_references_the_retired_forum():
    offenders = []
    for path in (ROOT / "stoney_verify").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if RETIRED_FORUM_ID in text or "community_lfg_forum" in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []
    assert not (ROOT / "stoney_verify" / "community_lfg_forum.py").exists()
