"""Remainders R3 (2026-12-31): join-gate enforcement on risk score.

Covers the settings model (mode/threshold in guild config under
``join_gate_v1``), the pure decide() matrix, score extraction
fallbacks, the runtime (flag/kick/ban against fakes, Discord failure
never claimed, owner/bot/off skips, storage failure quiet), and the
real Protection Center route -> opener chain rendering the raid
section with the join-gate fields and both controls (opener never
mocked, #1019 pattern).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from stoney_verify import join_gate_runtime as runtime
from stoney_verify.services import join_gate_service as svc

GID = 1514374173517152418


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Settings model
# ---------------------------------------------------------------------------

def test_settings_defaults_are_off():
    s = svc.JoinGateSettings()
    assert s.mode == "off"
    assert s.threshold == 70
    assert svc.settings_from_config({}) == s
    assert svc.settings_from_config(None) == s
    assert svc.settings_from_config({"other_key": {}}) == s


def test_settings_parse_modes_and_bounds():
    assert svc.parse_settings({"mode": "BAN", "threshold": 85}).mode == "ban"
    assert svc.parse_settings({"mode": "bogus"}).mode == "off"
    assert svc.parse_settings({"mode": "kick", "threshold": 0}).threshold == 1
    assert svc.parse_settings({"mode": "kick", "threshold": 999}).threshold == 100
    assert svc.parse_settings({"mode": "kick", "threshold": "junk"}).threshold == 70
    assert svc.parse_settings("not-a-mapping") == svc.JoinGateSettings()
    s = svc.JoinGateSettings(mode="flag", threshold=42)
    assert svc.parse_settings(svc.settings_payload(s)) == s
    assert svc.settings_from_config({svc.SETTINGS_KEY: {"mode": "kick", "threshold": 90}}).threshold == 90


# ---------------------------------------------------------------------------
# decide() matrix + score extraction
# ---------------------------------------------------------------------------

def test_decide_matrix():
    off = svc.JoinGateSettings(mode="off", threshold=70)
    assert svc.decide(100, off) is None
    for mode in ("flag", "kick", "ban"):
        s = svc.JoinGateSettings(mode=mode, threshold=70)
        assert svc.decide(69, s) is None
        assert svc.decide(70, s) == mode  # at threshold acts
        assert svc.decide(100, s) == mode
        assert svc.decide(0, s) is None
    assert svc.decide("junk", svc.JoinGateSettings(mode="kick", threshold=1)) is None
    assert svc.decide(None, svc.JoinGateSettings(mode="kick", threshold=1)) is None


def test_extract_score_fallbacks():
    assert svc.extract_score({"risk_score": 88, "score": 10}) == 88
    assert svc.extract_score({"score": 55}) == 55
    assert svc.extract_score({"risk_score": None, "score": 33}) == 33
    assert svc.extract_score({"risk_score": "junk", "score": 21}) == 21
    assert svc.extract_score({"risk_score": 250}) == 100
    assert svc.extract_score({"risk_score": -5}) == 0
    assert svc.extract_score({}) == 0
    assert svc.extract_score(None) == 0
    assert svc.extract_score({"risk_score": 72.9}) == 72


# ---------------------------------------------------------------------------
# Runtime with fakes
# ---------------------------------------------------------------------------

def _member(*, bot=False, user_id=42, owner_id=999):
    guild = SimpleNamespace(id=GID, owner_id=owner_id)
    return SimpleNamespace(
        id=user_id, bot=bot, guild=guild,
        kick=AsyncMock(), ban=AsyncMock(),
    )


@pytest.fixture()
def gate_env(monkeypatch):
    posts: list = []

    async def fake_post(guild, embed, view=None):
        posts.append(embed)
        return SimpleNamespace(id=1)

    monkeypatch.setattr(runtime, "_post_modlog", fake_post)
    return posts


def _set_config(monkeypatch, cfg):
    async def fake_config(guild_id):
        return cfg

    monkeypatch.setattr(runtime, "get_guild_config", fake_config)


def test_flag_posts_modlog_and_leaves_member(gate_env, monkeypatch):
    posts = gate_env
    _set_config(monkeypatch, {svc.SETTINGS_KEY: {"mode": "flag", "threshold": 70}})
    member = _member()
    message, gone = _run(runtime.enforce_join_gate(
        member, {"risk_score": 91, "reasons": ["New account", "Default avatar", "x", "y"]},
    ))
    assert (message, gone) == ("", False)
    member.kick.assert_not_called()
    member.ban.assert_not_called()
    assert len(posts) == 1
    assert posts[0].title == "🚩 Join gate flag"
    text = " ".join(str(f.value) for f in posts[0].fields)
    assert "91" in text and "70" in text and "New account" in text


def test_kick_and_ban_act_and_report(gate_env, monkeypatch):
    posts = gate_env
    _set_config(monkeypatch, {svc.SETTINGS_KEY: {"mode": "kick", "threshold": 70}})
    member = _member()
    message, gone = _run(runtime.enforce_join_gate(member, {"score": 70}))
    assert gone is True and "Join gate kick" in message
    member.kick.assert_awaited_once()
    assert "70" in member.kick.await_args.kwargs["reason"]
    member.ban.assert_not_called()
    assert posts[0].title == "🚪 Join gate kick"

    posts.clear()
    _set_config(monkeypatch, {svc.SETTINGS_KEY: {"mode": "ban", "threshold": 50}})
    member2 = _member(user_id=43)
    message, gone = _run(runtime.enforce_join_gate(member2, {"risk_score": 80}))
    assert gone is True and "Join gate ban" in message
    member2.ban.assert_awaited_once()
    member2.kick.assert_not_called()
    assert posts[0].title == "🔨 Join gate ban"


def test_discord_failure_is_never_claimed(gate_env, monkeypatch):
    posts = gate_env
    _set_config(monkeypatch, {svc.SETTINGS_KEY: {"mode": "kick", "threshold": 70}})
    member = _member()
    member.kick = AsyncMock(side_effect=RuntimeError("forbidden"))
    message, gone = _run(runtime.enforce_join_gate(member, {"risk_score": 99}))
    assert (message, gone) == ("", False)
    assert posts == []


def test_skips_owner_bot_off_and_below_threshold(gate_env, monkeypatch):
    posts = gate_env
    _set_config(monkeypatch, {svc.SETTINGS_KEY: {"mode": "ban", "threshold": 10}})
    owner = _member(user_id=999, owner_id=999)
    assert _run(runtime.enforce_join_gate(owner, {"risk_score": 100})) == ("", False)
    owner.ban.assert_not_called()
    bot = _member(bot=True, user_id=7)
    assert _run(runtime.enforce_join_gate(bot, {"risk_score": 100})) == ("", False)
    bot.ban.assert_not_called()

    _set_config(monkeypatch, {svc.SETTINGS_KEY: {"mode": "off", "threshold": 1}})
    member = _member()
    assert _run(runtime.enforce_join_gate(member, {"risk_score": 100})) == ("", False)
    member.ban.assert_not_called()

    _set_config(monkeypatch, {svc.SETTINGS_KEY: {"mode": "kick", "threshold": 90}})
    assert _run(runtime.enforce_join_gate(member, {"risk_score": 89})) == ("", False)
    member.kick.assert_not_called()
    assert posts == []


def test_storage_failure_is_quiet(gate_env, monkeypatch):
    posts = gate_env

    async def broken_config(guild_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(runtime, "get_guild_config", broken_config)
    member = _member()
    assert _run(runtime.enforce_join_gate(member, {"risk_score": 100})) == ("", False)
    member.kick.assert_not_called()
    member.ban.assert_not_called()
    assert posts == []


# ---------------------------------------------------------------------------
# Protection Center: real route -> opener chain (opener never mocked)
# ---------------------------------------------------------------------------

def _panel_interaction():
    guild = SimpleNamespace(
        id=GID, name="The 420 Lobby", owner_id=999, me=None,
        get_role=lambda _r: None, get_channel=lambda _c: None, get_member=lambda _u: None,
    )
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=123456789),
        channel=None,
        data={"custom_id": "dank_protection:join_gate"},
        response=SimpleNamespace(
            is_done=lambda: False,
            defer=AsyncMock(),
            send_message=AsyncMock(),
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_protection_route_renders_raid_section_with_join_gate():
    from stoney_verify.commands_ext import public_command_surface_v2 as surface
    from stoney_verify.commands_ext import public_protection_center as pc
    from stoney_verify.commands_ext import public_setup_group as setup_group

    async def run():
        interaction = _panel_interaction()
        cfg = {svc.SETTINGS_KEY: {"mode": "kick", "threshold": 85}}
        with patch.object(pc, "get_guild_config", new=AsyncMock(return_value=cfg)), \
                patch.object(pc, "_load_spam_settings", new=AsyncMock(return_value=({"enabled": False}, "test"))), \
                patch.object(pc, "refresh_security_stats_display", new=AsyncMock()), \
                patch.object(setup_group, "_require_setup_permission", new=AsyncMock(return_value=True)):
            await surface._route_feature(interaction, "protection")
        # The final panel edit carries the raid-section embed + view.
        calls = interaction.edit_original_response.await_args_list
        final = [c for c in calls if c.kwargs.get("view") is not None]
        assert final, "route never rendered a panel view"
        embed = final[-1].kwargs["embed"]
        view = final[-1].kwargs["view"]
        field_names = [f.name for f in embed.fields]
        assert "Join gate — acting on the risk score" in field_names
        gate_field = next(f for f in embed.fields if f.name.startswith("Join gate"))
        assert "Kick" in gate_field.value and "85" in gate_field.value
        assert "Off = nothing changes" in gate_field.value
        ids = [str(getattr(c, "custom_id", "") or "") for c in view.children]
        assert "dank_protection:join_gate" in ids
        assert "dank_protection:join_gate_score" in ids
        labels = {str(getattr(c, "custom_id", "")): str(getattr(c, "label", "")) for c in view.children}
        assert labels["dank_protection:join_gate"] == "Join Gate: KICK"
        assert labels["dank_protection:join_gate_score"] == "Join Gate Score: 85"
        assert len(view.children) <= 10

    asyncio.run(run())


def test_protection_center_raid_view_defaults_show_gate_off():
    from stoney_verify.commands_ext import public_protection_center as pc

    view = pc.ProtectionCenterView(author_id=1, cfg={}, spam={}, section="raid")
    labels = {str(getattr(c, "custom_id", "")): str(getattr(c, "label", "")) for c in view.children}
    assert labels["dank_protection:join_gate"] == "Join Gate: OFF"
    assert labels["dank_protection:join_gate_score"] == "Join Gate Score: 70"
    embed = pc._protection_embed(SimpleNamespace(id=GID), {}, {}, "test", section="raid")
    gate_field = next(f for f in embed.fields if f.name.startswith("Join gate"))
    assert "Off" in gate_field.value
