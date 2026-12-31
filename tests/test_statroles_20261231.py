"""Statroles (remainders R2, 2026-12-31): automatic roles by level.

Rules live in the existing ``leveling_settings_v1`` payload (the
``statroles`` list — the same one source of truth as level reward
roles) and are applied by the ONE existing ``sync_reward_roles``
path. No new tracking: level is the stat ``dank_member_levels``
already stores.

Route tests follow the PR #1019 pattern: invoke the REAL route ->
opener chain (never mock the opener), stubbing only the data layer.
"""
from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stoney_verify import leveling_service as svc
from stoney_verify.leveling_runtime import role_grant_blocker, sync_reward_roles
from stoney_verify.commands_ext import public_leveling as lpanel
from stoney_verify.commands_ext import public_command_surface_v2 as surface

GUILD_ID = 1514374173517152418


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


class FakeMember:
    def __init__(self, guild, user_id=42, roles=()):
        self.guild = guild
        self.id = int(user_id)
        self.roles = list(roles)
        self.added = []
        self.removed = []

    async def add_roles(self, role, *, reason=None):
        self.added.append(int(role.id))
        if int(role.id) not in [int(r.id) for r in self.roles]:
            self.roles.append(role)

    async def remove_roles(self, role, *, reason=None):
        self.removed.append(int(role.id))
        self.roles = [r for r in self.roles if int(r.id) != int(role.id)]


def _guild(roles=(), *, top_position=100):
    role_map = {int(r.id): r for r in roles}
    guild = SimpleNamespace(
        id=GUILD_ID, name="The 420 Lobby",
        me=SimpleNamespace(top_role=FakeRole(999999, "BotTop", position=top_position)),
    )
    guild.get_role = lambda role_id: role_map.get(int(role_id))
    return guild


def _settings(**kwargs):
    kwargs.setdefault("enabled", True)
    return svc.LevelingSettings(**kwargs)


def _rule(level, role_id):
    return svc.StatroleRule(level=level, role_id=role_id)


# ---------------------------------------------------------------------------
# Storage: one payload, round-trip, cap, dedupe
# ---------------------------------------------------------------------------

def test_statroles_default_empty_for_old_payloads():
    settings = svc.parse_settings({"enabled": True, "rewards": {"5": 500}})
    assert settings.statroles == ()
    assert svc.settings_payload(settings)["statroles"] == []


def test_statroles_payload_roundtrip():
    settings = _settings(statroles=(_rule(10, 1000), _rule(5, 500), _rule(10, 2000)))
    payload = svc.settings_payload(settings)
    assert payload["statroles"] == [
        {"level": 5, "role_id": 500},
        {"level": 10, "role_id": 1000},
        {"level": 10, "role_id": 2000},
    ]
    assert svc.parse_settings(payload) == settings


def test_statroles_parse_dedupes_caps_and_drops_bad_rows():
    rows = [{"level": 10, "role_id": 1000}, {"level": 10, "role_id": 1000},
            {"level": 1, "role_id": 5}, {"level": "x", "role_id": 5},
            {"level": 10, "role_id": 0}]
    rows += [{"level": 50, "role_id": 5000 + i} for i in range(60)]
    settings = svc.parse_settings({"statroles": rows})
    assert len(settings.statroles) == svc.MAX_STATROLES_PER_GUILD == 50
    assert settings.statroles[0] == _rule(10, 1000)


def test_add_statrole_rule_cap_duplicate_invalid():
    rules = ()
    rules, error = svc.add_statrole_rule(rules, level=10, role_id=1000)
    assert error == "" and rules == (_rule(10, 1000),)
    rules, error = svc.add_statrole_rule(rules, level=10, role_id=1000)
    assert error == "duplicate"
    rules, error = svc.add_statrole_rule(rules, level=1, role_id=1000)
    assert error == "invalid"
    full = tuple(_rule(50, 5000 + i) for i in range(svc.MAX_STATROLES_PER_GUILD))
    out, error = svc.add_statrole_rule(full, level=10, role_id=1000)
    assert error == "cap" and out == full


def test_remove_statrole_rule():
    rules = (_rule(10, 1000), _rule(5, 500))
    out, removed = svc.remove_statrole_rule(rules, level=10, role_id=1000)
    assert removed and out == (_rule(5, 500),)
    out, removed = svc.remove_statrole_rule(rules, level=99, role_id=1)
    assert not removed and out == (_rule(5, 500), _rule(10, 1000))  # stored sorted


# ---------------------------------------------------------------------------
# Sync maths + the single runtime sync path
# ---------------------------------------------------------------------------

def test_statrole_roles_for_level_stack_and_replace():
    rules = (_rule(5, 500), _rule(10, 1000), _rule(10, 2000), _rule(20, 3000))
    assert svc.statrole_roles_for_level(12, rules, "stack") == {500, 1000, 2000}
    assert svc.statrole_roles_for_level(12, rules, "replace") == {1000, 2000}
    assert svc.statrole_roles_for_level(4, rules, "stack") == set()


