"""Orphaned Server Stats display adoption (2026-12-28).

Live repro: The Loud House has a full 9-channel stats display in Discord
(design-styled names, e.g. category "✦──── 🛡️ dank-shield-stats ────✦" and
channels like "🛡️ | spamguard-online", "👥 | members-29") but its guild
config holds no enabled flag and no saved category/channel IDs. The exact
name/prefix ownership matchers could not recognise the display, so nothing
refreshed it (frozen at members-29 while the guild has 48 members) and
Enable Stats would have created a duplicate category.

These tests pin the tolerant matcher + adoption behaviour.
"""
from __future__ import annotations

import asyncio

from stoney_verify import security_stats


# Exact live names measured in The Loud House on 2026-12-28.
ORPHAN_CATEGORY_NAME = "✦──── 🛡️ 𝖽𝖺𝗇𝗄-𝗌𝗁𝗂𝖾𝗅𝖽-𝗌𝗍𝖺𝗍𝗌 ────✦"
ORPHAN_CHANNEL_NAMES = {
    "status": "🛡️ | 𝗌𝗉𝖺𝗆𝗀𝗎𝖺𝗋𝖽-𝗈𝗇𝗅𝗂𝗇𝖾",
    "members": "👥 | 𝗆𝖾𝗆𝖻𝖾𝗋𝗌-𝟮𝟵",
    "spam_blocked": "🚫 | 𝗌𝗉𝖺𝗆-𝖻𝗅𝗈𝖼𝗄𝖾𝖽-𝟬",
    "invites_blocked": "🔗 | 𝗂𝗇𝗏𝗂𝗍𝖾𝗌-𝖻𝗅𝗈𝖼𝗄𝖾𝖽-𝟬",
    "timeouts_issued": "⏱️ | 𝗍𝗂𝗆𝖾𝗈𝗎𝗍𝗌-𝗂𝗌𝗌𝗎𝖾𝖽-𝟬",
    "quarantines": "☣️ | 𝗊𝗎𝖺𝗋𝖺𝗇𝗍𝗂𝗇𝖾𝖽-𝟬",
    "open_tickets": "🎫 | 𝗈𝗉𝖾𝗇-𝗍𝗂𝖼𝗄𝖾𝗍𝗌-𝗇-𝖺",
    "claimed_tickets": "🙋 | 𝖼𝗅𝖺𝗂𝗆𝖾𝖽-𝗍𝗂𝖼𝗄𝖾𝗍𝗌-𝗇-𝖺",
    "closed_tickets": "✅ | 𝖼𝗅𝗈𝗌𝖾𝖽-𝗍𝗂𝖼𝗄𝖾𝗍𝗌-𝗇-𝖺",
}


class FakePermissions:
    manage_channels = True
    manage_roles = True
    administrator = False


class FakeMember:
    guild_permissions = FakePermissions()


class FakeRole:
    pass


class FakeCategoryChannel:
    def __init__(self, channel_id: int, name: str):
        self.id = channel_id
        self.name = name
        self.voice_channels = []
        self.position = 0

    async def edit(self, **kwargs):
        if "position" in kwargs:
            self.position = kwargs["position"]
        if "name" in kwargs:
            self.name = kwargs["name"]

    async def set_permissions(self, role, **kwargs):
        pass


class FakeVoiceChannel:
    def __init__(self, channel_id: int, name: str, category_id: int):
        self.id = channel_id
        self.name = name
        self.category_id = category_id
        self.category = None

    async def edit(self, *, name: str, reason: str):
        self.name = name


class FakeGuild:
    def __init__(self, *, with_orphan: bool = True):
        self.id = 4242
        self.member_count = 48
        self.me = FakeMember()
        self.default_role = FakeRole()
        self.categories = []
        self.channels = []
        self._channels = {}
        self._next_id = 9000
        self.created_categories = 0
        if with_orphan:
            category = FakeCategoryChannel(700, ORPHAN_CATEGORY_NAME)
            self.categories.append(category)
            self._channels[category.id] = category
            next_id = 701
            for key in security_stats.STAT_CHANNEL_PREFIXES:
                channel = FakeVoiceChannel(next_id, ORPHAN_CHANNEL_NAMES[key], category.id)
                channel.category = category
                next_id += 1
                category.voice_channels.append(channel)
                self.channels.append(channel)
                self._channels[channel.id] = channel

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))

    async def create_category(self, name: str, *, overwrites, reason: str):
        self.created_categories += 1
        category = FakeCategoryChannel(self._next_id, name)
        self._next_id += 1
        self.categories.append(category)
        self._channels[category.id] = category
        return category

    async def create_voice_channel(self, name: str, *, category, reason: str):
        channel = FakeVoiceChannel(self._next_id, name, category.id)
        channel.category = category
        self._next_id += 1
        category.voice_channels.append(channel)
        self.channels.append(channel)
        self._channels[channel.id] = channel
        return channel


