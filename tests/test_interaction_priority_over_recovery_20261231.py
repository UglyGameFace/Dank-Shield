"""Interaction priority over recovery traffic (2026-12-31 incident).

Incident: after the 6:42 PM deploy restart, the startup activity reconcile
for a 116-channel guild ran at the recovery budget's full rate until
6:53:56 PM. At 6:52-6:53 PM the owner's panel presses went unacknowledged
past the 2.5s watchdog window and only the press-answer fallback replied.
Root cause at the pacing layer: live interaction traffic flowed *around*
the recovery REST budget with no priority signal anywhere, so a saturated
recovery queue had no reason to ever yield the shared event loop / HTTP
client to a live press.

Fix contract pinned here:
- the component runtime stamps every interaction ingress
  (``note_interaction_activity`` / begin+end in-flight markers);
- ``reserve_recovery_discord_rest_requests`` — the single choke point for
  every recovery-class Discord call — yields before consuming budget while
  interaction traffic is in flight or arrived within the quiet window;
- recovery still completes afterwards, trickling one unit per yield cap
  under continuous load instead of starving forever;
- the budget envelope never grows: recovery can only ever go slower.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from stoney_verify import interaction_guard as guard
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


def _reset_state() -> None:
    discord_api_safety._RECOVERY_REST_LOOP = None
    discord_api_safety._RECOVERY_REST_LOCK = None
    discord_api_safety._RECOVERY_REST_RESERVED_AT.clear()
    discord_api_safety._RECOVERY_REST_WAITERS = 0
    discord_api_safety._reset_interaction_priority_state()


class _FakeClock:
    """Deterministic monotonic clock: time advances only via fake sleep."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += float(seconds)
        await asyncio.sleep(0)


def _install_fake_clock(monkeypatch, clock: _FakeClock) -> None:
    monkeypatch.setattr(discord_api_safety, "_recovery_rest_now", clock.time)
    monkeypatch.setattr(discord_api_safety, "_recovery_rest_sleep", clock.sleep)


def test_stamp_makes_traffic_active_only_within_quiet_window(monkeypatch) -> None:
    _reset_state()
    clock = _FakeClock()
    _install_fake_clock(monkeypatch, clock)
    try:
        assert discord_api_safety.interaction_traffic_active() is False
        discord_api_safety.note_interaction_activity()
        assert discord_api_safety.interaction_traffic_active() is True
        clock.now += discord_api_safety._interaction_quiet_seconds() + 0.01
        assert discord_api_safety.interaction_traffic_active() is False
    finally:
        _reset_state()


def test_guard_marks_inflight_and_restamps_on_exit(monkeypatch) -> None:
    _reset_state()
    clock = _FakeClock()
    _install_fake_clock(monkeypatch, clock)

    async def scenario() -> None:
        assert discord_api_safety._INTERACTION_INFLIGHT == 0
        async with discord_api_safety.interaction_activity_guard():
            assert discord_api_safety._INTERACTION_INFLIGHT == 1
            assert discord_api_safety.interaction_traffic_active() is True
            clock.now += 60.0
            # In-flight alone keeps traffic active past the quiet window.
            assert discord_api_safety.interaction_traffic_active() is True
        assert discord_api_safety._INTERACTION_INFLIGHT == 0
        # Exit restamps, so the quiet window runs from handler completion.
        assert discord_api_safety.interaction_traffic_active() is True
        clock.now += discord_api_safety._interaction_quiet_seconds() + 0.01
        assert discord_api_safety.interaction_traffic_active() is False

    try:
        asyncio.run(scenario())
    finally:
        _reset_state()


def test_recovery_reservation_yields_until_interactions_go_quiet(monkeypatch) -> None:
    _reset_state()
    clock = _FakeClock()
    _install_fake_clock(monkeypatch, clock)
    monkeypatch.setattr(
        discord_api_safety,
        "_recovery_rest_budget_per_30s",
        lambda: 60,
    )
    try:
        discord_api_safety.note_interaction_activity()
        started = clock.now
        asyncio.run(
            discord_api_safety.reserve_recovery_discord_rest_requests(
                3,
                label="activity history yield test",
            )
        )
        waited = clock.now - started
        # The reservation only landed after the full quiet window elapsed,
        # and the yield was recorded for diagnostics.
        assert waited >= discord_api_safety._interaction_quiet_seconds()
        snapshot = discord_api_safety.recovery_discord_rest_budget_snapshot()
        assert snapshot["interaction_yield_count"] == 1
        assert snapshot["interaction_yielded_seconds"] >= waited - 0.001
        assert snapshot["reserved_in_window"] == 3
    finally:
        _reset_state()


def test_recovery_trickles_after_yield_cap_instead_of_starving(monkeypatch) -> None:
    _reset_state()
    clock = _FakeClock()
    _install_fake_clock(monkeypatch, clock)
    monkeypatch.setattr(
        discord_api_safety,
        "_recovery_rest_budget_per_30s",
        lambda: 60,
    )
    monkeypatch.setattr(
        discord_api_safety,
        "_interaction_max_yield_seconds",
        lambda: 2.0,
    )
    try:
        # An interaction that never finishes (in-flight marker held).
        discord_api_safety.begin_interaction_activity()
        started = clock.now
        asyncio.run(
            discord_api_safety.reserve_recovery_discord_rest_requests(
                1,
                label="activity history trickle test",
            )
        )
        waited = clock.now - started
        # It waited out the cap, then proceeded with its single unit —
        # bounded delay for recovery, never a deadlock, never a burst.
        assert 2.0 <= waited <= 2.0 + discord_api_safety._interaction_poll_seconds()
        snapshot = discord_api_safety.recovery_discord_rest_budget_snapshot()
        assert snapshot["reserved_in_window"] == 1
        assert snapshot["interaction_yield_count"] == 1
    finally:
        discord_api_safety.end_interaction_activity()
        _reset_state()


