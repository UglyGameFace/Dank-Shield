from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from stoney_verify import analytics_service as svc
from stoney_verify import analytics_runtime as runtime

DAY = date(2026, 12, 30)
NOW = datetime(2026, 12, 30, 15, 30, tzinfo=timezone.utc)


def _msg(channel=10, hour=15):
    return {"channel_id": channel, "kind": "message", "hour": hour}


def _member(kind):
    return {"channel_id": 0, "kind": kind, "hour": 15}


# --- aggregate math ------------------------------------------------------------

def test_aggregate_counts_messages_per_channel_and_hour():
    rollup = svc.aggregate_events([_msg(10), _msg(10), _msg(20), _msg(10, hour=16)])
    assert rollup.daily[10]["messages"] == 3
    assert rollup.daily[20]["messages"] == 1
    assert rollup.hourly == {15: 3, 16: 1}


def test_aggregate_counts_joins_and_leaves_on_guild_row():
    rollup = svc.aggregate_events([_member("join"), _member("join"), _member("leave"), _msg(10)])
    assert rollup.daily[0]["joins"] == 2
    assert rollup.daily[0]["leaves"] == 1
    assert rollup.daily[0]["messages"] == 0


def test_event_keys_are_stable_and_unique_per_event():
    assert svc.message_event_key(123) == svc.message_event_key(123)
    assert svc.message_event_key(123) != svc.message_event_key(124)
    join_a = svc.event_from_member("join", 1, 2, NOW)
    join_b = svc.event_from_member("join", 1, 2, NOW)
    assert join_a.event_key == join_b.event_key  # same delivery dedupes
    assert join_a.day == DAY and join_a.channel_id == 0


def test_event_from_message_uses_utc_day_and_hour():
    event = svc.event_from_message(99, 1, 10, NOW)
    assert (event.kind, event.day, event.hour, event.channel_id) == ("message", DAY, 15, 10)


# --- summary math ----------------------------------------------------------------

def _daily_rows():
    return [
        {"day": DAY - timedelta(days=1), "channel_id": 10, "messages": 40, "joins": 0, "leaves": 0},
        {"day": DAY, "channel_id": 10, "messages": 50, "joins": 0, "leaves": 0},
        {"day": DAY, "channel_id": 20, "messages": 10, "joins": 0, "leaves": 0},
        {"day": DAY, "channel_id": 0, "messages": 0, "joins": 12, "leaves": 5},
    ]


def test_summarize_totals_growth_and_top_channels():
    summary = svc.summarize(_daily_rows(), [{"day": DAY, "hour": 15, "messages": 9}, {"day": DAY, "hour": 3, "messages": 2}])
    assert summary.has_data and summary.days_with_data == 2
    assert summary.total_messages == 100
    assert summary.joins == 12 and summary.leaves == 5 and summary.net_growth == 7
    assert summary.top_channels[0] == (10, 90)
    assert summary.busiest_hour == 15
    assert summary.busiest_weekday == DAY.strftime("%A")  # DAY carries 60 messages vs 40 the day before


def test_summarize_empty_is_no_data_not_zeros():
    summary = svc.summarize([], [])
    assert summary.has_data is False and summary.total_messages == 0 and summary.busiest_hour is None


def test_dead_channels_flags_quiet_and_never_active():
    rows = [
        {"day": DAY, "channel_id": 10, "messages": 3, "joins": 0, "leaves": 0},
        {"day": DAY - timedelta(days=20), "channel_id": 20, "messages": 5, "joins": 0, "leaves": 0},
    ]
    dead = svc.dead_channels([10, 20, 30], rows, today=DAY, quiet_days=7)
    assert dead == [20, 30]


def test_daily_csv_shape():
    text = svc.daily_csv(_daily_rows())
    lines = text.strip().splitlines()
    assert lines[0] == "day,channel_id,messages,joins,leaves"
    assert f"{DAY},0,0,12,5" in lines
    assert f"{DAY},10,50,0,0" in lines


def test_format_hour_plain_english():
    assert svc.format_hour(0) == "12 AM"
    assert svc.format_hour(12) == "12 PM"
    assert svc.format_hour(13) == "1 PM"


# --- rollup idempotency (in-memory store seams) -----------------------------------