def _patch_discord(monkeypatch) -> None:
    monkeypatch.setattr(security_stats.discord, "CategoryChannel", FakeCategoryChannel)
    monkeypatch.setattr(security_stats.discord, "VoiceChannel", FakeVoiceChannel)


def test_orphan_category_is_recognised_as_owned(monkeypatch) -> None:
    _patch_discord(monkeypatch)
    guild = FakeGuild()
    category = guild.categories[0]
    prefs = security_stats.security_stats_preferences({})
    assert security_stats._category_has_stats_evidence(category, prefs) is True
    assert security_stats._find_owned_category(guild, {}) is category
    assert security_stats._looks_like_cached_stats_category(category) is True


def test_orphan_channels_are_found_per_metric_key(monkeypatch) -> None:
    _patch_discord(monkeypatch)
    guild = FakeGuild()
    category = guild.categories[0]
    prefs = security_stats.security_stats_preferences({})
    for key, channel in zip(security_stats.STAT_CHANNEL_PREFIXES, category.voice_channels):
        found = security_stats._find_existing_stat_channel(
            guild,
            category,
            key=key,
            saved_id=0,
            preferences=prefs,
        )
        assert found is channel, key


def test_framed_category_without_stat_channels_is_not_claimed(monkeypatch) -> None:
    _patch_discord(monkeypatch)
    guild = FakeGuild(with_orphan=False)
    category = FakeCategoryChannel(700, ORPHAN_CATEGORY_NAME)
    guild.categories.append(category)
    guild._channels[category.id] = category
    prefs = security_stats.security_stats_preferences({})
    assert security_stats._category_has_stats_evidence(category, prefs) is False
    assert security_stats._find_owned_category(guild, {}) is None


def test_enable_adopts_orphan_display_instead_of_duplicating(monkeypatch) -> None:
    security_stats._DISPLAY_LOCKS.clear()
    security_stats._LAST_REFRESH_AT.clear()
    _patch_discord(monkeypatch)

    state = {
        security_stats.SECURITY_STATS_COUNTS_KEY: {
            "spam_blocked": 0,
            "invites_blocked": 1760,
            "timeouts_issued": 0,
            "quarantines": 0,
        }
    }
    writes = []

    async def fake_get_guild_config(guild_id: int, refresh: bool = False):
        assert guild_id == 4242
        return dict(state)

    async def fake_upsert_guild_config(guild_id: int, updates):
        assert guild_id == 4242
        writes.append(dict(updates))
        state.update(updates)
        return state

    async def fake_spam_guard_enabled(guild_id: int):
        return True

    async def fake_ticket_status_counts(guild_id: int):
        return {"open_tickets": 1, "claimed_tickets": 0, "closed_tickets": 7}

    monkeypatch.setattr(security_stats, "get_guild_config", fake_get_guild_config)
    monkeypatch.setattr(security_stats, "upsert_guild_config", fake_upsert_guild_config)
    monkeypatch.setattr(security_stats, "_spam_guard_enabled", fake_spam_guard_enabled)
    monkeypatch.setattr(security_stats, "_ticket_status_counts", fake_ticket_status_counts)

    guild = FakeGuild()
    category = guild.categories[0]
    ok, note = asyncio.run(security_stats.ensure_security_stats_display(guild))

    assert ok is True, note
    # Adopted, not duplicated: no new category, same channels re-used.
    assert guild.created_categories == 0
    assert len(guild.categories) == 1
    names = [channel.name for channel in category.voice_channels]
    assert "👥 Members: 48" in names
    assert "🔗 Invites Blocked: 1.76K" in names
    assert "🎫 Open Tickets: 1" in names
    saved = writes[-1]
    assert saved[security_stats.SECURITY_STATS_ENABLED_KEY] is True
    assert saved[security_stats.SECURITY_STATS_CATEGORY_ID_KEY] == str(category.id)
    assert saved[security_stats.SECURITY_STATS_CHANNEL_IDS_KEY] == {
        key: str(channel.id)
        for key, channel in zip(
            security_stats.STAT_CHANNEL_PREFIXES, category.voice_channels
        )
    }
