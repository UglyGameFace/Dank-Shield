"""Polish batch (remainders R5, 2026-12-31): rank-card colour,
per-level announcement overrides, whole-server XP reset.

Everything lives in the existing ``leveling_settings_v1`` payload and
the existing levels panel. Route tests follow the PR #1019 pattern:
invoke the REAL route -> opener chain (never mock the opener),
stubbing only the data layer.
"""
from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stoney_verify import leveling_service as svc
from stoney_verify.commands_ext import public_leveling as lpanel
from stoney_verify.commands_ext import public_command_surface_v2 as surface

GUILD_ID = 1514374173517152418
OTHER_GUILD_ID = 2222222222222222222


# ---------------------------------------------------------------------------
# Fakes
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


def _fake_interaction(*, config=None, channel=None):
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

    async def fake_get(guild_id):
        return store["config"]

    async def fake_upsert(guild_id, payload):
        store["config"] = {**store["config"], **payload}

    return store, fake_get, fake_upsert


def _button(view, label):
    return next(c for c in view.children if getattr(c, "label", None) == label)


def _sent(interaction):
    return interaction.response.send_message.await_args.kwargs


# ---------------------------------------------------------------------------
# 1. Rank-card colour: settings parse / payload / defaults
# ---------------------------------------------------------------------------

def test_rank_card_color_defaults_to_todays_look():
    settings = svc.parse_settings({"enabled": True})
    assert settings.rank_card_color == ""
    assert svc.rank_card_color_hex(settings) == ""
    assert svc.settings_payload(settings)["rank_card_color"] == ""


def test_rank_card_color_roundtrip_and_invalid_falls_back():
    settings = svc.LevelingSettings(rank_card_color="purple")
    payload = svc.settings_payload(settings)
    assert payload["rank_card_color"] == "purple"
    assert svc.parse_settings(payload) == settings
    assert svc.rank_card_color_hex(settings) == "#A855F7"
    assert svc.rank_card_color_label(settings) == "Purple"
    bad = svc.parse_settings({"rank_card_color": "#FF0000"})  # no free-form hex
    assert bad.rank_card_color == ""


def test_rank_card_color_named_set_is_small_and_valid():
    assert 0 < len(svc.RANK_CARD_COLORS) <= 12
    for key, (label, hex_value) in svc.RANK_CARD_COLORS.items():
        assert key and label and hex_value.startswith("#") and len(hex_value) == 7


# ---------------------------------------------------------------------------
# 2. Per-level announcement overrides: set/clear + precedence
# ---------------------------------------------------------------------------

def test_level_override_set_clear_cap_invalid():
    messages, error = svc.set_level_announce_override({}, level=10, text="Big ten!")
    assert error == "" and messages == {10: "Big ten!"}
    messages, error = svc.set_level_announce_override(messages, level=1, text="nope")
    assert error == "invalid"
    messages, error = svc.set_level_announce_override(messages, level=10, text="   ")
    assert error == "invalid"
    full = {level: "x" for level in range(2, 2 + svc.MAX_LEVEL_ANNOUNCE_OVERRIDES)}
    out, error = svc.set_level_announce_override(full, level=999, text="one more")
    assert error == "cap" and out == svc.LevelingSettings(level_announce_messages=full).level_announce_messages
    out, removed = svc.clear_level_announce_override({10: "Big ten!"}, level=10)
    assert removed and out == {}
    out, removed = svc.clear_level_announce_override({10: "Big ten!"}, level=11)
    assert not removed and out == {10: "Big ten!"}


def test_level_override_payload_roundtrip():
    settings = svc.LevelingSettings(level_announce_messages={10: "Ten!", 5: "Five!"})
    payload = svc.settings_payload(settings)
    assert payload["level_announce_messages"] == {"5": "Five!", "10": "Ten!"}
    assert svc.parse_settings(payload) == settings
    assert svc.parse_settings({"enabled": True}).level_announce_messages == {}


def test_render_precedence_override_beats_guild_custom_beats_default():
    settings = svc.LevelingSettings(
        announce_message="Guild custom {user} {level} {server}",
        level_announce_messages={10: "Override {user} {level} {server}"},
    )
    assert svc.render_announce_message(
        settings, user_mention="<@1>", level=10, server_name="Srv",
    ) == "Override <@1> 10 Srv"
    assert svc.render_announce_message(
        settings, user_mention="<@1>", level=9, server_name="Srv",
    ) == "Guild custom <@1> 9 Srv"
    plain = svc.LevelingSettings()
    assert svc.render_announce_message(
        plain, user_mention="<@1>", level=10, server_name="Srv",
    ) == "🎉 <@1> reached **Level 10**!"


# ---------------------------------------------------------------------------
# 3. Whole-server reset: service scoping (fake Postgres layer)
# ---------------------------------------------------------------------------

