"""Variety packs (remainders R6, 2026-12-31): built-in themed
level-up message packs with shuffle-bag non-repetition.

Owner-directed: a guild with no custom message gets its chosen pack
(General until it picks another) — nobody has to write anything.
Everything lives in the existing ``leveling_settings_v1`` payload.
Route tests follow the PR #1019 pattern: invoke the REAL route ->
opener chain (never mock the opener), stubbing only the data layer.
"""
from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from stoney_verify import leveling_service as svc
from stoney_verify.leveling_announce_packs import ANNOUNCE_PACKS
from stoney_verify.commands_ext import public_leveling as lpanel
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify import leveling_runtime

GUILD_ID = 1514374173517152418
REQUIRED_PACKS = {"general", "stoner_gaming", "gaming", "anime", "chill", "music", "sports"}


# ---------------------------------------------------------------------------
# Fakes (same shapes as the R5 polish tests)
# ---------------------------------------------------------------------------

class FakeRole:
    def __init__(self, role_id, name="Role", *, managed=False, position=1):
        self.id = int(role_id)
        self.name = name
        self.managed = managed
        self.position = int(position)

    @property
    def mention(self):
        return f"<@&{self.id}>"

    def __gt__(self, other):
        return self.position > other.position


def _fake_interaction(*, channel=None):
    guild = SimpleNamespace(
        id=GUILD_ID, name="The 420 Lobby", owner_id=999,
        get_role=lambda role_id: None,
        get_channel=lambda _channel_id: channel,
        get_member=lambda _user_id: None,
        me=SimpleNamespace(top_role=FakeRole(999999, "BotTop", position=100)),
    )
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=123456789),
        permissions=SimpleNamespace(manage_guild=True, administrator=False),
        response=SimpleNamespace(
            is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _config_store(config):
    store = {"config": config}

    async def fake_get(guild_id, **kwargs):
        return store["config"]

    async def fake_upsert(guild_id, payload):
        store["config"] = {**store["config"], **payload}

    return store, fake_get, fake_upsert


def _button(view, label):
    return next(c for c in view.children if getattr(c, "label", None) == label)


def _sent(interaction):
    return interaction.response.send_message.await_args.kwargs


# ---------------------------------------------------------------------------
# 1. The packs themselves
# ---------------------------------------------------------------------------

def test_all_required_packs_exist_with_at_least_30_distinct_messages():
    assert REQUIRED_PACKS <= set(ANNOUNCE_PACKS)
    for key, (label, messages) in ANNOUNCE_PACKS.items():
        assert label, key
        assert len(messages) >= 30, key
        assert len(set(messages)) == len(messages), f"duplicate message in pack {key}"


def test_every_template_uses_and_renders_all_three_variables():
    for key, (_label, messages) in ANNOUNCE_PACKS.items():
        for template in messages:
            assert "{user}" in template and "{level}" in template and "{server}" in template, (key, template)
            rendered = svc.render_template(
                template, user_mention="<@42>", level=7, server_name="Test Server",
            )
            assert "<@42>" in rendered and "7" in rendered and "Test Server" in rendered
            assert "{user}" not in rendered and "{level}" not in rendered and "{server}" not in rendered


# ---------------------------------------------------------------------------
# 2. Settings: defaults, roundtrip, sanitising
# ---------------------------------------------------------------------------

def test_pack_settings_default_to_general_with_empty_bag():
    settings = svc.parse_settings({"enabled": True})
    assert settings.announce_pack == "general"
    assert settings.announce_pack_bag == ()
    assert settings.announce_pack_last == -1
    # An old payload (Slice 1 shape) loads unchanged apart from defaults.
    old = svc.parse_settings({"enabled": True, "rewards": {"5": 123}})
    assert old.announce_pack == "general" and old.rewards == {5: 123}


def test_pack_settings_roundtrip_and_invalid_values_fall_back():
    settings = svc.LevelingSettings(
        announce_pack="stoner_gaming", announce_pack_bag=(3, 1, 4), announce_pack_last=9,
    )
    payload = svc.settings_payload(settings)
    assert payload["announce_pack"] == "stoner_gaming"
    assert payload["announce_pack_bag"] == [3, 1, 4]
    assert payload["announce_pack_last"] == 9
    assert svc.parse_settings(payload) == settings
    bad = svc.parse_settings({"announce_pack": "not-a-pack", "announce_pack_bag": [0, 0, 9999, -2], "announce_pack_last": 9999})
    assert bad.announce_pack == "general"
    assert bad.announce_pack_bag == (0,)  # deduped + out-of-range dropped
    assert bad.announce_pack_last == -1


# ---------------------------------------------------------------------------
# 3. Shuffle-bag: full cycle = every message once; no repeat over the seam
# ---------------------------------------------------------------------------

def test_shuffle_bag_full_cycles_never_repeat_within_or_across():
    for key, (_label, messages) in ANNOUNCE_PACKS.items():
        rng = random.Random(hash(key) & 0xFFFF)
        settings = svc.LevelingSettings(announce_pack=key)
        drawn = []
        for _ in range(len(messages) * 2):
            template, settings = svc.draw_pack_template(settings, rng=rng)
            drawn.append(template)
        first_cycle, second_cycle = drawn[: len(messages)], drawn[len(messages):]
        assert sorted(first_cycle) == sorted(messages), key
        assert sorted(second_cycle) == sorted(messages), key
        assert first_cycle[-1] != second_cycle[0], f"repeat across reshuffle in {key}"


def test_draw_advances_bag_by_one_and_records_last():
    settings = svc.LevelingSettings(announce_pack="general")
    size = len(ANNOUNCE_PACKS["general"][1])
    _template, updated = svc.draw_pack_template(settings, rng=random.Random(1))
    assert len(updated.announce_pack_bag) == size - 1
    assert 0 <= updated.announce_pack_last < size
    assert updated.announce_pack_bag != settings.announce_pack_bag


# ---------------------------------------------------------------------------
# 4. Precedence: per-level -> custom -> pack
# ---------------------------------------------------------------------------

def test_announce_message_for_precedence():
    override = svc.LevelingSettings(
        announce_message="Custom {user} {level} {server}",
        level_announce_messages={10: "Override {user} {level} {server}"},
        announce_pack="gaming",
    )
    text, updated = svc.announce_message_for(
        override, user_mention="<@1>", level=10, server_name="Srv", rng=random.Random(3),
    )
    assert text == "Override <@1> 10 Srv" and updated is None
    text, updated = svc.announce_message_for(
        override, user_mention="<@1>", level=9, server_name="Srv", rng=random.Random(3),
    )
    assert text == "Custom <@1> 9 Srv" and updated is None
    plain = svc.LevelingSettings(announce_pack="gaming")
    text, updated = svc.announce_message_for(
        plain, user_mention="<@1>", level=9, server_name="Srv", rng=random.Random(3),
    )
    assert updated is not None and updated.announce_pack == "gaming"
    rendered_pack = {
        svc.render_template(t, user_mention="<@1>", level=9, server_name="Srv")
        for t in ANNOUNCE_PACKS["gaming"][1]
    }
    assert text in rendered_pack


def test_with_announce_pack_switch_resets_bag_and_validates():
    settings = svc.LevelingSettings(announce_pack="general", announce_pack_bag=(1, 2), announce_pack_last=5)
    updated, error = svc.with_announce_pack(settings, "sports")
    assert error == "" and updated.announce_pack == "sports"
    assert updated.announce_pack_bag == () and updated.announce_pack_last == -1
    same, error = svc.with_announce_pack(settings, "general")
    assert error == "" and same == settings
    bad, error = svc.with_announce_pack(settings, "nope")
    assert error == "invalid" and bad == settings


def test_preview_shows_samples_without_touching_rotation():
    settings = svc.LevelingSettings(announce_pack="music", announce_pack_bag=(0, 1, 2), announce_pack_last=4)
    samples = svc.preview_pack_messages(
        settings, user_mention="<@1>", level=10, server_name="Srv", rng=random.Random(7),
    )
    assert len(samples) == 3 and len(set(samples)) == 3
    assert all("<@1>" in s and "Srv" in s for s in samples)
    assert settings.announce_pack_bag == (0, 1, 2) and settings.announce_pack_last == 4


# ---------------------------------------------------------------------------
# 5. Real route -> opener chain: pack panel, preview, picker
# ---------------------------------------------------------------------------

def test_real_route_pack_panel_preview_and_pick():
    async def run():
        store, fake_get, fake_upsert = _config_store({"leveling_settings_v1": {"enabled": True}})
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            opener = _fake_interaction()
            await surface._route_feature(opener, "levels")
            view = _sent(opener)["view"]
            press = _fake_interaction()
            await _button(view, "XP Rules").callback(press)
            rules_view = _sent(press)["view"]
            press2 = _fake_interaction()
            await _button(rules_view, "Level-Up Messages").callback(press2)
            announce_view = _sent(press2)["view"]
            assert isinstance(announce_view, lpanel.AnnounceView)
            assert "General message pack" in (_sent(press2).get("content") or "")
            press3 = _fake_interaction()
            await _button(announce_view, "Message Pack").callback(press3)
            pack_view = _sent(press3)["view"]
            assert isinstance(pack_view, lpanel.AnnouncePackView)
            pack_text = _sent(press3).get("content") or ""
            assert "Stoner & Gaming" in pack_text and "General" in pack_text
            # Preview: three samples, rotation untouched.
            press4 = _fake_interaction()
            await _button(pack_view, "Preview a Few").callback(press4)
            preview_text = _sent(press4).get("content") or ""
            assert preview_text.count("• ") >= 3 and "Level 10" in preview_text or "10" in preview_text
            # Pick the Stoner & Gaming pack through the real picker.
            press5 = _fake_interaction()
            await _button(pack_view, "Choose a Pack").callback(press5)
            picker = _sent(press5)["view"]
            picked = _fake_interaction()
            await picker.handle_pick(picked, "stoner_gaming")
            assert "Stoner & Gaming" in (_sent(picked).get("content") or "")
            saved = svc.settings_from_config(store["config"])
            assert saved.announce_pack == "stoner_gaming"
            assert saved.announce_pack_bag == () and saved.announce_pack_last == -1
    asyncio.run(run())


def test_open_announce_pack_panel_direct_opener():
    async def run():
        store, fake_get, fake_upsert = _config_store({"leveling_settings_v1": {"enabled": True}})
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            opener = _fake_interaction()
            await lpanel.open_announce_pack_panel(opener)
            assert isinstance(_sent(opener)["view"], lpanel.AnnouncePackView)
            assert "Message Pack" in (_sent(opener).get("content") or "")
    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. Runtime: a pack draw is persisted; a custom message is not a draw
# ---------------------------------------------------------------------------

def test_message_announce_persists_advanced_bag():
    async def run():
        channel = SimpleNamespace(id=777, send=AsyncMock())
        guild = SimpleNamespace(id=GUILD_ID, name="The 420 Lobby", get_channel=lambda _cid: None)
        author = SimpleNamespace(mention="<@42>")
        message = SimpleNamespace(guild=guild, channel=channel, author=author)
        result = SimpleNamespace(new_level=5)
        settings = svc.LevelingSettings()
        upsert = AsyncMock()
        store_config = {"leveling_settings_v1": svc.settings_payload(settings)}

        async def fake_get(guild_id, **kwargs):
            return store_config

        with patch.object(leveling_runtime, "upsert_guild_config", new=upsert), \
                patch.object(leveling_runtime, "get_guild_config", new=fake_get):
            await leveling_runtime._announce_level_up(message, None, settings, result, [])
        channel.send.assert_awaited_once()
        text = channel.send.await_args.args[0]
        assert "<@42>" in text and "{user}" not in text
        upsert.assert_awaited_once()
        payload = upsert.await_args.args[1]["leveling_settings_v1"]
        size = len(ANNOUNCE_PACKS["general"][1])
        assert len(payload["announce_pack_bag"]) == size - 1
        assert 0 <= payload["announce_pack_last"] < size
    asyncio.run(run())


def test_message_announce_with_custom_message_draws_nothing():
    async def run():
        channel = SimpleNamespace(id=777, send=AsyncMock())
        guild = SimpleNamespace(id=GUILD_ID, name="The 420 Lobby", get_channel=lambda _cid: None)
        author = SimpleNamespace(mention="<@42>")
        message = SimpleNamespace(guild=guild, channel=channel, author=author)
        result = SimpleNamespace(new_level=5)
        settings = svc.LevelingSettings(announce_message="Yo {user}, level {level}!")
        upsert = AsyncMock()
        store_config = {"leveling_settings_v1": svc.settings_payload(settings)}

        async def fake_get(guild_id, **kwargs):
            return store_config

        with patch.object(leveling_runtime, "upsert_guild_config", new=upsert), \
                patch.object(leveling_runtime, "get_guild_config", new=fake_get):
            await leveling_runtime._announce_level_up(message, None, settings, result, [])
        assert channel.send.await_args.args[0] == "Yo <@42>, level 5!"
        upsert.assert_not_awaited()
    asyncio.run(run())
