"""Unit tests for Custom Commands + Autoresponders (G10): service
matching/rendering decisions and the on_message runtime's fire /
cooldown / ignore behaviour.

Runtime tests use plain fakes for guild/member/channel/message and
stub only the data layer (``get_guild_config`` / ``upsert_guild_config``
in the runtime module) — the matching, cooldown, precedence and
sanitisation code under test is the real code.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stoney_verify import custom_commands_runtime as runtime
from stoney_verify.custom_commands_service import (
    MAX_COMMANDS_PER_GUILD,
    MAX_RESPONDERS_PER_GUILD,
    AutoResponder,
    CustomCommand,
    CustomCommandsSettings,
    add_command,
    add_responder,
    clean_name,
    match_command,
    match_responder,
    name_error,
    render_text,
    sanitise_mentions,
    settings_from_config,
    settings_payload,
    unknown_variables,
)

GUILD_ID = 1514374173517152418


def _settings() -> CustomCommandsSettings:
    return CustomCommandsSettings(
        commands=(CustomCommand(name="rules", text="Hi {user}, welcome to {server}! (use #{count})", cooldown_seconds=10),),
        responders=(AutoResponder(keyword="invite link", text="No invite links here, {user}.", cooldown_seconds=60),),
    )


# ---------------------------------------------------------------------------
# Service: names, variables, payload
# ---------------------------------------------------------------------------

def test_clean_name_and_name_error():
    assert clean_name("!Rules") == "rules"
    assert clean_name("  FAQ ") == "faq"
    assert name_error("rules") == ""
    assert name_error("") != ""
    assert name_error("has space") != ""
    assert name_error("x") != ""  # too short


def test_unknown_variables_rejected_plainly():
    assert unknown_variables("Hi {user} from {server} #{count}") == []
    assert unknown_variables("Hi {channel} and {USER}") == ["channel"]
    assert unknown_variables("no braces at all") == []


def test_config_roundtrip():
    settings = _settings()
    config = {"custom_commands_v1": settings_payload(settings)}
    assert settings_from_config(config) == settings
    assert settings_from_config({}) == CustomCommandsSettings()
    assert settings_from_config(None) == CustomCommandsSettings()
    assert settings_from_config({"custom_commands_v1": {"commands": [{"name": "bad name!", "text": "x"}]}}).commands == ()


def test_add_command_duplicate_and_cap():
    settings = _settings()
    updated, error = add_command(settings, CustomCommand(name="rules", text="other"))
    assert error == "duplicate" and updated == settings
    full = CustomCommandsSettings(
        commands=tuple(CustomCommand(name=f"c{i:02d}", text="x") for i in range(MAX_COMMANDS_PER_GUILD))
    )
    _, error = add_command(full, CustomCommand(name="one-more", text="x"))
    assert error == "cap"


def test_add_responder_duplicate_case_insensitive_and_cap():
    settings = _settings()
    _, error = add_responder(settings, AutoResponder(keyword="INVITE LINK", text="other"))
    assert error == "duplicate"
    full = CustomCommandsSettings(
        responders=tuple(AutoResponder(keyword=f"k{i}", text="x") for i in range(MAX_RESPONDERS_PER_GUILD))
    )
    _, error = add_responder(full, AutoResponder(keyword="one more", text="x"))
    assert error == "cap"


# ---------------------------------------------------------------------------
# Service: matching + rendering
# ---------------------------------------------------------------------------

def test_command_trigger_match():
    settings = _settings()
    assert match_command(settings, "!rules").name == "rules"
    assert match_command(settings, "!RULES please").name == "rules"  # extra words ignored
    assert match_command(settings, "!rulesx") is None  # a different word is not the trigger
    assert match_command(settings, "rules") is None  # the ! is part of the trigger
    assert match_command(settings, "please read !rules") is None  # must BE the message start
    assert match_command(settings, "!unknown") is None


def test_responder_substring_match():
    settings = _settings()
    assert match_responder(settings, "can I post an Invite Link here?") is not None
    assert match_responder(settings, "hello everyone") is None
    assert match_responder(settings, "") is None


def test_render_variables_and_count():
    out = render_text("Hi {user}, welcome to {server}! (use #{count})", user_name="Sam", server_name="The Lobby", count=7)
    assert out == "Hi Sam, welcome to The Lobby! (use #7)"


def test_render_sanitises_mentions_and_user_is_plain_text():
    out = render_text("@everyone look, {user} — <@123456> <@&789> @here", user_name="Sam", server_name="S", count=1)
    assert "@everyone" not in out
    assert "@here" not in out
    assert "<@123456>" not in out
    assert "<@&789>" not in out
    assert "Sam" in out  # {user} is a display name, never a mention
    assert sanitise_mentions("plain text") == "plain text"


# ---------------------------------------------------------------------------
# Runtime: firing, precedence, cooldowns, ignores
# ---------------------------------------------------------------------------

def _message(content: str, *, author_bot: bool = False, author_id: int = 42, guild: bool = True):
    sent: list = []

    async def _send(text, **kwargs):
        sent.append((text, kwargs))

    channel = SimpleNamespace(id=777, send=_send)
    message = SimpleNamespace(
        content=content,
        guild=SimpleNamespace(id=GUILD_ID, name="The 420 Lobby") if guild else None,
        author=SimpleNamespace(id=author_id, bot=author_bot, display_name="Sam", name="sam"),
        channel=channel,
    )
    return message, sent


def _run(content: str, *, now: float = 1000.0, **message_kwargs):
    runtime._command_last.clear()
    runtime._responder_last.clear()
    message, sent = _message(content, **message_kwargs)
    saved: list = []
    bot = SimpleNamespace(user=SimpleNamespace(id=999))

    async def _upsert(guild_id, patch):
        saved.append(patch)
        return None

    async def run():
        with patch.object(runtime, "get_guild_config", new=AsyncMock(return_value={"custom_commands_v1": settings_payload(_settings())})), \
                patch.object(runtime, "upsert_guild_config", new=_upsert):
            return await runtime.handle_message(bot, message, now=now)

    return asyncio.run(run()), sent, saved


def test_runtime_command_fires_substitutes_and_counts():
    outcome, sent, saved = _run("!rules")
    assert outcome == "command"
    assert len(sent) == 1
    text, kwargs = sent[0]
    assert text == "Hi Sam, welcome to The 420 Lobby! (use #1)"  # count bumped 0 -> 1 before render
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False and mentions.users is False and mentions.roles is False
    assert saved and saved[0]["custom_commands_v1"]["commands"][0]["count"] == 1


def test_runtime_responder_fires_on_substring():
    outcome, sent, saved = _run("dropping my invite link now")
    assert outcome == "responder"
    assert sent[0][0] == "No invite links here, Sam."
    assert saved[0]["custom_commands_v1"]["responders"][0]["count"] == 1


def test_runtime_command_wins_over_responder_no_double_fire():
    # "!rules" message that also contains the responder keyword:
    # the command fires, the responder does not — one reply total.
    outcome, sent, saved = _run("!rules invite link")
    assert outcome == "command"
    assert len(sent) == 1
    assert saved[0]["custom_commands_v1"]["responders"][0]["count"] == 0


def test_runtime_command_cooldown_blocks_repeat_but_not_other_member():
    runtime._command_last.clear()
    runtime._responder_last.clear()
    bot = SimpleNamespace(user=SimpleNamespace(id=999))
    config = {"custom_commands_v1": settings_payload(_settings())}

    async def run():
        with patch.object(runtime, "get_guild_config", new=AsyncMock(return_value=config)), \
                patch.object(runtime, "upsert_guild_config", new=AsyncMock(return_value=None)):
            first_msg, first_sent = _message("!rules")
            assert await runtime.handle_message(bot, first_msg, now=1000.0) == "command"
            second_msg, second_sent = _message("!rules")
            assert await runtime.handle_message(bot, second_msg, now=1005.0) == "skip:command_cooldown"
            assert second_sent == []
            other_msg, other_sent = _message("!rules", author_id=43)
            assert await runtime.handle_message(bot, other_msg, now=1005.0) == "command"
            later_msg, _ = _message("!rules")
            assert await runtime.handle_message(bot, later_msg, now=1011.0) == "command"

    asyncio.run(run())


def test_runtime_responder_cooldown_is_per_channel():
    runtime._command_last.clear()
    runtime._responder_last.clear()
    bot = SimpleNamespace(user=SimpleNamespace(id=999))
    config = {"custom_commands_v1": settings_payload(_settings())}

    async def run():
        with patch.object(runtime, "get_guild_config", new=AsyncMock(return_value=config)), \
                patch.object(runtime, "upsert_guild_config", new=AsyncMock(return_value=None)):
            first_msg, _ = _message("invite link?")
            assert await runtime.handle_message(bot, first_msg, now=2000.0) == "responder"
            again_msg, again_sent = _message("invite link again", author_id=43)
            assert await runtime.handle_message(bot, again_msg, now=2030.0) == "skip:responder_cooldown"
            assert again_sent == []  # even a different member: the channel cooldown governs
            other_channel_msg, _ = _message("invite link", author_id=43)
            other_channel_msg.channel = SimpleNamespace(id=888, send=other_channel_msg.channel.send)
            assert await runtime.handle_message(bot, other_channel_msg, now=2030.0) == "responder"
            later_msg, _ = _message("invite link")
            assert await runtime.handle_message(bot, later_msg, now=2061.0) == "responder"

    asyncio.run(run())


def test_runtime_ignores_bots_self_and_dms():
    outcome, sent, _ = _run("!rules", author_bot=True)
    assert outcome == "skip:bot" and sent == []
    outcome, sent, _ = _run("!rules", author_id=999)  # the bot's own user id, bot flag unset
    assert outcome == "skip:self" and sent == []
    outcome, sent, _ = _run("!rules", guild=False)
    assert outcome == "skip:dm" and sent == []


def test_runtime_saved_everyone_reply_produces_no_ping():
    settings = CustomCommandsSettings(
        commands=(CustomCommand(name="ping", text="@everyone hello @here", cooldown_seconds=0),)
    )
    runtime._command_last.clear()
    message, sent = _message("!ping")
    bot = SimpleNamespace(user=SimpleNamespace(id=999))

    async def run():
        with patch.object(runtime, "get_guild_config", new=AsyncMock(return_value={"custom_commands_v1": settings_payload(settings)})), \
                patch.object(runtime, "upsert_guild_config", new=AsyncMock(return_value=None)):
            return await runtime.handle_message(bot, message, now=1.0)

    assert asyncio.run(run()) == "command"
    text, kwargs = sent[0]
    assert "@everyone" not in text and "@here" not in text
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False and mentions.users is False and mentions.roles is False