def test_priority_can_be_disabled_by_env(monkeypatch) -> None:
    _reset_state()
    clock = _FakeClock()
    _install_fake_clock(monkeypatch, clock)
    monkeypatch.setenv("DANK_INTERACTION_PRIORITY_ENABLED", "0")
    try:
        discord_api_safety.note_interaction_activity()
        started = clock.now
        asyncio.run(
            discord_api_safety.reserve_recovery_discord_rest_requests(
                1,
                label="priority disabled test",
            )
        )
        assert clock.now == started
        snapshot = discord_api_safety.recovery_discord_rest_budget_snapshot()
        assert snapshot["interaction_yield_count"] == 0
    finally:
        _reset_state()


def test_storm_interactions_stay_fast_and_recovery_still_completes() -> None:
    """Real-clock end-to-end at the pacing layer: a production-shaped
    recovery storm (3 consumers reserving weight-3 units against a
    60/30s budget) runs while presses arrive; presses must not be delayed
    by recovery, and every recovery unit must still land."""
    _reset_state()
    try:
        discord_api_safety._RECOVERY_REST_LOOP = None

        async def scenario():
            import time as _time

            progress = {"done": 0}

            async def consumer() -> None:
                for _ in range(6):
                    await discord_api_safety.reserve_recovery_discord_rest_requests(
                        3,
                        label="activity history storm test",
                    )
                    await asyncio.sleep(0.02)
                    progress["done"] += 1

            async def press() -> float:
                started = _time.monotonic()
                async with discord_api_safety.interaction_activity_guard():
                    await asyncio.sleep(0.01)
                    await asyncio.sleep(0.02)
                return (_time.monotonic() - started) * 1000.0

            storm = [asyncio.create_task(consumer()) for _ in range(3)]
            latencies: list[float] = []
            for _ in range(6):
                latencies.append(await press())
                await asyncio.sleep(0.1)
            await asyncio.gather(*storm)
            return latencies, progress["done"]

        # Budget: the production value (60/30s). 3 consumers x 6 units x
        # weight 3 = 54 units fits inside one window, so the test exercises
        # the yield path and consumer contention without waiting out a
        # full 30s pacing window.
        original_budget = discord_api_safety._recovery_rest_budget_per_30s
        discord_api_safety._recovery_rest_budget_per_30s = lambda: 60
        try:
            latencies, done = asyncio.run(scenario())
            # Snapshot while the scenario's budget is still the one in
            # force, so the envelope check compares like with like.
            snapshot = discord_api_safety.recovery_discord_rest_budget_snapshot()
        finally:
            discord_api_safety._recovery_rest_budget_per_30s = original_budget
        assert done == 18
        # Presses kept their no-storm shape (tens of ms), nowhere near the
        # 2.5s watchdog window the incident presses crossed.
        assert max(latencies) < 500.0
        assert snapshot["budget_per_30s"] == 60
        assert snapshot["reserved_in_window"] <= snapshot["budget_per_30s"]
    finally:
        _reset_state()


# ---------------------------------------------------------------------------
# Ingress hook: the installed component runtime stamps every interaction.
# ---------------------------------------------------------------------------


class _Obj:
    def __init__(self, **values) -> None:
        self.__dict__.update(values)


class _FakeResponse:
    def __init__(self) -> None:
        self.done = True

    def is_done(self) -> bool:
        return self.done


class _FakeInteraction:
    def __init__(self) -> None:
        self.id = 223456789012345679
        self.guild = _Obj(id=111)
        self.channel = _Obj(id=222)
        self.user = _Obj(id=333)
        self.message = _Obj(
            id=444,
            author=_Obj(id=999),
            flags=_Obj(ephemeral=False),
        )
        self.data = {"custom_id": "dank:test:priority", "component_type": 2}
        self.type = guard.discord.InteractionType.component
        self.application_id = 999
        self.created_at = datetime.now(timezone.utc)
        self.response = _FakeResponse()
        self.followup = _Obj()


class _FakeBot:
    def __init__(self) -> None:
        self.listeners: dict[str, object] = {}
        self.persistent_views: list = []
        self.user = _Obj(id=999)
        self.application_id = 999
        self._connection = _Obj(
            _view_store=_Obj(
                _views={444: {(2, "dank:test:priority"): object()}},
                _dynamic_items={},
            )
        )

    def add_listener(self, callback, name: str) -> None:
        self.listeners[name] = callback


def test_component_listener_stamps_interaction_activity(monkeypatch) -> None:
    _reset_state()
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_INSTALLED", False)
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_READY_LOGGED", False)
    from stoney_verify import press_answer

    monkeypatch.setattr(press_answer, "PRESS_ANSWER_GRACE_SECONDS", 0.01)
    press_answer.clear_press_answer_records()
    bot = _FakeBot()
    try:
        assert guard.install_component_interaction_runtime(bot) is True
        listener = bot.listeners["on_interaction"]
        assert discord_api_safety._INTERACTION_INFLIGHT == 0
        assert discord_api_safety._INTERACTION_LAST_ACTIVITY_AT == 0.0

        async def run() -> None:
            await listener(_FakeInteraction())
            # Let the press-answer tracker finish its (shortened) grace.
            await asyncio.sleep(0.05)

        asyncio.run(run())

        # The press was stamped, and the in-flight marker was released.
        assert discord_api_safety._INTERACTION_LAST_ACTIVITY_AT > 0.0
        assert discord_api_safety._INTERACTION_INFLIGHT == 0
        assert discord_api_safety.interaction_traffic_active() is True
    finally:
        _reset_state()
