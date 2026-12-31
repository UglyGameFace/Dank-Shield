"""Regression tests for the 2026-12-31 leveling panel trap.

The owner's live report (The 420 Lobby, Levels -> Voice XP & Reward
Roles): he pressed "Reward Roles: Stack / Replace" and "Take Rewards
Back on Level Drop" to test them; one press answered "Dank Shield
didn't respond in time", the confirmations arrived as separate
stacked ephemeral messages below the panel, and he could not undo
the changes or navigate the menu.

Root causes in stoney_verify/commands_ext/public_leveling.py:

1. TIMEOUT — no handler in the family acknowledged the press before
   doing its data-layer work, and a save is up to three sequential
   database round-trips (load -> upsert -> verify re-read, with the
   upsert clearing the config cache so the re-read always hits the
   database). Any database latency over Discord's ~3s initial-response
   window killed the press.
2. STRANDED NAVIGATION — every press answered with a NEW ephemeral
   message (``_reply``), the panel above it kept showing the old
   values, no panel in the family had a Back button, and
   ``_OwnedView`` silently stopped after ``timeout=300`` seconds.

The fix, following the house patterns (profile panel's deferred
message update + in-place replacement; cheers' defer-before-work;
persistent views with stable custom_ids re-registered on ready):

- every slow press is acknowledged FIRST (a deferred message
  update), then the work runs, then the SAME message is re-rendered
  with the panel's current values and the confirmation as a notice
  line inside it;
- every settings sub-panel has a Back button that returns to its
  parent panel on the same message;
- the family views are persistent (``timeout=None``) with stable
  ``dank:leveling:`` custom_ids, and template instances are
  re-registered with the bot on ready so a press on a panel sent
  before a restart still lands.

These tests use a RICH fake interaction (defer / edit_message /
edit_original_response all present) plus a deliberately slow data
layer, and assert the acknowledgement lands before the first
data-layer call. A dumb-fake test pins the graceful fallback: when a
press cannot be edited in place, the legacy fresh-reply flow still
answers and still saves.
"""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stoney_verify import leveling_service as svc
from stoney_verify.commands_ext import public_leveling as lpanel
from stoney_verify.commands_ext import public_command_surface_v2 as surface

GUILD_ID = 1514374173517152418
OWNER_ID = 123456789


# ---------------------------------------------------------------------------
# Rich fakes: a full interaction surface + a slow in-memory config store
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.done = False
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.modals: list = []

    def is_done(self) -> bool:
        return self.done

    async def defer(self, **kwargs) -> None:
        self.events.append("ack")
        self.done = True

    async def edit_message(self, **kwargs) -> None:
        self.events.append("edit_message")
        self.edited.append(kwargs)
        self.done = True

    async def send_message(self, **kwargs) -> None:
        self.events.append("send_message")
        self.sent.append(kwargs)
        self.done = True

    async def send_modal(self, modal) -> None:
        self.events.append("send_modal")
        self.modals.append(modal)
        self.done = True


def _rich_interaction(events: list[str], *, manager: bool = True) -> SimpleNamespace:
    guild = SimpleNamespace(
        id=GUILD_ID,
        name="The 420 Lobby",
        owner_id=999,
        get_role=lambda _role_id: None,
        get_channel=lambda _channel_id: None,
        get_member=lambda _user_id: None,
    )
    interaction = SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=OWNER_ID),
        permissions=SimpleNamespace(manage_guild=manager, administrator=False),
        message=SimpleNamespace(id=555),
    )
    interaction.response = FakeResponse(events)
    edited_original: list[dict] = []

    async def _edit_original(**kwargs) -> None:
        events.append("edit_original")
        edited_original.append(kwargs)

    interaction.edit_original_response = _edit_original
    interaction.edited_original = edited_original
    followup_sent: list[dict] = []

    async def _followup_send(**kwargs) -> None:
        events.append("followup")
        followup_sent.append(kwargs)

    interaction.followup = SimpleNamespace(send=_followup_send)
    interaction.followup_sent = followup_sent
    return interaction


