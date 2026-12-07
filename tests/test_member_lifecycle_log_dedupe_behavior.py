from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify.startup_guards import member_lifecycle_router_guard as router


class FakeBotMember:
    pass


class FakeChannel:
    def __init__(self, channel_id: int, guild, *, fail_sends: int = 0) -> None:
        self.id = channel_id
        self.guild = guild
        self.sent: list[dict] = []
        self.attempts = 0
        self._fail_sends = fail_sends

    def permissions_for(self, _me):
        return SimpleNamespace(
            view_channel=True,
            send_messages=True,
            embed_links=True,
        )

    async def send(self, **kwargs):
        self.attempts += 1
        if self._fail_sends > 0:
            self._fail_sends -= 1
            raise RuntimeError("simulated send failure")
        self.sent.append(dict(kwargs))
        return SimpleNamespace(id=len(self.sent))


def _make_member(member_id: int = 4242, guild_id: int = 777):
    now = datetime.now(timezone.utc)
    guild = SimpleNamespace(id=guild_id, member_count=321, me=FakeBotMember())
    member = SimpleNamespace(
        id=member_id,
        guild=guild,
        name="member",
        display_name="Member Display",
        bot=False,
        created_at=now - timedelta(days=400),
        joined_at=now - timedelta(days=40),
        display_avatar=SimpleNamespace(url="https://example.invalid/avatar.png"),
        roles=[],
    )
    return member, guild


@pytest.fixture(autouse=True)
def _dedupe_state(monkeypatch):
    # The send path checks isinstance() against discord.TextChannel /
    # discord.Member; point those names at the fakes (restored by monkeypatch).
    monkeypatch.setattr(router.discord, "TextChannel", FakeChannel)
    monkeypatch.setattr(router.discord, "Member", FakeBotMember)

    async def _no_enrich(_member, _embed):
        return None

    monkeypatch.setattr(router, "_enrich_join_embed", _no_enrich)
    monkeypatch.setattr(router, "_enrich_leave_embed", _no_enrich)

    recent = getattr(router, "_LOG_RECENT_DELIVERIES", None)
    if recent is not None:
        recent.clear()
    locks = getattr(router, "_LOG_DELIVERY_LOCKS", None)
    if locks is not None:
        locks.clear()
    yield
    if recent is not None:
        recent.clear()
    if locks is not None:
        locks.clear()


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_duplicate_join_invocations_within_ttl_send_once() -> None:
    member, guild = _make_member()
    channel = FakeChannel(500, guild)

    async def scenario():
        results = await asyncio.gather(
            router._send_join_log_event(member, channel),
            router._send_join_log_event(member, channel),
        )
        third = await router._send_join_log_event(member, channel)
        return results, third

    (first, second), third = asyncio.run(scenario())

    assert len(channel.sent) == 1
    assert sorted([first, second]) == [False, True]
    assert third is False


def test_join_sends_again_after_ttl(monkeypatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(router, "_dedupe_now", clock)

    member, guild = _make_member()
    channel = FakeChannel(500, guild)

    async def scenario():
        first = await router._send_join_log_event(member, channel)
        clock.advance(router._LOG_DEDUPE_TTL_SECONDS + 1)
        second = await router._send_join_log_event(member, channel)
        return first, second

    first, second = asyncio.run(scenario())

    assert first is True
    assert second is True
    assert len(channel.sent) == 2


def test_join_and_leave_do_not_suppress_each_other() -> None:
    member, guild = _make_member()
    channel = FakeChannel(500, guild)

    async def scenario():
        joined = await router._send_join_log_event(member, channel)
        left = await router._send_leave_log_event(member, channel)
        return joined, left

    joined, left = asyncio.run(scenario())

    assert joined is True
    assert left is True
    assert len(channel.sent) == 2


def test_failed_first_send_does_not_suppress_retry() -> None:
    member, guild = _make_member()
    channel = FakeChannel(500, guild, fail_sends=1)

    async def scenario():
        first = await router._send_join_log_event(member, channel)
        second = await router._send_join_log_event(member, channel)
        return first, second

    first, second = asyncio.run(scenario())

    assert first is False
    assert second is True
    assert channel.attempts == 2
    assert len(channel.sent) == 1
