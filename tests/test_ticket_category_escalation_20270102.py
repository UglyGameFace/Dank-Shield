"""Ticket panel/category escalation (Slice 2 continuation, 2027-01-02).

Staff transfer already changed *who* owns a ticket; nothing could move
a ticket to a different panel/category. These tests prove the new
bot-side escalation:

- the repository writes the category as an explicit staff override
  (category_override + matched_* pointed at the target) and refuses
  closed/deleted tickets and same-category no-ops;
- the service resolves the target from the guild's configured
  categories, rejects unknown slugs, moves the Discord channel only
  when the target category names its own Discord category channel,
  logs the activity event, and posts the in-channel notice;
- the worker dispatch for ``escalate_ticket`` reaches the service with
  the fetched channel, slug, and actor.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

from stoney_verify.tickets_new import escalation_service as esc
from stoney_verify.tickets_new import repository as repo
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418
CHANNEL_ID = 4001
ACTOR = 424242


def run(coro):
    return asyncio.run(coro)


class FakeCategoryChannel(SimpleNamespace):
    pass


class FakeTextChannel:
    def __init__(self, *, guild, channel_id=CHANNEL_ID, parent_id=0):
        self.id = channel_id
        self.guild = guild
        self.name = "ticket-0042"
        self.category = SimpleNamespace(id=parent_id) if parent_id else None
        self.edits = []
        self.sent = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "category" in kwargs:
            self.category = kwargs["category"]

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        return None


class FakeGuild:
    def __init__(self):
        self.id = GID
        self._channels = {}

    def get_channel(self, channel_id):
        return self._channels.get(int(channel_id))

    def get_member(self, user_id):
        return None


def _row(**overrides):
    row = {
        "id": "ticket-row-1",
        "guild_id": str(GID),
        "status": "claimed",
        "category": "support",
        "matched_category_slug": "support",
        "channel_id": str(CHANNEL_ID),
        "user_id": "9001",
    }
    row.update(overrides)
    return row


@pytest.fixture()
def fake_repo(monkeypatch):
    state = {"row": _row(), "updates": []}

    async def get_by_channel(channel_id):
        return state["row"]

    async def update(channel_id, payload, allow_thread_fallback=False):
        state["updates"].append(dict(payload))
        merged = dict(state["row"] or {})
        merged.update(payload)
        state["row"] = merged
        return merged

    monkeypatch.setattr(repo, "get_ticket_by_any_channel_id", get_by_channel)
    monkeypatch.setattr(repo, "update_ticket_by_channel_id", update)
    return state


def test_repository_escalation_writes_override(fake_repo):
    result = run(repo.escalate_ticket_category(
        channel_id=CHANNEL_ID,
        category_slug="billing",
        category_id="cat-9",
        category_name="Billing",
        intake_type="general",
        actor_id=ACTOR,
        actor_name="Mod One",
    ))
    assert result is not None
    assert result["category"] == "billing"
    assert result["category_override"] is True
    assert result["category_set_by"] == str(ACTOR)
    assert result["matched_category_slug"] == "billing"
    assert result["matched_category_id"] == "cat-9"
    assert result["matched_category_reason"] == "staff_escalation"
    assert result["matched_intake_type"] == "general"


def test_repository_escalation_refuses_closed_and_noop(fake_repo):
    fake_repo["row"] = _row(status="closed")
    assert run(repo.escalate_ticket_category(channel_id=CHANNEL_ID, category_slug="billing")) is None
    fake_repo["row"] = _row(status="open")
    assert run(repo.escalate_ticket_category(channel_id=CHANNEL_ID, category_slug="support")) is None
    assert fake_repo["updates"] == []


@pytest.fixture()
def fake_service_deps(monkeypatch):
    state = {"row": _row(), "events": []}

    async def get_by_channel(channel_id):
        return state["row"]

    async def fake_escalate_repo(**kwargs):
        merged = dict(state["row"])
        merged.update({
            "category": kwargs["category_slug"],
            "matched_category_slug": kwargs["category_slug"],
        })
        state["row"] = merged
        return merged

    async def fake_target(*, guild_id, slug):
        if slug == "billing":
            return {"id": "cat-9", "slug": "billing", "name": "Billing", "intake_type": "general", "raw": {}}
        if slug == "vip":
            return {
                "id": "cat-10", "slug": "vip", "name": "VIP",
                "intake_type": "general", "raw": {"discord_category_id": "777"},
            }
        return None

    async def fake_log(**kwargs):
        state["events"].append(kwargs)
        return True

    monkeypatch.setattr(esc.repo, "get_ticket_by_any_channel_id", get_by_channel)
    monkeypatch.setattr(esc.repo, "escalate_ticket_category", fake_escalate_repo)
    monkeypatch.setattr(esc, "get_category_by_slug", fake_target)
    monkeypatch.setattr(esc, "log_ticket_escalated", fake_log)
    return state


def test_service_escalates_and_logs(fake_service_deps):
    guild = FakeGuild()
    channel = FakeTextChannel(guild=guild)
    result = run(esc.escalate_ticket(
        channel=channel, target_category_slug="Billing", actor_id=ACTOR, actor_name="Mod One",
    ))
    assert result["status"] == "ok"
    assert result["from_category"] == "support"
    assert result["to_category"] == "billing"
    assert result["channel_moved"] is False  # no distinct Discord category configured
    assert channel.sent and "Billing" in channel.sent[0]
    assert fake_service_deps["events"][0]["to_category"] == "billing"


def test_service_moves_channel_when_target_has_discord_category(fake_service_deps):
    guild = FakeGuild()
    parent = object.__new__(discord.CategoryChannel)
    parent.id = 777  # noqa: SLF001 - test double for a real CategoryChannel
    guild._channels[777] = parent
    channel = FakeTextChannel(guild=guild, parent_id=555)
    result = run(esc.escalate_ticket(channel=channel, target_category_slug="vip", actor_id=ACTOR))
    assert result["status"] == "ok"
    assert result["channel_moved"] is True
    assert channel.edits and channel.edits[0]["category"] is parent


def test_service_rejects_unknown_and_closed(fake_service_deps):
    guild = FakeGuild()
    channel = FakeTextChannel(guild=guild)
    result = run(esc.escalate_ticket(channel=channel, target_category_slug="nope"))
    assert result["status"] == "invalid"
    fake_service_deps["row"] = _row(status="closed")
    result = run(esc.escalate_ticket(channel=channel, target_category_slug="billing"))
    assert result["status"] == "invalid"


def test_service_noop_when_already_there(fake_service_deps):
    guild = FakeGuild()
    channel = FakeTextChannel(guild=guild)
    result = run(esc.escalate_ticket(channel=channel, target_category_slug="support"))
    assert result["status"] == "already_there"


def test_target_discord_category_id_parsing():
    assert esc.target_discord_category_id({"raw": {"discord_category_id": "777"}}) == 777
    assert esc.target_discord_category_id({"channel_category_id": 888, "raw": {}}) == 888
    assert esc.target_discord_category_id({"raw": {}}) == 0


def test_dispatch_reaches_service(monkeypatch):
    guild = FakeGuild()
    channel = FakeTextChannel(guild=guild)
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )

    async def fake_fetch(guild_, channel_id):
        return channel

    monkeypatch.setattr(worker, "safe_fetch_channel", fake_fetch)
    # The dispatch checks isinstance(channel, discord.TextChannel); the
    # fake channel stands in for that one check inside the worker only.
    monkeypatch.setattr(
        worker,
        "discord",
        SimpleNamespace(TextChannel=FakeTextChannel, CategoryChannel=FakeCategoryChannel),
    )
    seen = {}

    async def fake_escalate(**kwargs):
        seen.update(kwargs)
        return {"status": "ok"}

    monkeypatch.setattr(esc, "escalate_ticket", fake_escalate)
    cmd = {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": "escalate_ticket",
        "payload": {"channel_id": CHANNEL_ID, "category_slug": "billing"},
        "requested_by": str(ACTOR),
    }
    result = run(worker.execute_command(cmd))
    assert result["status"] == "ok"
    assert seen["channel"] is channel
    assert seen["target_category_slug"] == "billing"
    assert seen["actor_id"] == ACTOR