def _slow_store(events: list[str], config: dict):
    """In-memory guild-config store whose reads/writes are slow and logged."""
    store = {"config": copy.deepcopy(config)}

    async def fake_get(_guild_id):
        events.append("load")
        await asyncio.sleep(0.05)
        return copy.deepcopy(store["config"])

    async def fake_upsert(_guild_id, payload):
        events.append("save")
        await asyncio.sleep(0.05)
        store["config"] = {**store["config"], **copy.deepcopy(payload)}

    return store, fake_get, fake_upsert


def _button(view, label):
    return next(c for c in view.children if getattr(c, "label", None) == label)


def _last_edit(interaction) -> dict:
    assert interaction.edited_original, "expected the press to re-render its own message"
    return interaction.edited_original[-1]


BASE_CONFIG = {"leveling_settings_v1": {"enabled": True, "rewards": {}}}


# ---------------------------------------------------------------------------
# The headline defect: Voice XP & Reward Roles toggles
# ---------------------------------------------------------------------------

def test_voice_mode_toggle_acks_first_rerenders_same_message_and_flips_back():
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            view = lpanel.VoiceRewardsView(owner_id=OWNER_ID)
            press = _rich_interaction(events)
            await _button(view, "Reward Roles: Stack / Replace").callback(press)
            # Acknowledged BEFORE any data-layer work, despite the slow store.
            assert events[0] == "ack"
            assert events.index("ack") < events.index("load")
            assert events.index("ack") < events.index("save")
            # The SAME message was re-rendered — no new stacked message.
            assert press.response.sent == [] and press.followup_sent == []
            payload = _last_edit(press)
            assert isinstance(payload.get("view"), lpanel.VoiceRewardsView)
            content = payload.get("content") or ""
            assert "Replace" in content  # panel now shows the flipped value
            assert "Reward roles now use **Replace**" in content  # confirmation rides inside
            assert svc.settings_from_config(store["config"]).reward_mode == "replace"
            # Press again on the re-rendered panel: flips straight back.
            events.clear()
            press2 = _rich_interaction(events)
            await _button(payload["view"], "Reward Roles: Stack / Replace").callback(press2)
            assert events[0] == "ack"
            payload2 = _last_edit(press2)
            assert "Stack" in (payload2.get("content") or "")
            assert svc.settings_from_config(store["config"]).reward_mode == "stack"
    asyncio.run(run())


def test_voice_drop_toggle_round_trip():
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            view = lpanel.VoiceRewardsView(owner_id=OWNER_ID)
            press = _rich_interaction(events)
            await _button(view, "Take Rewards Back on Level Drop: On / Off").callback(press)
            assert events[0] == "ack"
            payload = _last_edit(press)
            content = payload.get("content") or ""
            assert "taken back" in content and "On" in content
            assert svc.settings_from_config(store["config"]).remove_rewards_on_drop is True
            press2 = _rich_interaction(events)
            await _button(payload["view"], "Take Rewards Back on Level Drop: On / Off").callback(press2)
            payload2 = _last_edit(press2)
            assert "kept" in (payload2.get("content") or "")
            assert svc.settings_from_config(store["config"]).remove_rewards_on_drop is False
    asyncio.run(run())


def test_voice_panel_back_button_returns_to_rules_then_main():
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            press = _rich_interaction(events)
            await _button(lpanel.VoiceRewardsView(owner_id=OWNER_ID), "Back").callback(press)
            payload = _last_edit(press)
            assert isinstance(payload.get("view"), lpanel.LevelingRulesView)
            press2 = _rich_interaction(events)
            await _button(payload["view"], "Back").callback(press2)
            payload2 = _last_edit(press2)
            assert isinstance(payload2.get("view"), lpanel.LevelingPanelView)
            assert payload2.get("embed") is not None
    asyncio.run(run())


