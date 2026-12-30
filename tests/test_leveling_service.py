from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from stoney_verify import leveling_service as svc

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


# --- level curve boundaries -------------------------------------------------

@pytest.mark.parametrize("xp,level", [
    (0, 1), (99, 1), (100, 2), (299, 2), (300, 3), (599, 3), (600, 4),
    (999, 4), (1000, 5),
])
def test_level_curve_boundaries(xp, level):
    assert svc.level_for_xp(xp) == level
    assert svc.xp_for_level(level) <= xp
    if level > 1:
        assert svc.xp_for_level(level - 1) < xp or xp == svc.xp_for_level(level)


def test_xp_for_level_values():
    assert svc.xp_for_level(1) == 0
    assert svc.xp_for_level(2) == 100
    assert svc.xp_for_level(3) == 300
    assert svc.xp_for_level(4) == 600


def test_level_progress():
    assert svc.level_progress(150) == (2, 50, 200)


# --- award + cooldown anti-farm ----------------------------------------------

def test_first_award():
    result = svc.apply_award(xp=0, last_award_at=None, opted_out=False, amount=20, now=NOW)
    assert result.awarded and result.xp == 20 and result.new_level == 1


def test_cooldown_blocks_second_award():
    result = svc.apply_award(
        xp=20, last_award_at=NOW, opted_out=False, amount=20,
        now=NOW + timedelta(seconds=svc.COOLDOWN_SECONDS - 1),
    )
    assert not result.awarded and result.xp == 20


def test_award_after_cooldown_and_level_up():
    result = svc.apply_award(
        xp=90, last_award_at=NOW, opted_out=False, amount=20,
        now=NOW + timedelta(seconds=svc.COOLDOWN_SECONDS),
    )
    assert result.awarded and result.xp == 110
    assert result.old_level == 1 and result.new_level == 2


def test_opted_out_gets_nothing():
    result = svc.apply_award(xp=0, last_award_at=None, opted_out=True, amount=20, now=NOW)
    assert not result.awarded and result.xp == 0


def test_amount_out_of_range_rejected():
    with pytest.raises(ValueError):
        svc.apply_award(xp=0, last_award_at=None, opted_out=False, amount=500, now=NOW)


# --- storage-backed award (fake row seams) ------------------------------------

class FakeStore:
    def __init__(self):
        self.rows = {}

    def fetch(self, guild_id, user_id, *, for_update=False):
        row = self.rows.get((guild_id, user_id))
        return dict(row) if row else None

    def save(self, guild_id, user_id, *, xp, last_award_at, opted_out):
        self.rows[(guild_id, user_id)] = {
            "xp": xp, "last_award_at": last_award_at, "opted_out": opted_out,
        }


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(svc, "_fetch_row_sync", fake.fetch)
    monkeypatch.setattr(svc, "_save_row_sync", fake.save)
    return fake


def test_award_sync_cooldown_end_to_end(store):
    first = svc.award_message_xp_sync(111, 222, amount=25, now=NOW)
    second = svc.award_message_xp_sync(111, 222, amount=25, now=NOW + timedelta(seconds=30))
    third = svc.award_message_xp_sync(111, 222, amount=25, now=NOW + timedelta(seconds=61))
    assert first.awarded and not second.awarded and third.awarded
    assert store.rows[(111, 222)]["xp"] == 50


def test_disabled_guild_no_award(store, monkeypatch):
    """The runtime must not award when the guild setting is off."""
    import asyncio

    from stoney_verify import leveling_runtime

    class FakeAuthor:
        id = 222
        bot = False

    class FakeGuild:
        id = 111

    class FakeMessage:
        guild = FakeGuild()
        author = FakeAuthor()
        content = "hello"

    calls = []

    async def fake_award(*a, **k):
        calls.append(a)
        raise AssertionError("must not be called for a disabled guild")

    monkeypatch.setattr(leveling_runtime, "get_guild_config", _disabled_config)
    monkeypatch.setattr(leveling_runtime, "award_message_xp", fake_award)
    asyncio.run(leveling_runtime.on_message(FakeMessage()))
    assert calls == []


async def _disabled_config(guild_id):
    return {svc.SETTINGS_KEY: {"enabled": False, "rewards": {}}}


# --- role reward selection ------------------------------------------------------

def test_rewards_due_only_for_crossed_levels():
    rewards = {2: 9001, 3: 9002, 5: 9003}
    assert svc.rewards_due(1, 3, rewards) == [(2, 9001), (3, 9002)]
    assert svc.rewards_due(3, 3, rewards) == []
    assert svc.rewards_due(4, 6, rewards) == [(5, 9003)]


def test_role_grant_blocker_hierarchy():
    from types import SimpleNamespace

    from stoney_verify.leveling_runtime import role_grant_blocker

    class TopRole:
        def __gt__(self, other):
            return True

    class LowTopRole:
        def __gt__(self, other):
            return False

    normal = SimpleNamespace(id=556, managed=False)
    guild = SimpleNamespace(id=111, me=SimpleNamespace(top_role=TopRole()))
    # @everyone (id == guild id) is blocked
    assert role_grant_blocker(guild, SimpleNamespace(id=111, managed=False)) is not None
    assert role_grant_blocker(guild, SimpleNamespace(id=555, managed=True)) is not None
    assert role_grant_blocker(guild, normal) is None
    assert role_grant_blocker(guild, None) is not None
    low_guild = SimpleNamespace(id=111, me=SimpleNamespace(top_role=LowTopRole()))
    assert role_grant_blocker(low_guild, normal) is not None


# --- leaderboard ordering --------------------------------------------------------

def test_leaderboard_ordering_and_ties():
    rows = [
        {"user_id": 30, "xp": 100},
        {"user_id": 10, "xp": 300},
        {"user_id": 20, "xp": 100},
    ]
    ordered = svc.sort_leaderboard(rows)
    assert [r["user_id"] for r in ordered] == [10, 20, 30]


# --- settings ---------------------------------------------------------------------

def test_settings_default_off_and_parse():
    assert svc.settings_from_config({}).enabled is False
    assert svc.settings_from_config(None).enabled is False
    parsed = svc.parse_settings({"enabled": True, "rewards": {"2": 42, "bad": 1, "3": -5}})
    assert parsed.enabled is True and parsed.rewards == {2: 42}
    assert svc.parse_settings(svc.settings_payload(parsed)) == parsed