def test_reward_role_changes_include_statroles():
    settings = _settings(statroles=(_rule(10, 1000),), remove_rewards_on_drop=True)
    add, remove = svc.reward_role_changes([], 10, settings)
    assert add == {1000} and remove == set()  # crossing up to the threshold
    add, remove = svc.reward_role_changes([1000], 9, settings)
    assert add == set() and remove == {1000}  # dropped below: taken back


def test_sync_grants_on_crossing_up_and_never_twice():
    async def run():
        role = FakeRole(1000, "Veteran")
        guild = _guild([role])
        member = FakeMember(guild)
        settings = _settings(statroles=(_rule(10, 1000),))
        granted, removed = await sync_reward_roles(member, settings, 10)
        assert granted == ["Veteran"] and member.added == [1000]
        # Second sync at the same level: already held, no double grant.
        granted, removed = await sync_reward_roles(member, settings, 10)
        assert granted == [] and member.added == [1000]
    asyncio.run(run())


def test_sync_no_double_grant_when_role_is_both_reward_and_statrole():
    async def run():
        role = FakeRole(1000, "Veteran")
        guild = _guild([role])
        member = FakeMember(guild)
        settings = _settings(rewards={10: 1000}, statroles=(_rule(10, 1000),))
        granted, _ = await sync_reward_roles(member, settings, 10)
        assert granted == ["Veteran"] and member.added == [1000]
    asyncio.run(run())


def test_sync_removes_on_drop_below_only_when_drop_removal_applies():
    async def run():
        role = FakeRole(1000, "Veteran")
        guild = _guild([role])
        member = FakeMember(guild, roles=[role])
        keeping = _settings(statroles=(_rule(10, 1000),))  # stack, drop off
        granted, removed = await sync_reward_roles(member, keeping, 5)
        assert removed == [] and member.removed == []
        taking = _settings(statroles=(_rule(10, 1000),), remove_rewards_on_drop=True)
        granted, removed = await sync_reward_roles(member, taking, 5)
        assert removed == ["Veteran"] and member.removed == [1000]
    asyncio.run(run())


def test_sync_replace_mode_takes_back_lower_statrole():
    async def run():
        low, high = FakeRole(500, "Low"), FakeRole(1000, "High")
        guild = _guild([low, high])
        member = FakeMember(guild, roles=[low, high])
        settings = _settings(statroles=(_rule(5, 500), _rule(10, 1000)), reward_mode="replace")
        granted, removed = await sync_reward_roles(member, settings, 12)
        assert removed == ["Low"] and member.removed == [500]
    asyncio.run(run())


def test_sync_skips_hierarchy_and_managed_roles():
    async def run():
        high = FakeRole(1000, "TooHigh", position=100)  # AT the bot's top role
        managed = FakeRole(2000, "Managed", managed=True, position=1)
        guild = _guild([high, managed], top_position=100)
        member = FakeMember(guild)
        settings = _settings(statroles=(_rule(10, 1000), _rule(10, 2000)))
        granted, removed = await sync_reward_roles(member, settings, 10)
        assert granted == [] and member.added == []
        assert role_grant_blocker(guild, high) is not None
        assert role_grant_blocker(guild, managed) is not None
    asyncio.run(run())


def test_sync_deleted_role_is_inert():
    async def run():
        guild = _guild([])  # role 1000 does not exist in the guild
        member = FakeMember(guild)
        settings = _settings(statroles=(_rule(10, 1000),))
        granted, removed = await sync_reward_roles(member, settings, 10)
        assert granted == [] and removed == [] and member.added == []
        assert role_grant_blocker(guild, None) == "that role no longer exists"
    asyncio.run(run())


# ---------------------------------------------------------------------------
# Panel: real route -> opener chain (openers never mocked)
# ---------------------------------------------------------------------------