def test_real_route_to_voice_toggle_round_trip():
    """The owner's exact path: /dank levels -> XP Rules -> Voice XP &
    Reward Roles -> toggle, all real route -> opener -> press chain."""
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            opener = _rich_interaction(events)
            await surface._route_feature(opener, "levels")
            main_view = opener.response.sent[-1]["view"]
            assert isinstance(main_view, lpanel.LevelingPanelView)
            press = _rich_interaction(events)
            await _button(main_view, "XP Rules").callback(press)
            rules_view = _last_edit(press)["view"]
            assert isinstance(rules_view, lpanel.LevelingRulesView)
            press2 = _rich_interaction(events)
            await _button(rules_view, "Voice XP & Rewards").callback(press2)
            voice_view = _last_edit(press2)["view"]
            assert isinstance(voice_view, lpanel.VoiceRewardsView)
            events.clear()
            press3 = _rich_interaction(events)
            await _button(voice_view, "Reward Roles: Stack / Replace").callback(press3)
            assert events[0] == "ack"
            assert "Replace" in (_last_edit(press3).get("content") or "")
            assert svc.settings_from_config(store["config"]).reward_mode == "replace"
    asyncio.run(run())


# ---------------------------------------------------------------------------
# Sibling panels: same treatment
# ---------------------------------------------------------------------------

def test_main_panel_on_off_toggle_rerenders_in_place():
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            press = _rich_interaction(events)
            await _button(lpanel.LevelingPanelView(owner_id=OWNER_ID), "Turn On / Off").callback(press)
            assert events[0] == "ack"
            payload = _last_edit(press)
            assert isinstance(payload.get("view"), lpanel.LevelingPanelView)
            embed = payload.get("embed")
            assert embed is not None
            fields = {f.name: str(f.value) for f in embed.fields}
            assert "Off" in fields.get("Leveling is", "")
            assert "off" in (payload.get("content") or "")
            assert svc.settings_from_config(store["config"]).enabled is False
    asyncio.run(run())


def test_announce_mode_press_acks_first_and_rerenders_announce_panel():
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            press = _rich_interaction(events)
            await _button(lpanel.AnnounceView(owner_id=OWNER_ID), "DM the Member").callback(press)
            assert events[0] == "ack"
            payload = _last_edit(press)
            assert isinstance(payload.get("view"), lpanel.AnnounceView)
            assert svc.settings_from_config(store["config"]).announce_mode == "dm"
    asyncio.run(run())


def test_voice_rate_modal_submit_acks_before_save_and_lands_on_voice_panel():
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            modal = lpanel._VoiceRateModal()
            modal.rate_input._value = "9"
            press = _rich_interaction(events)
            await modal.on_submit(press)
            assert events[0] == "ack"
            assert events.index("ack") < events.index("save")
            payload = _last_edit(press)
            assert isinstance(payload.get("view"), lpanel.VoiceRewardsView)
            assert "9 XP per minute" in (payload.get("content") or "")
            assert svc.settings_from_config(store["config"]).voice_xp_per_minute == 9
    asyncio.run(run())


def test_statroles_refresh_rerenders_in_place():
    async def run():
        events: list[str] = []
        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}, "statroles": [{"level": 10, "role_id": 4242}]}}
        store, fake_get, fake_upsert = _slow_store(events, config)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            press = _rich_interaction(events)
            await _button(lpanel.StatrolesPanelView(owner_id=OWNER_ID), "Refresh").callback(press)
            payload = _last_edit(press)
            assert isinstance(payload.get("view"), lpanel.StatrolesPanelView)
            assert payload.get("embed") is not None
    asyncio.run(run())


# ---------------------------------------------------------------------------
# Persistence: views never silently die, ids are stable, templates
# are re-registered on ready
# ---------------------------------------------------------------------------

def _family_views():
    return [
        lpanel.LevelingPanelView(owner_id=OWNER_ID),
        lpanel.LevelingRulesView(owner_id=OWNER_ID),
        lpanel.NoXpChannelsView(owner_id=OWNER_ID, current_ids=frozenset()),
        lpanel.NoXpRolesView(owner_id=OWNER_ID, current_ids=frozenset()),
        lpanel.MultipliersView(owner_id=OWNER_ID),
        lpanel._MultiplierRolePickView(owner_id=OWNER_ID),
        lpanel._MultiplierChannelPickView(owner_id=OWNER_ID),
        lpanel.DoubleXpView(owner_id=OWNER_ID),
        lpanel.AnnounceView(owner_id=OWNER_ID),
        lpanel._AnnounceChannelPickView(owner_id=OWNER_ID),
        lpanel.PerLevelAnnounceView(owner_id=OWNER_ID),
        lpanel.AnnouncePackView(owner_id=OWNER_ID),
        lpanel.VoiceRewardsView(owner_id=OWNER_ID),
        lpanel.AdminMemberPickView(owner_id=OWNER_ID),
        lpanel.MemberXpActionsView(owner_id=OWNER_ID, member_id=222, member_name="Member Two"),
        lpanel.ResetConfirmView(owner_id=OWNER_ID, member_id=222, member_name="Member Two"),
        lpanel.ServerResetFirstConfirmView(owner_id=OWNER_ID),
        lpanel.ServerResetFinalConfirmView(owner_id=OWNER_ID),
        lpanel.StatrolesPanelView(owner_id=OWNER_ID),
        lpanel._StatroleRolePickView(owner_id=OWNER_ID),
    ]


