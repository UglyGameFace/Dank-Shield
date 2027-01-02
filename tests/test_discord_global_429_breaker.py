"""Global Discord 429 circuit breaker (2027-01-01 incident).

During Discord's token-wide block, every interaction first response was
rejected while background work kept firing on its own timers — audit logs
on a fixed 45.0s metronome, recovery paths paced only by request count.
These tests pin the fix: one shared breaker in discord_api_safety that
trips on a global 429, escalates exponentially, holds recovery/background
reservations until it lifts, escalates the per-guild audit cooldown, and
resets after a clean Discord call.
"""
from __future__ import annotations

import asyncio
from unittest import mock

import discord
import pytest

from stoney_verify.startup_guards import discord_api_safety


@pytest.fixture(autouse=True)
def _skip_cold_start_quiet_period(monkeypatch):
    async def _noop() -> None:
        return None

    monkeypatch.setattr(
        discord_api_safety,
        "wait_for_startup_recovery_quiet_period",
        _noop,
    )


@pytest.fixture(autouse=True)
def _reset_breaker_state():
    discord_api_safety._reset_global_rate_limit_state()
    discord_api_safety._AUDIT_429_STRIKES.clear()
    discord_api_safety._AUDIT_LAST_RATE_LIMIT.clear()
    discord_api_safety._AUDIT_LAST_CALL.clear()
    discord_api_safety._reset_interaction_priority_state()
    yield
    discord_api_safety._reset_global_rate_limit_state()
    discord_api_safety._AUDIT_429_STRIKES.clear()
    discord_api_safety._AUDIT_LAST_RATE_LIMIT.clear()
    discord_api_safety._AUDIT_LAST_CALL.clear()


def _global_429() -> discord.HTTPException:
    response = mock.Mock()
    response.status = 429
    response.reason = "Too Many Requests"
    return discord.HTTPException(
        response,
        {
            "message": (
                "You are being blocked from accessing our API temporarily "
                "due to exceeding global rate limits."
            ),
            "code": 0,
        },
    )


def _route_429() -> discord.HTTPException:
    response = mock.Mock()
    response.status = 429
    response.reason = "Too Many Requests"
    return discord.HTTPException(
        response,
        {"message": "The resource is being rate limited.", "code": 0},
    )


def test_global_detection_distinguishes_token_wide_block() -> None:
    assert discord_api_safety._is_global_rate_limit_error(_global_429())
    assert not discord_api_safety._is_global_rate_limit_error(_route_429())
    assert not discord_api_safety._is_global_rate_limit_error(
        RuntimeError("429")
    )