class _FakeCursor:
    def __init__(self, store, calls):
        self.store = store
        self.calls = calls
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        guild_id = int(params[0])
        if sql.strip().startswith("select user_id"):
            self._rows = [(uid,) for uid in self.store.get(guild_id, [])]
        elif sql.strip().startswith("delete"):
            self.store[guild_id] = []

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, store, calls):
        self.store = store
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self.store, self.calls)


def test_reset_guild_xp_wipes_only_that_guild_and_reports_ids():
    store = {GUILD_ID: [11, 22, 33], OTHER_GUILD_ID: [44, 55]}
    calls = []
    with patch.object(svc, "_connect", lambda: _FakeConn(store, calls)):
        affected = svc.reset_guild_xp_sync(GUILD_ID)
    assert affected == [11, 22, 33]
    assert store[GUILD_ID] == []
    assert store[OTHER_GUILD_ID] == [44, 55]  # untouched
    delete_calls = [c for c in calls if c[0].strip().startswith("delete")]
    assert len(delete_calls) == 1 and delete_calls[0][1] == (GUILD_ID,)


# ---------------------------------------------------------------------------
# Panel: real route -> opener chain (openers never mocked)
# ---------------------------------------------------------------------------

def test_openers_are_plain_coroutines():
    assert inspect.iscoroutinefunction(lpanel.open_levels_panel)
    assert inspect.iscoroutinefunction(lpanel.open_per_level_announce_panel)


def test_panel_views_stay_within_nine_controls():
    assert len(lpanel.LevelingPanelView(owner_id=1).children) <= 9
    assert len(lpanel.LevelingRulesView(owner_id=1).children) <= 9
    assert len(lpanel.AnnounceView(owner_id=1).children) <= 9
    assert len(lpanel.AdminMemberPickView(owner_id=1).children) <= 9
    assert len(lpanel.PerLevelAnnounceView(owner_id=1).children) <= 9
    assert len(lpanel.ServerResetFirstConfirmView(owner_id=1).children) <= 9
    assert len(lpanel.ServerResetFinalConfirmView(owner_id=1).children) <= 9


def test_real_route_colour_pick_persists_and_renders_on_card():
    async def run():
        store, fake_get, fake_upsert = _config_store({"leveling_settings_v1": {"enabled": True}})
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            # Real route -> levels panel.
            opener = _fake_interaction()
            await surface._route_feature(opener, "levels")
            view = _sent(opener)["view"]
            assert isinstance(view, lpanel.LevelingPanelView)
            # Levels panel -> XP Rules.
            press = _fake_interaction()
            await _button(view, "XP Rules").callback(press)
            rules_view = _sent(press)["view"]
            assert isinstance(rules_view, lpanel.LevelingRulesView)
            # XP Rules -> Rank Card Colour picker.
            press2 = _fake_interaction()
            await _button(rules_view, "Rank Card Colour").callback(press2)
            picker = _sent(press2)["view"]
            picked = _fake_interaction()
            await picker.handle_pick(picked, "purple")
            text = _sent(picked).get("content") or ""
            assert "Purple" in text
            saved = svc.settings_from_config(store["config"])
            assert saved.rank_card_color == "purple"
            # The saved colour reaches the rank-card renderer as the accent.
            captured = {}

            async def fake_render(member, *, style, role_labels, date_labels, platform_labels, level=None, total_xp=None):
                captured.update(style)
                return b"png"

            member = SimpleNamespace(
                id=42, guild=SimpleNamespace(id=GUILD_ID), display_name="Member",
            )
            with patch.object(lpanel, "get_member", new=AsyncMock(return_value={
                        "level": 5, "xp": 1000, "into_level": 0, "next_level_xp": 500,
                    })), patch.object(lpanel, "rank_of", new=AsyncMock(return_value=3)), \
                    patch("stoney_verify.profile_signature_live_renderer.render_member_profile_signature",
                          new=fake_render):
                card = await lpanel._rank_card_file(member, store["config"])
            assert card is not None
            assert captured["color_mode"] == "custom"
            assert captured["custom_primary"] == "#A855F7"
            # Default (no colour picked) leaves the style untouched.
            captured.clear()
            with patch.object(lpanel, "get_member", new=AsyncMock(return_value={
                        "level": 5, "xp": 1000, "into_level": 0, "next_level_xp": 500,
                    })), patch.object(lpanel, "rank_of", new=AsyncMock(return_value=3)), \
                    patch("stoney_verify.profile_signature_live_renderer.render_member_profile_signature",
                          new=fake_render):
                await lpanel._rank_card_file(member, {"leveling_settings_v1": {"enabled": True}})
            assert captured["custom_primary"] == ""
    asyncio.run(run())


