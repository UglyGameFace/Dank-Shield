"""Leveling Depth I (2026-12-30): no-XP lists, multipliers, double-XP
window, staff XP tools, announcement routing.

Route tests follow the PR #1019 pattern: invoke the REAL route -> opener
chain (never mock the opener), stubbing only the data layer, and assert an
initial response is produced. Unit tests cover the pure service logic and
the runtime award/announce paths with the data layer stubbed.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from stoney_verify import leveling_service as svc
from stoney_verify.commands_ext import public_leveling
from stoney_verify.commands_ext import public_command_surface_v2 as surface

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()
GUILD_ID = 1514374173517152418


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _fake_interaction(*, manager: bool = True) -> SimpleNamespace:
    guild = SimpleNamespace(
        id=GUILD_ID,
        name="The 420 Lobby",
        owner_id=999,
        get_role=lambda _role_id: None,
        get_channel=lambda _channel_id: None,
        get_member=lambda _user_id: None,
    )
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=123456789),
        permissions=SimpleNamespace(manage_guild=manager, administrator=False),
        response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


class FakeStore:
    def __init__(self):
        self.rows = {}

    def fetch(self, guild_id, user_id, *, for_update=False):
        row = self.rows.get((guild_id, user_id))
        return dict(row) if row else None

    def save(self, guild_id, user_id, *, xp, last_award_at, opted_out):
        self.rows[(guild_id, user_id)] = {
            "xp": xp, "last_award_at": last_award_at, "opted_out": opted_out,
        }


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(svc, "_fetch_row_sync", fake.fetch)
    monkeypatch.setattr(svc, "_save_row_sync", fake.save)
    return fake


def _button(view, label):
    return next(c for c in view.children if getattr(c, "label", None) == label)


# ---------------------------------------------------------------------------
# Route -> real opener regression (PR #1019 pattern)
# ---------------------------------------------------------------------------

def test_levels_route_produces_initial_response_with_depth1_controls():
    async def run():
        interaction = _fake_interaction()
        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}}}
        with patch.object(public_leveling, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._route_feature(interaction, "levels")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        view = payload.get("view")
        assert view is not None
        labels = [getattr(c, "label", None) for c in view.children]
        assert "XP Rules" in labels and "Manage Member XP" in labels
        buttons = [c for c in view.children if c.__class__.__name__ == "Button"]
        assert len(buttons) <= 9
    asyncio.run(run())


def test_levels_panel_press_rules_opens_rules_view_for_manager():
    async def run():
        interaction = _fake_interaction(manager=True)
        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}}}
        with patch.object(public_leveling, "get_guild_config", new=AsyncMock(return_value=config)):
            await public_leveling.open_levels_panel(interaction)
        view = interaction.response.send_message.await_args.kwargs["view"]
        interaction.response.send_message.reset_mock()
        await _button(view, "XP Rules").callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        rules_view = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(rules_view, public_leveling.LevelingRulesView)
        labels = [getattr(c, "label", None) for c in rules_view.children]
        for expected in ("No-XP Channels", "No-XP Roles", "XP Multipliers", "Double XP Event", "Level-Up Messages"):
            assert expected in labels
    asyncio.run(run())


def test_levels_panel_press_rules_refused_for_non_manager():
    async def run():
        interaction = _fake_interaction(manager=False)
        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}}}
        with patch.object(public_leveling, "get_guild_config", new=AsyncMock(return_value=config)):
            await public_leveling.open_levels_panel(interaction)
        view = interaction.response.send_message.await_args.kwargs["view"]
        interaction.response.send_message.reset_mock()
        await _button(view, "XP Rules").callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        content = interaction.response.send_message.await_args.kwargs.get("content") or ""
        assert "server managers" in content
        assert interaction.response.send_message.await_args.kwargs.get("view") is None
    asyncio.run(run())


def test_admin_reset_press_path_confirms_logs_and_reports():
    async def run():
        interaction = _fake_interaction(manager=True)
        modlog_channel = SimpleNamespace(send=AsyncMock())
        interaction.guild.get_channel = lambda _cid: modlog_channel
        view = public_leveling.MemberXpActionsView(owner_id=interaction.user.id, member_id=222, member_name="Member Two")
        await _button(view, "Reset XP").callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        confirm_view = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(confirm_view, public_leveling.ResetConfirmView)
        interaction.response.send_message.reset_mock()
        outcome = {"old_xp": 350, "new_xp": 0, "old_level": 3, "new_level": 1}
        with patch.object(public_leveling, "admin_adjust_xp", new=AsyncMock(return_value=outcome)), \
                patch.object(public_leveling, "get_modlog_channel_id", new=AsyncMock(return_value=777)):
            await _button(confirm_view, "Yes, Reset Their XP").callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        content = interaction.response.send_message.await_args.kwargs.get("content") or ""
        assert "Reset XP" in content and "350" in content
        # The audit entry went to the mod-log channel.
        modlog_channel.send.assert_awaited_once()
    asyncio.run(run())


def test_noxp_remove_picker_removes_entries():
    async def run():
        interaction = _fake_interaction(manager=True)
        interaction.guild.get_channel = lambda cid: SimpleNamespace(id=cid, name=f"chan-{cid}", mention=f"<#{cid}>")
        saved = {}

        async def fake_upsert(_gid, payload):
            saved.update(payload)

        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}, "no_xp_channel_ids": [10, 11]}}
        view = public_leveling.NoXpChannelsView(owner_id=interaction.user.id, current_ids=frozenset({10, 11}))
        with patch.object(public_leveling, "get_guild_config", new=AsyncMock(return_value=config)), \
                patch.object(public_leveling, "upsert_guild_config", new=AsyncMock(side_effect=fake_upsert)):
            await _button(view, "Take Channels Off the List").callback(interaction)
            picker_view = interaction.response.send_message.await_args.kwargs["view"]
            assert picker_view.__class__.__name__ == "DankMultiPickerView"
            interaction.response.send_message.reset_mock()
            # Second load inside the pick handler must see the post-remove state
            # for the save-verification read; emulate by returning the saved payload.
            async def config_after(_gid):
                return {"leveling_settings_v1": saved.get("leveling_settings_v1", config["leveling_settings_v1"])}
            with patch.object(public_leveling, "get_guild_config", new=AsyncMock(side_effect=config_after)):
                await picker_view.handle_pick(interaction, ["10"])
        assert saved["leveling_settings_v1"]["no_xp_channel_ids"] == [11]
        content = interaction.response.send_message.await_args.kwargs.get("content") or ""
        assert "off the No-XP list" in content
    asyncio.run(run())


def test_admin_cancel_press_changes_nothing():
    async def run():
        interaction = _fake_interaction(manager=True)
        view = public_leveling.ResetConfirmView(owner_id=interaction.user.id, member_id=222, member_name="Member Two")
        with patch.object(public_leveling, "admin_adjust_xp", new=AsyncMock()) as adjust:
            await _button(view, "Cancel").callback(interaction)
        adjust.assert_not_awaited()
        content = interaction.response.send_message.await_args.kwargs.get("content") or ""
        assert "nothing was changed" in content
    asyncio.run(run())


# ---------------------------------------------------------------------------
# Settings: backward compatibility + roundtrip
# ---------------------------------------------------------------------------

def test_old_payload_loads_with_depth1_defaults():
    settings = svc.parse_settings({"enabled": True, "rewards": {"2": 42}})
    assert settings.enabled is True and settings.rewards == {2: 42}
    assert settings.no_xp_channel_ids == frozenset()
    assert settings.no_xp_role_ids == frozenset()
    assert settings.global_multiplier == 1.0
    assert settings.role_multipliers == {} and settings.channel_multipliers == {}
    assert settings.double_xp is None
    assert settings.announce_mode == "channel"
    assert settings.announce_channel_id is None
    assert settings.announce_message == ""


def test_new_payload_roundtrips():
    settings = svc.LevelingSettings(
        enabled=True, rewards={2: 42},
        no_xp_channel_ids=frozenset({10, 11}), no_xp_role_ids=frozenset({20}),
        global_multiplier=1.5, role_multipliers={20: 2.0}, channel_multipliers={10: 0.5},
        double_xp=svc.DoubleXpWindow(start_ts=NOW_TS, end_ts=NOW_TS + 3600, multiplier=2.0),
        announce_mode="custom", announce_channel_id=555,
        announce_message="GG {user}, level {level} in {server}!",
    )
    assert svc.parse_settings(svc.settings_payload(settings)) == settings


def test_bad_payload_values_are_dropped_not_fatal():
    settings = svc.parse_settings({
        "enabled": True, "rewards": {},
        "global_multiplier": "lots",
        "role_multipliers": {"20": 99, "x": 2, "21": 0.5},
        "channel_multipliers": {"10": -3},
        "double_xp": {"start_ts": 500, "end_ts": 100, "multiplier": 2},
        "announce_mode": "everywhere",
    })
    assert settings.global_multiplier == 1.0
    assert settings.role_multipliers == {20: 5.0, 21: 0.5}  # clamped to the 0-5 bound
    assert settings.channel_multipliers == {10: 0.0}
    assert settings.double_xp is None  # end before start is not a window
    assert settings.announce_mode == "channel"


# ---------------------------------------------------------------------------
# No-XP suppression + multipliers (pure)
# ---------------------------------------------------------------------------

def _settings(**kwargs):
    return svc.LevelingSettings(enabled=True, **kwargs)


def test_no_xp_channel_and_role_suppress():
    settings = _settings(no_xp_channel_ids=frozenset({10}), no_xp_role_ids=frozenset({20}))
    assert svc.is_no_xp(settings, channel_id=10, role_ids=[])
    assert svc.is_no_xp(settings, channel_id=11, role_ids=[20, 21])
    assert not svc.is_no_xp(settings, channel_id=11, role_ids=[21])


def test_multiplier_precedence_channel_then_role_then_global():
    settings = _settings(
        global_multiplier=1.5,
        role_multipliers={20: 2.0, 21: 3.0},
        channel_multipliers={10: 0.5},
    )
    # Channel wins over role and global.
    assert svc.base_multiplier(settings, channel_id=10, role_ids=[20]) == 0.5
    # Highest matching role wins over global.
    assert svc.base_multiplier(settings, channel_id=11, role_ids=[20, 21]) == 3.0
    # Global is the fallback.
    assert svc.base_multiplier(settings, channel_id=11, role_ids=[99]) == 1.5


def test_double_xp_window_active_expired_and_future():
    window = svc.DoubleXpWindow(start_ts=NOW_TS, end_ts=NOW_TS + 3600, multiplier=2.0)
    settings = _settings(global_multiplier=1.5, double_xp=window)
    assert svc.effective_multiplier(settings, channel_id=1, role_ids=[], now_ts=NOW_TS + 10) == 3.0
    assert svc.effective_multiplier(settings, channel_id=1, role_ids=[], now_ts=NOW_TS + 7200) == 1.5
    assert svc.effective_multiplier(settings, channel_id=1, role_ids=[], now_ts=NOW_TS - 10) == 1.5
    assert window.seconds_remaining(NOW_TS + 600) == 3000
    assert window.seconds_remaining(NOW_TS + 7200) == 0


def test_scaled_award_amounts():
    assert svc.scaled_award_amount(20, 2.0) == 40
    assert svc.scaled_award_amount(20, 0.5) == 10
    assert svc.scaled_award_amount(20, 0.0) == 0


# ---------------------------------------------------------------------------
# Award path with multipliers (storage stubbed)
# ---------------------------------------------------------------------------

def test_award_with_multiplier_end_to_end(store):
    result = svc.award_message_xp_sync(111, 222, amount=20, multiplier=2.0, now=NOW)
    assert result.awarded and result.xp == 40
    assert store.rows[(111, 222)]["xp"] == 40


def test_award_with_zero_multiplier_awards_nothing(store):
    result = svc.award_message_xp_sync(111, 222, amount=20, multiplier=0.0, now=NOW)
    assert not result.awarded and result.xp == 0
    assert (111, 222) not in store.rows


def test_award_multiplier_still_respects_cooldown(store):
    first = svc.award_message_xp_sync(111, 222, amount=25, multiplier=2.0, now=NOW)
    from datetime import timedelta
    second = svc.award_message_xp_sync(111, 222, amount=25, multiplier=2.0, now=NOW + timedelta(seconds=30))
    assert first.awarded and first.xp == 50
    assert not second.awarded


# ---------------------------------------------------------------------------
# Admin XP maths + storage
# ---------------------------------------------------------------------------

def test_xp_after_admin_pure():
    assert svc.xp_after_admin(100, "add", 250) == 350
    assert svc.xp_after_admin(100, "remove", 250) == 0
    assert svc.xp_after_admin(100, "set_level", 4) == 600
    assert svc.xp_after_admin(100, "reset", 0) == 0
    with pytest.raises(ValueError):
        svc.xp_after_admin(100, "add", 0)
    with pytest.raises(ValueError):
        svc.xp_after_admin(100, "set_level", 0)
    with pytest.raises(ValueError):
        svc.xp_after_admin(100, "bogus", 1)


def test_admin_adjust_xp_sync_changes_stored_values(store):
    store.rows[(111, 222)] = {"xp": 100, "last_award_at": NOW, "opted_out": True}
    outcome = svc.admin_adjust_xp_sync(111, 222, action="add", value=250)
    assert outcome == {"old_xp": 100, "new_xp": 350, "old_level": 2, "new_level": 3}
    row = store.rows[(111, 222)]
    assert row["xp"] == 350 and row["opted_out"] is True and row["last_award_at"] == NOW

    outcome = svc.admin_adjust_xp_sync(111, 222, action="remove", value=1000)
    assert outcome["new_xp"] == 0 and outcome["new_level"] == 1

    outcome = svc.admin_adjust_xp_sync(111, 222, action="set_level", value=4)
    assert outcome["new_xp"] == 600 and outcome["new_level"] == 4

    outcome = svc.admin_adjust_xp_sync(111, 222, action="reset")
    assert outcome["new_xp"] == 0 and outcome["new_level"] == 1
    assert store.rows[(111, 222)]["xp"] == 0


def test_admin_adjust_creates_row_for_new_member(store):
    outcome = svc.admin_adjust_xp_sync(111, 333, action="add", value=100)
    assert outcome["new_xp"] == 100 and outcome["new_level"] == 2
    assert store.rows[(111, 333)]["xp"] == 100


# ---------------------------------------------------------------------------
# Runtime: no-XP suppression, multiplier pass-through, announcements
# ---------------------------------------------------------------------------

def _fake_message(*, channel_id=10, member_roles=(), announce_channel=None):
    member = SimpleNamespace(
        id=222, roles=[SimpleNamespace(id=r) for r in member_roles],
        send=AsyncMock(),
    )
    channel = SimpleNamespace(id=channel_id, send=AsyncMock())
    guild = SimpleNamespace(
        id=111, name="The 420 Lobby",
        get_member=lambda _uid: member,
        get_channel=lambda _cid: announce_channel,
    )
    author = SimpleNamespace(id=222, bot=False, mention="<@222>")
    message = SimpleNamespace(guild=guild, author=author, channel=channel, content="hello")
    return message, member, channel


def _run_runtime(monkeypatch, *, config, message):
    from stoney_verify import leveling_runtime

    async def fake_config(_guild_id):
        return config

    calls = []

    async def fake_award(guild_id, user_id, **kwargs):
        calls.append(kwargs)
        return svc.AwardResult(True, 120, 1, 2)

    monkeypatch.setattr(leveling_runtime, "get_guild_config", fake_config)
    monkeypatch.setattr(leveling_runtime, "award_message_xp", fake_award)
    asyncio.run(leveling_runtime.on_message(message))
    return calls


def test_runtime_no_xp_channel_suppresses_award(monkeypatch):
    message, _member, _channel = _fake_message(channel_id=10)
    config = {svc.SETTINGS_KEY: {"enabled": True, "rewards": {}, "no_xp_channel_ids": [10]}}
    calls = _run_runtime(monkeypatch, config=config, message=message)
    assert calls == []


def test_runtime_no_xp_role_suppresses_award(monkeypatch):
    message, _member, _channel = _fake_message(channel_id=10, member_roles=(20,))
    config = {svc.SETTINGS_KEY: {"enabled": True, "rewards": {}, "no_xp_role_ids": [20]}}
    calls = _run_runtime(monkeypatch, config=config, message=message)
    assert calls == []


def test_runtime_passes_multiplier_to_award(monkeypatch):
    message, _member, channel = _fake_message(channel_id=10)
    config = {svc.SETTINGS_KEY: {"enabled": True, "rewards": {}, "global_multiplier": 2.0}}
    calls = _run_runtime(monkeypatch, config=config, message=message)
    assert calls and calls[0].get("multiplier") == 2.0
    channel.send.assert_awaited_once()  # default announcement in current channel


def test_runtime_announce_custom_channel_and_template(monkeypatch):
    custom_channel = SimpleNamespace(id=555, send=AsyncMock())
    message, _member, channel = _fake_message(channel_id=10, announce_channel=custom_channel)
    config = {svc.SETTINGS_KEY: {
        "enabled": True, "rewards": {},
        "announce_mode": "custom", "announce_channel_id": 555,
        "announce_message": "GG {user}, you hit Level {level} in {server}!",
    }}
    _run_runtime(monkeypatch, config=config, message=message)
    custom_channel.send.assert_awaited_once()
    sent_text = custom_channel.send.await_args.args[0]
    assert sent_text == "GG <@222>, you hit Level 2 in The 420 Lobby!"
    channel.send.assert_not_awaited()


def test_runtime_announce_dm(monkeypatch):
    message, member, channel = _fake_message(channel_id=10)
    config = {svc.SETTINGS_KEY: {"enabled": True, "rewards": {}, "announce_mode": "dm"}}
    _run_runtime(monkeypatch, config=config, message=message)
    member.send.assert_awaited_once()
    channel.send.assert_not_awaited()


def test_runtime_announce_off_sends_nothing(monkeypatch):
    message, member, channel = _fake_message(channel_id=10)
    config = {svc.SETTINGS_KEY: {"enabled": True, "rewards": {}, "announce_mode": "off"}}
    _run_runtime(monkeypatch, config=config, message=message)
    member.send.assert_not_awaited()
    channel.send.assert_not_awaited()


def test_render_announce_message_default_and_custom():
    plain = svc.LevelingSettings()
    assert svc.render_announce_message(plain, user_mention="<@1>", level=3, server_name="Srv") == "🎉 <@1> reached **Level 3**!"
    custom = svc.LevelingSettings(announce_message="{user} → {level} @ {server}")
    assert svc.render_announce_message(custom, user_mention="<@1>", level=3, server_name="Srv") == "<@1> → 3 @ Srv"
