"""Regression: the in-ticket transfer / add / remove member picker rejected
real server members with "The selected member or ticket is no longer
available."

Root cause: ``_ticket_member_select`` in ``public_ticket_command_center``
resolved the picked user with ``guild.get_member()`` only — Discord's local
cache. A member who simply was not in the bot's cache (never seen since
restart, cache not fully populated) was reported as unavailable.

The fix mirrors the moderation centre's established pattern
(``resolve_current_mod_member``), the same one PR #895 applied to the Ticket
Queues member-history picker: only a Discord REST ``fetch_member`` result is
authoritative — ``NotFound`` (Unknown Member, code 10007) means absent (the
not-available message stays accurate), any other failure means "could not
verify", never "no longer available". The ticket-gone case (channel missing)
keeps the exact same message as before.
"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import discord

from stoney_verify.commands_ext import public_ticket_command_center as tcc

OWNER_ID = 424242
GUILD_ID = 777
CHANNEL_ID = 555
TARGET_ID = 1531117218291646605


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _not_found(code: int) -> discord.NotFound:
    return discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"),
        {"code": code, "message": "Unknown Member"},
    )


def _forbidden() -> discord.Forbidden:
    return discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),
        {"code": 50013, "message": "Missing Permissions"},
    )


class FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.sent: list[dict] = []

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append(kwargs)
        self.done = True


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append(kwargs)


class FakeInteraction:
    def __init__(self, guild: Any) -> None:
        self.guild = guild
        self.guild_id = GUILD_ID
        self.user = SimpleNamespace(id=OWNER_ID)
        self.response = FakeResponse()
        self.followup = FakeFollowup()

    def sent_contents(self) -> list[str]:
        payloads = self.response.sent + self.followup.sent
        return [str(p.get("content", "")) for p in payloads]


class UncachedGuild:
    """Guild whose local member cache is empty, like a bot that has not
    seen the member since restart. REST is the only source of truth."""

    def __init__(self, fetch_result: Any, *, channel: Any = "default") -> None:
        self.id = GUILD_ID
        self._fetch_result = fetch_result
        self.fetch_calls: list[int] = []
        if channel == "default":
            channel = Mock(spec=discord.TextChannel)
            channel.id = CHANNEL_ID
        self._channel = channel

    def get_member(self, user_id: int) -> Any:
        return None  # cache miss — the member may still be in the server

    def get_channel(self, channel_id: int) -> Any:
        return self._channel

    async def fetch_member(self, user_id: int) -> Any:
        self.fetch_calls.append(int(user_id))
        if isinstance(self._fetch_result, Exception):
            raise self._fetch_result
        return self._fetch_result


def _drive_member_pick(monkeypatch, guild: Any, *, action: str = "transfer") -> tuple[FakeInteraction, list]:
    """Run the in-ticket member picker's on_pick for TARGET_ID with the
    staff/authorization gates open and the ticket command recorded."""
    invoked: list[dict] = []

    async def staff_ok(interaction: Any) -> bool:
        return True

    async def authorize_ok(interaction: Any, *args: Any, **kwargs: Any) -> bool:
        return True

    async def record_invoke(command: Any, interaction: Any, /, *args: Any, **kwargs: Any) -> None:
        invoked.append({"command": command, "args": args, "kwargs": kwargs})

    sentinel_command = object()
    fake_group = SimpleNamespace(
        get_command=lambda name: sentinel_command if name == action else None,
    )
    fake_module = SimpleNamespace(ticket_group=fake_group)
    monkeypatch.setitem(
        sys.modules, "stoney_verify.commands_ext.public_ticket_group", fake_module,
    )
    monkeypatch.setattr(tcc, "_require_staff", staff_ok)
    monkeypatch.setattr(tcc, "_authorize_ticket_command", authorize_ok)
    monkeypatch.setattr(tcc, "_invoke", record_invoke)

    parent = SimpleNamespace(owner_id=OWNER_ID, channel_id=CHANNEL_ID, action=action)
    select = tcc._ticket_member_select(parent)
    interaction = FakeInteraction(guild)
    run(select.on_pick(interaction, SimpleNamespace(id=TARGET_ID)))
    return interaction, invoked


def test_member_pick_resolves_uncached_member_via_fetch(monkeypatch) -> None:
    member = Mock(spec=discord.Member)
    member.id = TARGET_ID
    guild = UncachedGuild(member)

    interaction, invoked = _drive_member_pick(monkeypatch, guild)

    assert guild.fetch_calls == [TARGET_ID]
    assert len(invoked) == 1
    assert invoked[0]["kwargs"].get("member") is member
    assert invoked[0]["kwargs"].get("channel") is guild.get_channel(CHANNEL_ID)
    assert not any(
        "no longer available" in content
        for content in interaction.sent_contents()
    )


def test_member_pick_real_non_member_still_refused(monkeypatch) -> None:
    guild = UncachedGuild(_not_found(10007))

    interaction, invoked = _drive_member_pick(monkeypatch, guild)

    assert guild.fetch_calls == [TARGET_ID]
    assert invoked == []
    assert any(
        "no longer available" in content
        for content in interaction.sent_contents()
    )


def test_member_pick_api_failure_is_not_reported_as_unavailable(monkeypatch) -> None:
    guild = UncachedGuild(_forbidden())

    interaction, invoked = _drive_member_pick(monkeypatch, guild)

    assert invoked == []
    contents = interaction.sent_contents()
    assert contents, "an explanatory reply is expected"
    assert not any("no longer available" in c for c in contents)
    assert any("could not verify" in c for c in contents)


def test_member_pick_missing_ticket_channel_keeps_unavailable_message(monkeypatch) -> None:
    member = Mock(spec=discord.Member)
    member.id = TARGET_ID
    guild = UncachedGuild(member, channel=None)

    interaction, invoked = _drive_member_pick(monkeypatch, guild)

    assert invoked == []
    assert any(
        "no longer available" in content
        for content in interaction.sent_contents()
    )
