from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from stoney_verify import modlog


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def in_(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        return SimpleNamespace(data=[])


class _FakeSupabase:
    def table(self, _name):
        return _FakeQuery([])


def _user():
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=4242,
        bot=False,
        created_at=now - timedelta(days=2900),
        name="entity3869",
    )


def _guild():
    # No _state / owner wiring: same-owner sibling history fails closed.
    return SimpleNamespace(id=777, name="Test Server", owner_id=0)


def _render_relevant_context(monkeypatch, guild_member_row):
    monkeypatch.setattr(
        modlog, "_sb_select_guild_member_sync", lambda *a: dict(guild_member_row)
    )
    monkeypatch.setattr(modlog, "_sb_select_latest_join_sync", lambda *a: {})
    monkeypatch.setattr(modlog, "_sb_select_warn_count_sync", lambda *a: 0)
    monkeypatch.setattr(modlog, "_sb_get_identity_truth_context_sync", lambda *a: {})
    monkeypatch.setattr(modlog, "_sb_select_source_reputation_sync", lambda *a: {})
    monkeypatch.setattr(modlog, "get_supabase", lambda: _FakeSupabase())

    async def _cfg(_guild_id):
        return {}

    monkeypatch.setattr(modlog, "get_guild_config", _cfg)

    fields = asyncio.run(modlog._build_member_context_fields(_guild(), _user()))
    return dict((name, value) for name, value, _inline in fields)["Relevant Context"]


_BASE_ROW = {
    "entry_method": "invite",
    "join_source": "discord_invite",
    "entry_truth_quality": "confirmed",
    "entry_confidence": 95,
    "entry_quality_reason": "Invite usage delta identified a specific invite.",
}


def test_invite_renders_inviter_and_anchor_channel(monkeypatch):
    row = {
        **_BASE_ROW,
        "invite_code": "TESTCODE1",
        "invited_by": "999000111",
        "invited_by_name": "someperson#1234",
        "channel_id": "555",
        "channel_name": "general-chat",
        "entry_reason": (
            "Joined using invite `TESTCODE1` created by someperson#1234 "
            "in #general-chat."
        ),
    }
    context = _render_relevant_context(monkeypatch, row)

    # The raw internal enum never reaches staff.
    assert "discord_invite" not in context
    assert "Source: **Server invite**" in context
    # The invite line names the actual creator.
    assert "Invite: `discord.gg/TESTCODE1`" in context
    assert "created by someperson#1234" in context
    # The channel is only the invite's anchor, labelled exactly that way.
    assert "invite anchor channel" in context
    assert "#general-chat" in context
    # Source note is the REAL entry reason, not the generic quality sentence.
    assert "Source note: Joined using invite `TESTCODE1`" in context
    assert "Invite usage delta identified a specific invite." not in context


def test_disboard_inviter_renders_as_listing_bot_source(monkeypatch):
    row = {
        **_BASE_ROW,
        "invite_code": "LISTINGCODE",
        "invited_by": "302050872383242240",
        "invited_by_name": "DISBOARD#2760",
        "channel_id": "556",
        "channel_name": "bot-commands",
        "entry_reason": (
            "Joined using invite `LISTINGCODE` created by DISBOARD#2760 "
            "in #bot-commands."
        ),
    }
    context = _render_relevant_context(monkeypatch, row)

    assert "discord_invite" not in context
    assert "Source: **DISBOARD listing invite**" in context
    assert "created by DISBOARD#2760 (bot)" in context
    assert "invite anchor channel" in context
    assert "#bot-commands" in context


def test_missing_inviter_falls_back_without_inventing_one(monkeypatch):
    row = {
        **_BASE_ROW,
        "invite_code": "TESTCODE2",
        # No invited_by / invited_by_name / channel, and no real entry_reason:
        # the quality sentence is the only note available, as a fallback.
    }
    context = _render_relevant_context(monkeypatch, row)

    assert "discord_invite" not in context
    assert "Source: **Server invite**" in context
    assert "Invite: `discord.gg/TESTCODE2`" in context
    assert "created by" not in context
    assert "invite anchor channel" not in context
    assert "Source note: Invite usage delta identified a specific invite." in context
