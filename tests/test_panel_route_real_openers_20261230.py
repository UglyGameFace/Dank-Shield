"""Regression tests for the 2026-12-30 "/dank levels did not respond" bug.

Root cause (live logs, 2026-12-31 03:39 UTC): ``_route_feature`` imported
``panel_command`` from the leveling / social-alerts / analytics modules and
called it as a plain function — but the group decorator had already wrapped
it into a discord.py ``Command`` object, which is not callable:
``TypeError: 'Command' object is not callable`` before any response was
sent, so Discord showed "The application did not respond".

The discoverability tests that shipped with the routes patched
``panel_command`` with an AsyncMock, which masked the bug. These tests
deliberately do NOT patch the panel openers: they invoke the real route ->
real opener chain the way the /dank levels|alerts|analytics shortcuts do,
stubbing only the data layer, and assert an initial response is produced.
"""
from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord import app_commands

from stoney_verify.commands_ext import public_analytics, public_custom_commands, public_giveaways, public_leveling, public_reaction_roles, public_social_alerts, public_starboard, public_temp_voice, public_ticket_transcripts
from stoney_verify.commands_ext import public_command_surface_v2 as surface


def _fake_interaction() -> SimpleNamespace:
    guild = SimpleNamespace(
        id=1514374173517152418,
        name="The 420 Lobby",
        get_role=lambda _role_id: None,
        get_channel=lambda _channel_id: None,
        get_member=lambda _user_id: None,
    )
    response = SimpleNamespace(
        is_done=lambda: False,
        send_message=AsyncMock(),
    )
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=123456789),
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_panel_commands_are_commands_and_openers_are_plain_coroutines():
    for module, command, opener in (
        (public_leveling, public_leveling.panel_command, public_leveling.open_levels_panel),
        (public_social_alerts, public_social_alerts.panel_command, public_social_alerts.open_social_alerts_panel),
        (public_analytics, public_analytics.panel_command, public_analytics.open_analytics_panel),
        (public_starboard, public_starboard.panel_command, public_starboard.open_starboard_panel),
        (public_giveaways, public_giveaways.panel_command, public_giveaways.open_giveaways_panel),
    ):
        assert isinstance(command, app_commands.Command), module.__name__
        assert inspect.iscoroutinefunction(opener), module.__name__
        # The group command's callback is its own thin delegating function,
        # not the opener itself.
        assert inspect.iscoroutinefunction(command.callback), module.__name__
        assert command.callback is not opener, module.__name__


def test_levels_route_produces_initial_response_with_leveling_enabled():
    async def run():
        interaction = _fake_interaction()
        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}}}
        with patch.object(public_leveling, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._route_feature(interaction, "levels")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
    asyncio.run(run())


def test_social_alerts_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_social_alerts, "get_guild_config", new=AsyncMock(return_value={})), \
                patch.object(public_social_alerts, "list_follows", new=AsyncMock(return_value=[])):
            await surface._route_feature(interaction, "social_alerts")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
    asyncio.run(run())


def test_analytics_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_analytics, "rollup_recent", new=AsyncMock(return_value=None)), \
                patch.object(public_analytics, "fetch_window", new=AsyncMock(return_value=([], []))):
            await surface._route_feature(interaction, "analytics")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
    asyncio.run(run())


def test_starboard_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_starboard, "get_guild_config", new=AsyncMock(return_value={})):
            await surface._route_feature(interaction, "starboard")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
    asyncio.run(run())


def test_giveaways_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_giveaways, "list_giveaways", new=AsyncMock(return_value=[])):
            await surface._route_feature(interaction, "giveaways")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
    asyncio.run(run())


def test_reaction_roles_opener_is_a_plain_coroutine():
    # Reaction roles (G9) have no slash command by design — the
    # registry route is the only way in — so the opener itself is the
    # contract: a plain coroutine function, never a Command object.
    assert inspect.iscoroutinefunction(public_reaction_roles.open_reaction_roles_panel)


def test_reaction_roles_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_reaction_roles, "get_guild_config", new=AsyncMock(return_value={})):
            await surface._route_feature(interaction, "reaction_roles")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
        # The panel view stays within the per-view button limit.
        assert len(payload["view"].children) <= 9
    asyncio.run(run())