def test_real_route_per_level_set_and_clear_flow():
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
            press3 = _fake_interaction()
            await _button(announce_view, "Per-Level Messages").callback(press3)
            per_level_view = _sent(press3)["view"]
            assert isinstance(per_level_view, lpanel.PerLevelAnnounceView)
            assert "None set yet" in (_sent(press3).get("content") or "")
            # Set an override through the real modal.
            press4 = _fake_interaction()
            await _button(per_level_view, "Set a Level Message").callback(press4)
            modal = press4.response.send_modal.await_args.args[0]
            assert isinstance(modal, lpanel._LevelAnnounceModal)
            modal.level_input._value = "10"
            modal.message_input._value = "Huge! {user} hit Level {level} in {server}!"
            submit = _fake_interaction()
            await modal.on_submit(submit)
            assert "Level 10" in (_sent(submit).get("content") or "")
            saved = svc.settings_from_config(store["config"])
            assert saved.level_announce_messages == {10: "Huge! {user} hit Level {level} in {server}!"}
            # The renderer honours it over a guild custom message.
            with_custom = svc.LevelingSettings(
                announce_message="custom {level}", level_announce_messages=saved.level_announce_messages,
            )
            assert svc.render_announce_message(
                with_custom, user_mention="<@1>", level=10, server_name="Srv",
            ) == "Huge! <@1> hit Level 10 in Srv!"
            # Clear it through the real picker.
            opener2 = _fake_interaction()
            await lpanel.open_per_level_announce_panel(opener2)
            per_level_view2 = _sent(opener2)["view"]
            assert "Level 10" in (_sent(opener2).get("content") or "")
            press5 = _fake_interaction()
            await _button(per_level_view2, "Clear a Level Message").callback(press5)
            picker = _sent(press5)["view"]
            picked = _fake_interaction()
            await picker.handle_pick(picked, "10")
            assert "Cleared the Level 10" in (_sent(picked).get("content") or "")
            assert svc.settings_from_config(store["config"]).level_announce_messages == {}
    asyncio.run(run())


def test_real_route_reset_needs_both_confirms_and_reports_count():
    async def run():
        store, fake_get, fake_upsert = _config_store({"leveling_settings_v1": {"enabled": True}})
        channel = SimpleNamespace(send=AsyncMock())
        reset_mock = AsyncMock(return_value=[11, 22, 33])
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert), \
                patch.object(lpanel, "reset_guild_xp", new=reset_mock), \
                patch.object(lpanel, "get_modlog_channel_id", new=AsyncMock(return_value=555)):
            opener = _fake_interaction()
            await surface._route_feature(opener, "levels")
            view = _sent(opener)["view"]
            press = _fake_interaction()
            await _button(view, "Manage Member XP").callback(press)
            admin_view = _sent(press)["view"]
            assert isinstance(admin_view, lpanel.AdminMemberPickView)
            # First panel press: only opens the first confirm.
            press2 = _fake_interaction(channel=channel)
            await _button(admin_view, "Reset All Server XP").callback(press2)
            first_view = _sent(press2)["view"]
            assert isinstance(first_view, lpanel.ServerResetFirstConfirmView)
            reset_mock.assert_not_awaited()
            # First confirm press: still nothing changes.
            press3 = _fake_interaction(channel=channel)
            await _button(first_view, "Yes, I Want to Reset Everyone's XP").callback(press3)
            final_view = _sent(press3)["view"]
            assert isinstance(final_view, lpanel.ServerResetFinalConfirmView)
            assert "cannot be undone" in (_sent(press3).get("content") or "")
            reset_mock.assert_not_awaited()
            # Final confirm press: the reset runs, is mod-logged, count stated.
            press4 = _fake_interaction(channel=channel)
            await _button(final_view, "Yes, Wipe All XP — This Cannot Be Undone").callback(press4)
            reset_mock.assert_awaited_once_with(GUILD_ID)
            text = _sent(press4).get("content") or ""
            assert "3 member(s)" in text and "reset to 0 XP and Level 1" in text
            channel.send.assert_awaited_once()  # mod-log entry attempted
            embed = channel.send.await_args.kwargs["embed"]
            assert "Reset all server XP" in str(embed.title)
    asyncio.run(run())


def test_reset_cancel_changes_nothing():
    async def run():
        reset_mock = AsyncMock(return_value=[])
        with patch.object(lpanel, "reset_guild_xp", new=reset_mock):
            view = lpanel.ServerResetFirstConfirmView(owner_id=123456789)
            press = _fake_interaction()
            await _button(view, "Cancel").callback(press)
            assert "nothing was changed" in (_sent(press).get("content") or "")
            reset_mock.assert_not_awaited()
    asyncio.run(run())
