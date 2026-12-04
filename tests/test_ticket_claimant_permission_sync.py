from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import discord
import pytest

from stoney_verify.tickets_new import service, sync_service


STAFF_ROLE_ID = 111
CLAIMANT_ID = 222


class FakeChannel:
    def __init__(self, guild):
        self.id = 55
        self.guild = guild
        self.calls: list[tuple[object, dict]] = []

    async def set_permissions(self, target, **kwargs):
        self.calls.append((target, kwargs))


def _run_claim_sync(monkeypatch: pytest.MonkeyPatch, *, cached: bool):
    claimant = Mock(spec=discord.Member)
    claimant.id = CLAIMANT_ID
    staff_role = SimpleNamespace(id=STAFF_ROLE_ID)
    fetched: list[int] = []

    async def fake_fetch_member(user_id):
        fetched.append(int(user_id))
        return claimant

    guild = SimpleNamespace(
        id=1,
        get_role=lambda role_id: staff_role if int(role_id) == STAFF_ROLE_ID else None,
        get_member=lambda user_id: claimant if cached and int(user_id) == CLAIMANT_ID else None,
        fetch_member=fake_fetch_member,
    )
    channel = FakeChannel(guild)

    monkeypatch.setattr(service, "_default_staff_role_ids", lambda guild_id=None: [STAFF_ROLE_ID])

    row = {
        "status": "claimed",
        "claimed_by": str(CLAIMANT_ID),
        "assigned_to": str(CLAIMANT_ID),
    }
    asyncio.run(service._sync_claimant_channel_permissions(channel, row=row, closed=False))
    return channel, claimant, staff_role, fetched


def test_claimant_grant_reaches_uncached_member(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bot does not chunk guilds at startup, so the claimant is often not
    in the member cache. The claim grant must fetch them instead of silently
    skipping the overwrite (which left claimed staff unable to send)."""
    channel, claimant, _role, fetched = _run_claim_sync(monkeypatch, cached=False)

    member_calls = [kwargs for target, kwargs in channel.calls if target is claimant]
    assert fetched == [CLAIMANT_ID]
    assert member_calls, "claimant overwrite was never applied"
    grant = member_calls[-1]
    assert grant["view_channel"] is True
    assert grant["send_messages"] is True
    assert grant["attach_files"] is True


def test_claimant_grant_still_works_for_cached_member(monkeypatch: pytest.MonkeyPatch) -> None:
    channel, claimant, _role, fetched = _run_claim_sync(monkeypatch, cached=True)

    member_calls = [kwargs for target, kwargs in channel.calls if target is claimant]
    assert member_calls, "claimant overwrite was never applied"
    assert member_calls[-1]["send_messages"] is True
    assert fetched == []


def test_staff_role_overwrite_closes_thread_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unclaimed staff must not be able to talk through threads either;
    leaving thread permissions open is what made Discord present the ticket
    as a 'threads only' channel."""
    channel, _claimant, staff_role, _fetched = _run_claim_sync(monkeypatch, cached=True)

    role_calls = [kwargs for target, kwargs in channel.calls if target is staff_role]
    assert role_calls, "staff role overwrite was never applied"
    deny = role_calls[-1]
    assert deny["send_messages"] is False
    assert deny["send_messages_in_threads"] is False
    assert deny["create_public_threads"] is False
    assert deny["create_private_threads"] is False


def _msg(content: str):
    return SimpleNamespace(
        content=content,
        author=SimpleNamespace(id=999, bot=True),
    )


def test_sync_extractor_ignores_unclaim_notice() -> None:
    """An unclaim notice contains the word 'claimed' and a mention of the
    former claimant; treating it as a claim resurrects claimed_by after an
    unclaim (live DB showed status=open with claimed_by still set)."""
    messages = [
        _msg("↩️ Ticket unclaimed by <@222>."),
        _msg("🎯 Ticket claimed by <@222>."),
    ]
    assert sync_service._extract_claimed_staff_id_from_messages(messages) is None


def test_sync_extractor_still_reads_claim_notice() -> None:
    messages = [_msg("🎯 Ticket claimed by <@222>.")]
    assert sync_service._extract_claimed_staff_id_from_messages(messages) == "222"