def test_reaction_roles_route_lists_bindings_and_survives_deleted_role():
    async def run():
        interaction = _fake_interaction()
        config = {"reaction_roles_v1": {"bindings": [
            {"message_id": 123456789012345678, "channel_id": 555, "emoji": "✅",
             "role_id": 4242, "unique": True, "lock_role_id": 0},
        ]}}
        with patch.object(public_reaction_roles, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._route_feature(interaction, "reaction_roles")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        embed = payload.get("embed")
        assert embed is not None
        text = " ".join(str(f.value) for f in embed.fields)
        assert "deleted role" in text  # binding listed, inert, no crash
    asyncio.run(run())


def test_custom_commands_opener_is_a_plain_coroutine():
    # Custom commands (G10) have no slash command by design — the
    # registry route is the only way in — so the opener itself is the
    # contract: a plain coroutine function, never a Command object.
    assert inspect.iscoroutinefunction(public_custom_commands.open_custom_commands_panel)


def test_custom_commands_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_custom_commands, "get_guild_config", new=AsyncMock(return_value={})):
            await surface._route_feature(interaction, "custom_commands")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
        # The panel view stays within the per-view button limit.
        assert len(payload["view"].children) <= 9
    asyncio.run(run())


def test_custom_commands_route_lists_saved_items():
    async def run():
        interaction = _fake_interaction()
        config = {"custom_commands_v1": {
            "commands": [{"name": "rules", "text": "Be kind.", "cooldown_seconds": 10, "count": 3}],
            "responders": [{"keyword": "invite link", "text": "No links.", "cooldown_seconds": 60, "count": 1}],
        }}
        with patch.object(public_custom_commands, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._route_feature(interaction, "custom_commands")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        embed = payload.get("embed")
        assert embed is not None
        text = " ".join(str(f.value) for f in embed.fields)
        assert "!rules" in text
        assert "invite link" in text
    asyncio.run(run())


def test_temp_voice_opener_is_a_plain_coroutine():
    # Temporary voice channels (G12) have no slash command by design —
    # the registry route is the only way in — so the opener itself is
    # the contract: a plain coroutine function, never a Command object.
    assert inspect.iscoroutinefunction(public_temp_voice.open_temp_voice_panel)


def test_temp_voice_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_temp_voice, "get_guild_config", new=AsyncMock(return_value={})):
            await surface._route_feature(interaction, "temp_voice")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
        # The panel view stays within the per-view button limit.
        assert len(payload["view"].children) <= 9
    asyncio.run(run())


def test_temp_voice_route_lists_hub_and_live_channels():
    async def run():
        interaction = _fake_interaction()
        config = {"temp_voice_v1": {
            "hub_channel_id": 555,
            "channels": [{"channel_id": 500, "owner_id": 42, "name": "Sam's channel", "user_limit": 5, "locked": True}],
        }}
        with patch.object(public_temp_voice, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._route_feature(interaction, "temp_voice")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        embed = payload.get("embed")
        assert embed is not None
        text = " ".join(str(f.value) for f in embed.fields)
        assert "Sam's channel" in text
        assert "locked" in text
    asyncio.run(run())


def test_ticket_transcripts_opener_is_a_plain_coroutine():
    # Ticket transcripts (G13) have no slash command by design — the
    # registry route is the only way in — so the opener itself is the
    # contract: a plain coroutine function, never a Command object.
    assert inspect.iscoroutinefunction(public_ticket_transcripts.open_ticket_transcripts_panel)


def test_ticket_transcripts_route_produces_initial_response():
    async def run():
        interaction = _fake_interaction()
        with patch.object(public_ticket_transcripts, "get_guild_config", new=AsyncMock(return_value={})):
            await surface._route_feature(interaction, "ticket_transcripts")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None
        assert payload.get("view") is not None
        # The panel view stays within the per-view button limit.
        assert len(payload["view"].children) <= 9
        embed = payload["embed"]
        text = " ".join(str(f.value) for f in embed.fields)
        assert "Off" in text  # default: nothing saved until a manager turns it on
    asyncio.run(run())


def test_ticket_transcripts_route_shows_enabled_state_and_log_channel():
    async def run():
        interaction = _fake_interaction()
        config = {"ticket_transcripts_v1": {"enabled": True}, "transcripts_channel_id": 555}
        with patch.object(public_ticket_transcripts, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._route_feature(interaction, "ticket_transcripts")
        interaction.response.send_message.assert_awaited_once()
        payload = interaction.response.send_message.await_args.kwargs
        embed = payload.get("embed")
        assert embed is not None
        text = " ".join(str(f.value) for f in embed.fields)
        assert "On" in text
    asyncio.run(run())


def test_shortcut_levels_produces_initial_response():
    """The exact path the owner pressed: /dank levels shortcut -> route -> panel."""
    async def run():
        interaction = _fake_interaction()
        config = {"leveling_settings_v1": {"enabled": True, "rewards": {}}}
        with patch.object(public_leveling, "get_guild_config", new=AsyncMock(return_value=config)):
            await surface._shortcut_callback("levels")(interaction)
        interaction.response.send_message.assert_awaited_once()
    asyncio.run(run())