def test_breaker_escalates_exponentially_and_caps(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(
        discord_api_safety, "_recovery_rest_now", lambda: now[0]
    )
    monkeypatch.setenv("DANK_GLOBAL_429_BASE_SECONDS", "45")
    monkeypatch.setenv("DANK_GLOBAL_429_MAX_SECONDS", "200")

    assert discord_api_safety.note_global_rate_limit(_global_429()) == 45.0
    assert discord_api_safety.global_rate_limit_active()
    assert discord_api_safety.note_global_rate_limit(_global_429()) == 90.0
    assert discord_api_safety.note_global_rate_limit(_global_429()) == 180.0
    # Next would be 360 — capped at the configured maximum.
    assert discord_api_safety.note_global_rate_limit(_global_429()) == 200.0

    now[0] += 201.0
    assert not discord_api_safety.global_rate_limit_active()
    snap = discord_api_safety.global_rate_limit_snapshot()
    assert snap["strikes"] == 4
    assert snap["trips"] == 4


def test_breaker_cleared_resets_escalation() -> None:
    discord_api_safety.note_global_rate_limit(_global_429())
    discord_api_safety.note_global_rate_limit(_global_429())
    discord_api_safety.note_global_rate_limit_cleared()
    assert not discord_api_safety.global_rate_limit_active()
    assert discord_api_safety.global_rate_limit_snapshot()["strikes"] == 0
    # After a clear, the next trip starts from the base pause again.
    assert discord_api_safety.note_global_rate_limit(_global_429()) == 45.0


def test_recovery_reservation_waits_out_the_breaker(monkeypatch) -> None:
    now = [500.0]
    sleeps: list[float] = []

    monkeypatch.setattr(
        discord_api_safety, "_recovery_rest_now", lambda: now[0]
    )

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(float(seconds))
        now[0] += float(seconds)

    monkeypatch.setattr(discord_api_safety, "_recovery_rest_sleep", fake_sleep)
    discord_api_safety._RECOVERY_REST_LOOP = None
    discord_api_safety._RECOVERY_REST_LOCK = None
    discord_api_safety._RECOVERY_REST_RESERVED_AT.clear()

    discord_api_safety.note_global_rate_limit(_global_429())

    async def scenario() -> None:
        await discord_api_safety.reserve_recovery_discord_rest_requests(
            1, label="activity history"
        )

    asyncio.run(scenario())
    # The reservation could only complete after the 45s pause elapsed.
    assert now[0] >= 545.0
    assert sleeps and sum(sleeps) >= 45.0


class _FakeGuild:
    def __init__(self, guild_id: int) -> None:
        self.id = guild_id


def _install_fake_audit(monkeypatch, behaviour: str) -> None:
    async def _fake(self, *args, **kwargs):
        if behaviour == "global429":
            raise _global_429()
        yield mock.Mock()

    monkeypatch.setattr(
        discord_api_safety, "_ORIGINAL_GUILD_AUDIT_LOGS", _fake
    )


def _drain_audit(guild: _FakeGuild) -> list:
    async def scenario() -> list:
        return [
            entry
            async for entry in discord_api_safety._guarded_audit_logs(
                guild, _dank_priority=True
            )
        ]

    return asyncio.run(scenario())


def test_audit_global_429_trips_breaker_and_escalates(monkeypatch) -> None:
    _install_fake_audit(monkeypatch, "global429")
    guild = _FakeGuild(1514374173517152418)

    # First 429: swallowed (fallback contract), breaker trips, strike 1.
    assert _drain_audit(guild) == []
    assert discord_api_safety._AUDIT_429_STRIKES[guild.id] == 1
    assert discord_api_safety._audit_escalated_cooldown_seconds(guild.id) == 45.0
    assert discord_api_safety.global_rate_limit_active()

    # Backdate the last-429 stamp and clear the breaker so the next call
    # fires immediately; a second consecutive 429 doubles the cooldown.
    discord_api_safety._reset_global_rate_limit_state()
    discord_api_safety._AUDIT_LAST_RATE_LIMIT[guild.id] = 0.0
    assert _drain_audit(guild) == []
    assert discord_api_safety._AUDIT_429_STRIKES[guild.id] == 2
    assert discord_api_safety._audit_escalated_cooldown_seconds(guild.id) == 90.0

    discord_api_safety._reset_global_rate_limit_state()
    discord_api_safety._AUDIT_LAST_RATE_LIMIT[guild.id] = 0.0
    assert _drain_audit(guild) == []
    assert discord_api_safety._AUDIT_429_STRIKES[guild.id] == 3
    assert discord_api_safety._audit_escalated_cooldown_seconds(guild.id) == 180.0


def test_audit_clean_call_resets_strikes_and_breaker(monkeypatch) -> None:
    guild = _FakeGuild(1514374173517152418)
    discord_api_safety._AUDIT_429_STRIKES[guild.id] = 3
    discord_api_safety.note_global_rate_limit(_global_429())
    discord_api_safety._reset_global_rate_limit_state()
    discord_api_safety.note_global_rate_limit(_global_429())
    # Breaker pause is in the past by the time the clean call runs.
    discord_api_safety._GLOBAL_429_UNTIL = 0.0

    _install_fake_audit(monkeypatch, "ok")
    entries = _drain_audit(guild)
    assert len(entries) == 1
    assert guild.id not in discord_api_safety._AUDIT_429_STRIKES
    assert discord_api_safety.global_rate_limit_snapshot()["strikes"] == 0


def test_verify_reminder_pass_pauses_while_breaker_active(monkeypatch) -> None:
    from stoney_verify import verification_reminders

    discord_api_safety.note_global_rate_limit(_global_429())

    guild = _FakeGuild(1514374173517152418)
    guild.me = None  # type: ignore[attr-defined]
    bot = mock.Mock()
    bot.guilds = [guild]
    worker = verification_reminders.ReminderWorker(bot)

    calls: list[int] = []

    async def fake_scan(g, *, remaining):  # noqa: ANN001
        calls.append(int(g.id))
        return 0

    monkeypatch.setattr(worker, "scan_guild", fake_scan)

    async def scenario() -> int:
        return await worker.run_pass()

    assert asyncio.run(scenario()) == 0
    assert calls == []