def _fake_interaction(*, roles=(), config=None):
    guild = SimpleNamespace(
        id=GUILD_ID, name="The 420 Lobby", owner_id=999,
        get_role=lambda role_id: {int(r.id): r for r in roles}.get(int(role_id)),
        get_channel=lambda _channel_id: None,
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


def test_statroles_opener_is_a_plain_coroutine():
    assert inspect.iscoroutinefunction(lpanel.open_statroles_panel)


def test_real_route_levels_then_statroles_button_opens_panel():
    async def run():
        interaction = _fake_interaction()
        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}, "statroles": [
            {"level": 10, "role_id": 4242},
        ]}}
        with patch.object(lpanel, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._route_feature(interaction, "levels")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        view = payload.get("view")
        assert isinstance(view, lpanel.LevelingPanelView)
        assert len(view.children) <= 9
        button = next(c for c in view.children if getattr(c, "label", None) == "Statroles")
        # Press it for real: the button callback runs the real opener.
        press = _fake_interaction()
        with patch.object(lpanel, "get_guild_config", new=AsyncMock(return_value=config)):
            await button.callback(press)
        press.response.send_message.assert_awaited_once()
        panel_payload = press.response.send_message.await_args.kwargs
        assert isinstance(panel_payload.get("view"), lpanel.StatrolesPanelView)
        assert len(panel_payload["view"].children) <= 9
        embed = panel_payload.get("embed")
        assert embed is not None
        text = " ".join(
            [str(embed.description or "")]
            + [f"{f.name} {f.value}" for f in embed.fields]
        )
        assert "deleted role" in text  # rule listed, inert, panel explains why
        assert "50" in text  # the cap is stated in the panel
    asyncio.run(run())


def test_statroles_add_flow_saves_rule_and_refuses_hierarchy():
    async def run():
        role = FakeRole(1000, "Veteran", position=1)
        store, fake_get, fake_upsert = _config_store({"leveling_settings_v1": {"enabled": True}})
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            # Open the statroles panel, press Add a Rule.
            opener = _fake_interaction(roles=[role])
            await lpanel.open_statroles_panel(opener)
            view = opener.response.send_message.await_args.kwargs["view"]
            add = next(c for c in view.children if getattr(c, "label", None) == "Add a Rule")
            press = _fake_interaction(roles=[role])
            await add.callback(press)
            pick_view = press.response.send_message.await_args.kwargs["view"]
            select = next(c for c in pick_view.children if isinstance(c, discord.ui.RoleSelect))
            modal_press = _fake_interaction(roles=[role])
            # Invoke the select's real underlying callback with a picked role.
            await select.callback.callback(pick_view, modal_press, SimpleNamespace(values=[role]))
            modal = modal_press.response.send_modal.await_args.args[0]
            assert isinstance(modal, lpanel._StatroleThresholdModal)
            modal.level_input._value = "10"
            submit = _fake_interaction(roles=[role])
            await modal.on_submit(submit)
            text = submit.response.send_message.await_args.kwargs.get("content") or ""
            assert "Statrole saved" in text
            saved = svc.settings_from_config(store["config"])
            assert saved.statroles == (_rule(10, 1000),)
            # Hierarchy: a role AT the bot's top role is refused plainly.
            high = FakeRole(2000, "TooHigh", position=100)
            modal2 = lpanel._StatroleThresholdModal(role_id=2000, role_label=high.mention)
            modal2.level_input._value = "10"
            submit2 = _fake_interaction(roles=[high])
            submit2.guild.me = SimpleNamespace(top_role=FakeRole(999999, "BotTop", position=100))
            await modal2.on_submit(submit2)
            text2 = submit2.response.send_message.await_args.kwargs.get("content") or ""
            assert "not saved" in text2 and "top role" in text2
            assert svc.settings_from_config(store["config"]).statroles == (_rule(10, 1000),)
    asyncio.run(run())


def test_statroles_panel_cap_refusal():
    async def run():
        config = {"leveling_settings_v1": {"enabled": True, "statroles": [
            {"level": 50, "role_id": 5000 + i} for i in range(50)
        ]}}
        interaction = _fake_interaction()
        with patch.object(lpanel, "get_guild_config", new=AsyncMock(return_value=config)):
            await lpanel.open_statroles_panel(interaction)
        view = interaction.response.send_message.await_args.kwargs["view"]
        add = next(c for c in view.children if getattr(c, "label", None) == "Add a Rule")
        press = _fake_interaction()
        with patch.object(lpanel, "get_guild_config", new=AsyncMock(return_value=config)):
            await add.callback(press)
        text = press.response.send_message.await_args.kwargs.get("content") or ""
        assert "maximum of 50" in text
    asyncio.run(run())


def test_statroles_remove_flow():
    async def run():
        role = FakeRole(1000, "Veteran")
        store, fake_get, fake_upsert = _config_store(
            {"leveling_settings_v1": {"enabled": True, "statroles": [{"level": 10, "role_id": 1000}]}}
        )
        with patch.object(lpanel, "get_guild_config", new=fake_get), \
                patch.object(lpanel, "upsert_guild_config", new=fake_upsert):
            opener = _fake_interaction(roles=[role])
            await lpanel.open_statroles_panel(opener)
            view = opener.response.send_message.await_args.kwargs["view"]
            remove = next(c for c in view.children if getattr(c, "label", None) == "Remove a Rule")
            press = _fake_interaction(roles=[role])
            await remove.callback(press)
            picker = press.response.send_message.await_args.kwargs["view"]
            # Drive the house picker's real pick handling with the rule value.
            picked = _fake_interaction(roles=[role])
            await picker.handle_pick(picked, "10|1000")
            text = picked.response.send_message.await_args.kwargs.get("content") or ""
            assert "Statrole removed" in text
            assert svc.settings_from_config(store["config"]).statroles == ()
    asyncio.run(run())