def test_family_views_never_time_out_and_carry_stable_custom_ids():
    for view in _family_views():
        assert view.timeout is None, type(view).__name__
        assert len(view.children) <= 9, type(view).__name__
        for child in view.children:
            custom_id = getattr(child, "custom_id", None)
            assert custom_id and str(custom_id).startswith("dank:leveling:"), (
                f"{type(view).__name__} child {getattr(child, 'label', child)} has no stable custom_id"
            )


def test_panel_view_templates_register_on_ready_and_only_once():
    async def run():
        added: list = []
        listeners: dict = {}
        bot = SimpleNamespace(
            add_view=lambda view, **kwargs: added.append(view),
            add_listener=lambda coro, name: listeners.setdefault(name, coro),
        )
        with patch.object(lpanel, "install_leveling_runtime", new=lambda _bot: None), \
                patch("stoney_verify.voice_activity_runtime.install_voice_activity_runtime", new=lambda _bot: None):
            lpanel.register_public_leveling(bot, SimpleNamespace())
            assert "on_ready" in listeners
            await listeners["on_ready"]()
            first_count = len(added)
            assert first_count >= 15
            names = {type(v).__name__ for v in added}
            for expected in ("LevelingPanelView", "LevelingRulesView", "VoiceRewardsView", "StatrolesPanelView"):
                assert expected in names
            # A reconnect refires on_ready: registration must not pile up.
            await listeners["on_ready"]()
            assert len(added) == first_count
    asyncio.run(run())


def test_template_view_still_answers_a_press_after_restart():
    """A press dispatched to the startup template (owner_id=0, the
    post-restart shape) still works: read-only panels open, and the
    settings mutations stay behind the manager check inside each
    handler."""
    async def run():
        events: list[str] = []
        store, fake_get, fake_upsert = _slow_store(events, BASE_CONFIG)
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            template = lpanel.VoiceRewardsView(owner_id=0)
            press = _rich_interaction(events, manager=True)
            await _button(template, "Reward Roles: Stack / Replace").callback(press)
            assert svc.settings_from_config(store["config"]).reward_mode == "replace"
            # A non-manager pressing the same template is refused and
            # nothing changes.
            press2 = _rich_interaction(events, manager=False)
            await _button(template, "Reward Roles: Stack / Replace").callback(press2)
            assert svc.settings_from_config(store["config"]).reward_mode == "replace"
    asyncio.run(run())


# ---------------------------------------------------------------------------
# Fallback: a press that cannot edit in place still answers + saves
# ---------------------------------------------------------------------------

def test_dumb_fake_press_still_saves_and_replies():
    async def run():
        store, fake_get, fake_upsert = _slow_store([], BASE_CONFIG)
        guild = SimpleNamespace(
            id=GUILD_ID, name="The 420 Lobby", owner_id=999,
            get_role=lambda _role_id: None, get_channel=lambda _channel_id: None,
            get_member=lambda _user_id: None,
        )
        press = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=OWNER_ID),
            permissions=SimpleNamespace(manage_guild=True, administrator=False),
            response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            await _button(lpanel.VoiceRewardsView(owner_id=OWNER_ID), "Reward Roles: Stack / Replace").callback(press)
        assert svc.settings_from_config(store["config"]).reward_mode == "replace"
        press.response.send_message.assert_awaited_once()
        assert "Replace" in (press.response.send_message.await_args.kwargs.get("content") or "")
    asyncio.run(run())
