from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands

from stoney_verify.command_runtime import DankCommandTree, create_discord_bot
from stoney_verify.interaction_guard import (
    clear_recent_interaction_failures,
    recent_interaction_failures,
)


class Obj:
    def __init__(self, **values) -> None:
        self.__dict__.update(values)


def _unknown_interaction_error() -> discord.NotFound:
    """Build a real discord.NotFound carrying Discord error code 10062."""

    response = Obj(status=404, reason="Not Found")
    return discord.NotFound(
        response, {"message": "Unknown interaction", "code": 10062}
    )


class FakeResponse:
    def __init__(self, *, done: bool = False, fail_send: bool = False) -> None:
        self.done = done
        self.sent: list[dict] = []
        self.fail_send = fail_send

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, **payload) -> None:
        if self.fail_send:
            raise _unknown_interaction_error()
        self.done = True
        self.sent.append(payload)


class FakeFollowup:
    def __init__(self, *, fail_send: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail_send = fail_send

    async def send(self, **payload) -> None:
        if self.fail_send:
            raise _unknown_interaction_error()
        self.sent.append(payload)


class FakeInteraction:
    def __init__(
        self,
        *,
        response_done: bool = False,
        fail_initial_send: bool = False,
        fail_followup_send: bool = False,
    ) -> None:
        self.id = 123456789012345678
        self.guild = Obj(id=111)
        self.channel = Obj(id=222)
        self.user = Obj(id=333)
        self.message = Obj(id=444)
        self.data = {"name": "explode", "type": 1}
        self.command = None
        self.response = FakeResponse(done=response_done, fail_send=fail_initial_send)
        self.followup = FakeFollowup(fail_send=fail_followup_send)


def _make_tree(monkeypatch) -> DankCommandTree:
    monkeypatch.delenv("DISCORD_AUTO_SHARD", raising=False)
    bot = create_discord_bot(
        command_prefix="!",
        intents=discord.Intents.none(),
        help_command=None,
    )
    assert isinstance(bot.tree, DankCommandTree)
    return bot.tree


def _invoke_error(tree: DankCommandTree) -> app_commands.CommandInvokeError:
    """Wrap a raised callback exception exactly as discord.py's _do_call does."""

    @tree.command(name="explode", description="test command that raises")
    async def explode(interaction: discord.Interaction) -> None:
        raise ValueError("kaboom")

    try:
        raise ValueError("kaboom")
    except ValueError as exc:
        original = exc
    return app_commands.CommandInvokeError(explode, original)


def test_tree_on_error_answers_raising_command_with_ephemeral_error_id(monkeypatch, caplog):
    async def run() -> None:
        clear_recent_interaction_failures()
        tree = _make_tree(monkeypatch)
        interaction = FakeInteraction()

        with caplog.at_level(logging.ERROR, logger="dank_shield.interactions"):
            await tree.on_error(interaction, _invoke_error(tree))

        # User-facing: exactly one clean ephemeral error embed, no raw failure.
        assert interaction.followup.sent == []
        assert len(interaction.response.sent) == 1
        payload = interaction.response.sent[0]
        assert payload["ephemeral"] is True
        embed = payload["embed"]
        assert embed.title == "❌ Command failed safely"
        assert "Error ID" in embed.description

        # Logged: the app_command_error record carrying the same error ID,
        # the unwrapped error type and a full traceback. (safe_send_error
        # stores an updated copy of the record once the send lands, so the
        # last matching record is the sent_to_user=True one.)
        failures = [
            record
            for record in recent_interaction_failures()
            if record.stage == "app_command_error"
        ]
        assert failures
        assert len({record.error_id for record in failures}) == 1
        record = failures[-1]
        assert record.error_id.startswith("DANK-")
        assert record.error_id in embed.description
        assert record.error_type == "ValueError"
        assert "kaboom" in record.error_message
        assert "ValueError: kaboom" in record.traceback_text
        assert record.sent_to_user is True

        # The traceback also reached the logger with exc_info attached.
        logged = [
            entry
            for entry in caplog.records
            if "dank_interaction_failure" in entry.getMessage()
            and record.error_id in entry.getMessage()
        ]
        assert len(logged) == 1
        assert logged[0].exc_info is not None
        assert logged[0].exc_info[0] is ValueError

    asyncio.run(run())


def test_tree_on_error_uses_followup_when_interaction_already_answered(monkeypatch):
    async def run() -> None:
        clear_recent_interaction_failures()
        tree = _make_tree(monkeypatch)
        # Already deferred/responded: the initial response is spent, so the
        # error must arrive as an ephemeral followup, not a second response.
        interaction = FakeInteraction(response_done=True)

        await tree.on_error(interaction, _invoke_error(tree))

        assert interaction.response.sent == []
        assert len(interaction.followup.sent) == 1
        payload = interaction.followup.sent[0]
        assert payload["ephemeral"] is True
        assert "Error ID" in payload["embed"].description

    asyncio.run(run())


def test_tree_on_error_survives_expired_interaction_10062(monkeypatch):
    async def run() -> None:
        clear_recent_interaction_failures()
        tree = _make_tree(monkeypatch)
        interaction = FakeInteraction(fail_initial_send=True, fail_followup_send=True)

        # Both send routes raise NotFound(10062): on_error must not raise a
        # second crash out of the error handler.
        await tree.on_error(interaction, _invoke_error(tree))

        failures = recent_interaction_failures()
        stages = [record.stage for record in failures]
        assert "app_command_error" in stages
        assert "send_failed" in stages
        app_error = next(
            record for record in failures if record.stage == "app_command_error"
        )
        assert app_error.sent_to_user is False

    asyncio.run(run())


def test_tree_on_error_handles_unwrapped_app_command_error(monkeypatch):
    async def run() -> None:
        clear_recent_interaction_failures()
        tree = _make_tree(monkeypatch)
        interaction = FakeInteraction()

        try:
            raise app_commands.CheckFailure("check blew up")
        except app_commands.CheckFailure as exc:
            error = exc

        await tree.on_error(interaction, error)

        assert len(interaction.response.sent) == 1
        failures = [
            record
            for record in recent_interaction_failures()
            if record.stage == "app_command_error"
        ]
        assert failures
        assert failures[-1].error_type == "CheckFailure"
        assert failures[-1].error_id in interaction.response.sent[0]["embed"].description

    asyncio.run(run())