class FakeStore:
    """In-memory stand-in for the events ledger + aggregate tables."""

    def __init__(self):
        self.events: dict[tuple, list[dict]] = {}
        self.daily: dict[tuple, dict] = {}
        self.hourly: dict[tuple, dict] = {}

    def fetch_events(self, guild_id, day):
        return list(self.events.get((guild_id, day), []))

    def replace_day(self, guild_id, day, rollup):
        self.daily = {k: v for k, v in self.daily.items() if k[:2] != (guild_id, day)}
        self.hourly = {k: v for k, v in self.hourly.items() if k[:2] != (guild_id, day)}
        for channel_id, counts in rollup.daily.items():
            self.daily[(guild_id, day, channel_id)] = dict(counts)
        for hour, messages in rollup.hourly.items():
            self.hourly[(guild_id, day, hour)] = {"messages": messages}


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(svc, "_fetch_events_sync", fake.fetch_events)
    monkeypatch.setattr(svc, "_replace_day_sync", fake.replace_day)
    return fake


def test_rollup_rerun_changes_nothing_twice(store):
    store.events[(111, DAY)] = [_msg(10), _msg(10), _member("join")]
    assert svc.rollup_day_sync(111, DAY) == 3
    first_daily, first_hourly = dict(store.daily), dict(store.hourly)
    assert svc.rollup_day_sync(111, DAY) == 3
    assert store.daily == first_daily and store.hourly == first_hourly
    assert store.daily[(111, DAY, 10)]["messages"] == 2
    assert store.daily[(111, DAY, 0)]["joins"] == 1


def test_rollup_after_new_events_replaces_not_doubles(store):
    store.events[(111, DAY)] = [_msg(10)]
    svc.rollup_day_sync(111, DAY)
    store.events[(111, DAY)].append(_msg(10))
    svc.rollup_day_sync(111, DAY)
    assert store.daily[(111, DAY, 10)]["messages"] == 2  # absolute, not 1 + 2


def test_rollup_empty_day_leaves_existing_rows_untouched(store):
    store.daily[(111, DAY, 10)] = {"messages": 7, "joins": 0, "leaves": 0}
    assert svc.rollup_day_sync(111, DAY) == 0
    assert store.daily[(111, DAY, 10)]["messages"] == 7


# --- runtime listeners --------------------------------------------------------------

def test_runtime_message_listener_records_non_bot_guild_message(monkeypatch):
    recorded = []

    async def fake_record(event):
        recorded.append(event)
        return True

    monkeypatch.setattr(runtime, "record_event", fake_record)

    class Author:
        bot = False
        id = 5

    class Channel:
        id = 10

    class Guild:
        id = 111

    class Message:
        id = 999
        guild = Guild()
        author = Author()
        channel = Channel()
        created_at = NOW

    asyncio.run(runtime.on_message(Message()))
    assert len(recorded) == 1
    assert recorded[0].event_key == "m:999" and recorded[0].channel_id == 10
    assert 111 in runtime._dirty_guilds
    runtime._dirty_guilds.discard(111)


def test_runtime_ignores_bot_and_dm_messages(monkeypatch):
    recorded = []

    async def fake_record(event):
        recorded.append(event)
        return True

    monkeypatch.setattr(runtime, "record_event", fake_record)

    class BotAuthor:
        bot = True
        id = 5

    class Guild:
        id = 111

    class BotMessage:
        id = 1
        guild = Guild()
        author = BotAuthor()
        channel = type("C", (), {"id": 10})()
        created_at = NOW

    class DMMessage:
        id = 2
        guild = None
        author = type("A", (), {"bot": False, "id": 5})()
        channel = type("C", (), {"id": 10})()
        created_at = NOW

    asyncio.run(runtime.on_message(BotMessage()))
    asyncio.run(runtime.on_message(DMMessage()))
    assert recorded == []


# --- panel empty state + button limit -------------------------------------------------

def test_panel_empty_state_says_not_enough_data():
    from stoney_verify.commands_ext.public_analytics import _overview_embed

    embed = _overview_embed(object(), [], [], 30)
    assert svc.EMPTY_STATE_TEXT in (embed.description or "")
    assert "backfilled" in (embed.footer.text or "")


def test_panel_storage_not_ready_is_plain():
    from stoney_verify.commands_ext.public_analytics import _not_ready_embed

    embed = _not_ready_embed(object())
    assert "not ready" in (embed.description or "")


def test_panel_view_within_mobile_button_limit():
    from stoney_verify.commands_ext.public_analytics import AnalyticsPanelView

    view = AnalyticsPanelView(owner_id=1)
    assert 0 < len(view.children) <= 9
