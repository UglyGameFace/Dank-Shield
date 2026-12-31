"""Deepening Slice 6 (2026-12-31): voice sweep.

Covers: the shared voice tracker (whole-minute credits, remainder
kept, switch/leave flushing), voice XP settings + the cooldown-free
voice award (message stamp preserved), reward-role sync maths
(stack / replace / remove-on-drop), weekly week maths + winners
claim, analytics voice summaries, panel structure, and the REAL
route -> opener chains for both touched panels (PR #1019 pattern —
openers never mocked, only the storage layer).
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from stoney_verify import analytics_service as asvc  # noqa: E402
from stoney_verify import leveling_service as svc  # noqa: E402
from stoney_verify.commands_ext import public_analytics as apanel  # noqa: E402
from stoney_verify.commands_ext import public_leveling as lpanel  # noqa: E402
from stoney_verify.voice_activity_service import VoiceTracker  # noqa: E402


# --- tracker -----------------------------------------------------------------

def test_tracker_credits_whole_minutes_and_keeps_remainder():
    tracker = VoiceTracker()
    tracker.join(1, 10, 100, now=1000.0)
    credits = tracker.sweep(now=1000.0 + 150)  # 2m30s in voice
    assert len(credits) == 1 and credits[0].minutes == 2 and credits[0].channel_id == 100
    credits = tracker.sweep(now=1000.0 + 179)  # 59s since the credit point: nothing new
    assert credits == []
    credits = tracker.sweep(now=1000.0 + 185)  # crosses the third whole minute
    assert len(credits) == 1 and credits[0].minutes == 1


def test_tracker_leave_flushes_and_switch_credits_old_channel():
    tracker = VoiceTracker()
    tracker.join(1, 10, 100, now=0.0)
    credit = tracker.switch(1, 10, 200, now=130.0)
    assert credit is not None and credit.minutes == 2 and credit.channel_id == 100
    credit = tracker.leave(1, 10, now=200.0)
    assert credit is not None and credit.minutes == 1 and credit.channel_id == 200
    assert tracker.leave(1, 10, now=500.0) is None
    assert tracker.sweep(now=9999.0) == []


def test_tracker_sessions_are_per_guild_and_user():
    tracker = VoiceTracker()
    tracker.join(1, 10, 100, now=0.0)
    tracker.join(2, 10, 300, now=0.0)
    credits = tracker.sweep(now=120.0)
    assert {(c.guild_id, c.channel_id, c.minutes) for c in credits} == {(1, 100, 2), (2, 300, 2)}


# --- settings -------------------------------------------------------------------

def test_settings_voice_fields_default_and_roundtrip():
    old = svc.parse_settings({"enabled": True, "rewards": {}})
    assert old.voice_xp_per_minute == 5 and old.reward_mode == "stack" and old.remove_rewards_on_drop is False
    custom = svc.parse_settings({
        "enabled": True, "rewards": {}, "voice_xp_per_minute": 0,
        "reward_mode": "replace", "remove_rewards_on_drop": True,
    })
    assert custom.voice_xp_per_minute == 0 and custom.reward_mode == "replace" and custom.remove_rewards_on_drop is True
    assert svc.parse_settings(svc.settings_payload(custom)) == custom
    assert svc.parse_settings({"voice_xp_per_minute": 999}).voice_xp_per_minute == 100
    assert svc.parse_settings({"reward_mode": "bogus"}).reward_mode == "stack"


# --- reward role sync maths -------------------------------------------------------

REWARDS = {5: 500, 10: 1000, 20: 2000}


def _settings(mode="stack", drop=False):
    return svc.LevelingSettings(enabled=True, rewards=dict(REWARDS), reward_mode=mode, remove_rewards_on_drop=drop)


def test_reward_roles_stack_vs_replace():
    assert svc.reward_roles_for_level(12, REWARDS, "stack") == {500, 1000}
    assert svc.reward_roles_for_level(12, REWARDS, "replace") == {1000}
    assert svc.reward_roles_for_level(3, REWARDS, "replace") == set()


def test_reward_changes_stack_keeps_roles_on_drop_by_default():
    add, remove = svc.reward_role_changes([500, 1000], 7, _settings())
    assert add == set() and remove == set()  # level dropped 10 -> 7, stack keeps by default


def test_reward_changes_stack_remove_on_drop_takes_back():
    add, remove = svc.reward_role_changes([500, 1000], 7, _settings(drop=True))
    assert add == set() and remove == {1000}


def test_reward_changes_replace_always_syncs():
    add, remove = svc.reward_role_changes([500], 12, _settings(mode="replace"))
    assert add == {1000} and remove == {500}
    add, remove = svc.reward_role_changes([500, 1000], 7, _settings(mode="replace"))
    assert add == set() and remove == {1000}


def test_reward_changes_never_touch_unrelated_roles():
    add, remove = svc.reward_role_changes([9999], 25, _settings(mode="replace"))
    assert remove == set() and add == {2000}


# --- voice award ---------------------------------------------------------------------

class FakeStore:
    def __init__(self):
        self.rows = {}

    def fetch(self, guild_id, user_id, *, for_update=False):
        row = self.rows.get((guild_id, user_id))
        return dict(row) if row else None

    def save(self, guild_id, user_id, *, xp, last_award_at, opted_out):
        self.rows[(guild_id, user_id)] = {"xp": xp, "last_award_at": last_award_at, "opted_out": opted_out}


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(svc, "_fetch_row_sync", fake.fetch)
    monkeypatch.setattr(svc, "_save_row_sync", fake.save)
    return fake


def test_voice_award_ignores_message_cooldown_and_preserves_stamp(store):
    stamp = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
    store.rows[(1, 10)] = {"xp": 90, "last_award_at": stamp, "opted_out": False}
    result = svc.award_voice_xp_sync(1, 10, amount=10, now=stamp)  # same instant as last chat award
    assert result.awarded and result.xp == 100 and result.new_level == 2 and result.amount == 10
    assert store.rows[(1, 10)]["last_award_at"] == stamp  # message stamp untouched


def test_voice_award_respects_opt_out_and_zero(store):
    store.rows[(1, 10)] = {"xp": 0, "last_award_at": None, "opted_out": True}
    assert svc.award_voice_xp_sync(1, 10, amount=10).awarded is False
    store.rows[(1, 10)]["opted_out"] = False
    assert svc.award_voice_xp_sync(1, 10, amount=0).awarded is False


# --- weekly -----------------------------------------------------------------------------

def test_week_start_for_is_monday():
    assert svc.week_start_for(date(2026, 12, 31)) == date(2026, 12, 28)  # Thursday -> Monday
    assert svc.week_start_for(date(2026, 12, 28)) == date(2026, 12, 28)
    assert svc.week_start_for(date(2027, 1, 3)) == date(2026, 12, 28)  # Sunday


class _FakeCursor:
    def __init__(self, harness):
        self.harness = harness
        self.rowcount = 0
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.harness["sql"].append(sql)
        if "insert into public.dank_leveling_weekly_posts" in sql:
            self.rowcount = self.harness["claim_rowcount"]
        if "select user_id, xp_gained" in sql:
            self._rows = self.harness["weekly_rows"]

    def fetchall(self):
        return list(self._rows)


class _FakeDb:
    def __init__(self, harness):
        self.harness = harness

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self.harness)


@pytest.fixture()
def harness(monkeypatch):
    state = {"sql": [], "claim_rowcount": 1, "weekly_rows": [(42, 300), (7, 120)]}
    monkeypatch.setattr(svc, "_connect", lambda: _FakeDb(state))
    return state


def test_claim_weekly_post_true_only_once(harness):
    assert svc.claim_weekly_post_sync(1, date(2026, 12, 28)) is True
    harness["claim_rowcount"] = 0
    assert svc.claim_weekly_post_sync(1, date(2026, 12, 28)) is False


def test_record_weekly_gain_skips_non_positive(harness):
    svc.record_weekly_gain_sync(1, 10, amount=0, day=date(2026, 12, 31))
    assert harness["sql"] == []
    svc.record_weekly_gain_sync(1, 10, amount=25, day=date(2026, 12, 31))
    assert len(harness["sql"]) == 1 and "on conflict" in harness["sql"][0]


def test_weekly_leaderboard_ranks_rows(harness):
    rows = svc.weekly_leaderboard_sync(1, week_start=date(2026, 12, 28), limit=10)
    assert rows == [
        {"user_id": 42, "xp_gained": 300, "rank": 1},
        {"user_id": 7, "xp_gained": 120, "rank": 2},
    ]


# --- analytics voice -----------------------------------------------------------------------

def test_summarize_voice_totals_and_tops():
    rows = [
        {"day": date(2026, 12, 30), "channel_id": 100, "user_id": 7, "minutes": 30},
        {"day": date(2026, 12, 30), "channel_id": 100, "user_id": 42, "minutes": 45},
        {"day": date(2026, 12, 31), "channel_id": 200, "user_id": 42, "minutes": 15},
    ]
    summary = asvc.summarize_voice(rows)
    assert summary["total_minutes"] == 90
    assert summary["top_channel"] == (100, 75)
    assert summary["top_member"] == (42, 60)
    assert summary["active_members"] == 2
    assert asvc.summarize_voice([])["total_minutes"] == 0


def test_voice_embed_plain_words():
    guild = SimpleNamespace(name="G", get_channel=lambda cid: SimpleNamespace(name="lounge"))
    embed = apanel._voice_embed(guild, [{"day": date(2026, 12, 30), "channel_id": 100, "user_id": 42, "minutes": 90}])
    assert "1h 30m" in embed.description and "#lounge" in embed.description and "<@42>" in embed.description
    empty = apanel._voice_embed(guild, [])
    assert "No voice time counted yet" in empty.description
    assert "not tracked" not in apanel._base_embed(guild).footer.text


# --- panel structure ----------------------------------------------------------------------------

def test_panels_within_mobile_button_limit():
    assert len(lpanel.LevelingPanelView(owner_id=1)._children) <= 9
    assert len(lpanel.VoiceRewardsView(owner_id=1)._children) <= 9
    assert len(apanel.AnalyticsMoreView(owner_id=1)._children) <= 9
    labels = {c.label for c in lpanel.LevelingPanelView(owner_id=1)._children}
    assert "Weekly Leaderboard" in labels
    more = {c.label for c in apanel.AnalyticsMoreView(owner_id=1)._children}
    assert "Voice Time" in more


def test_weekly_embed_shows_race_and_winners():
    guild = SimpleNamespace(name="G", get_member=lambda uid: SimpleNamespace(display_name=f"M{uid}"))
    embed = lpanel._weekly_embed(
        guild,
        [{"user_id": 42, "xp_gained": 300, "rank": 1}],
        [{"user_id": 7, "xp_gained": 120, "rank": 1}],
    )
    # Rows name members with mention markup (clickable usernames),
    # never the old display-name/raw-ID rendering.
    assert "<@42>" in embed.description and "300 XP" in embed.description
    assert embed.fields and "<@7>" in embed.fields[0].value


# --- real route -> opener chains -------------------------------------------------------------------

class _Response:
    def __init__(self):
        self.done = False
        self.sent = []

    def is_done(self):
        return self.done

    async def send_message(self, **kwargs):
        self.done = True
        self.sent.append(kwargs)


def _interaction():
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1514374173517152418
    guild.name = "The 420 Lobby"
    guild.channels = []
    return SimpleNamespace(
        guild=guild, user=SimpleNamespace(id=777), response=_Response(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_real_route_opens_levels_panel_with_weekly_button(monkeypatch):
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    async def fake_config(guild_id):
        return {}

    monkeypatch.setattr(lpanel, "get_guild_config", fake_config)
    interaction = _interaction()
    asyncio.run(surface._route_feature(interaction, "levels"))
    sent = interaction.response.sent
    assert sent and isinstance(sent[0].get("embed"), discord.Embed)
    view = sent[0].get("view")
    assert isinstance(view, lpanel.LevelingPanelView)
    assert "Weekly Leaderboard" in {c.label for c in view._children}


def test_real_route_opens_analytics_panel_voice_ready(monkeypatch):
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    async def fake_rollup(guild_id):
        return None

    async def fake_fetch(guild_id, *, days):
        return ([], [])

    monkeypatch.setattr(apanel, "rollup_recent", fake_rollup)
    monkeypatch.setattr(apanel, "fetch_window", fake_fetch)
    interaction = _interaction()
    asyncio.run(surface._route_feature(interaction, "analytics"))
    sent = interaction.response.sent
    assert sent and isinstance(sent[0].get("view"), apanel.AnalyticsPanelView)
    assert "Voice time is counted" in sent[0]["embed"].footer.text
