"""Deepening Slice 5 (2026-12-31): analytics depth.

Covers: member rollup from author-tagged events (unknown authors
excluded), top-members summary, channel history, the hour x weekday
heatmap, the new panel ranges + More Views structure, and the REAL
registry route -> open_analytics_panel chain (PR #1019 pattern — the
opener is never mocked, only the storage layer).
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

from stoney_verify import analytics_service as svc  # noqa: E402
from stoney_verify.commands_ext import public_analytics as panel  # noqa: E402

DAY = date(2026, 12, 30)  # a Wednesday


def _msg(channel=10, user=0, hour=5):
    return {"channel_id": channel, "kind": "message", "hour": hour, "user_id": user}


# --- member rollup -----------------------------------------------------------------

def test_aggregate_counts_members_only_when_author_known():
    rollup = svc.aggregate_events([_msg(user=42), _msg(user=42), _msg(user=7), _msg(user=0)])
    assert rollup.members == {42: 2, 7: 1}
    assert rollup.daily[10]["messages"] == 4  # channel totals count every message


def test_event_from_message_carries_author():
    when = datetime(2026, 12, 30, 5, 30, tzinfo=timezone.utc)
    event = svc.event_from_message(1, 111, 10, when, user_id=42)
    assert event.user_id == 42
    assert svc.event_from_message(1, 111, 10, when).user_id == 0


def test_summarize_members_orders_and_limits():
    rows = [
        {"day": DAY, "user_id": 7, "messages": 3},
        {"day": DAY, "user_id": 42, "messages": 9},
        {"day": DAY, "user_id": 7, "messages": 4},
        {"day": DAY, "user_id": 0, "messages": 100},
    ]
    top = svc.summarize_members(rows, limit=2)
    assert top == ((42, 9), (7, 7))
    assert svc.summarize_members([]) == ()


# --- channel history -----------------------------------------------------------------

def test_channel_history_totals_best_day_and_recent():
    daily = [
        {"day": date(2026, 12, 29), "channel_id": 10, "messages": 5, "joins": 0, "leaves": 0},
        {"day": date(2026, 12, 30), "channel_id": 10, "messages": 12, "joins": 0, "leaves": 0},
        {"day": date(2026, 12, 30), "channel_id": 11, "messages": 99, "joins": 0, "leaves": 0},
    ]
    history = svc.channel_history(daily, 10, today=DAY)
    assert history["total"] == 17
    assert history["active_days"] == 2
    assert history["best_day"] == DAY and history["best_count"] == 12
    assert history["recent"][-1] == (DAY, 12)
    assert history["recent"][-2] == (date(2026, 12, 29), 5)
    assert len(history["recent"]) == 7
    assert svc.channel_history(daily, 999, today=DAY)["total"] == 0


# --- heatmap ---------------------------------------------------------------------------

def test_heatmap_grid_places_hours_by_weekday():
    rows = [
        {"day": date(2026, 12, 28), "hour": 3, "messages": 4},   # Monday
        {"day": date(2026, 12, 30), "hour": 3, "messages": 6},   # Wednesday
        {"day": date(2026, 12, 30), "hour": 3, "messages": 1},
    ]
    grid = svc.heatmap_grid(rows)
    assert grid[0][3] == 4
    assert grid[2][3] == 7
    assert sum(sum(r) for r in grid) == 11


def test_render_heatmap_has_seven_weekday_rows():
    text = svc.render_heatmap([{"day": DAY, "hour": 5, "messages": 10}])
    lines = text.splitlines()
    assert len(lines) == 8  # header + 7 weekdays
    assert lines[1].startswith("Mon") and lines[7].startswith("Sun")
    assert "█" in lines[3]  # Wednesday (DAY) peak hour renders fullest


# --- panel structure ---------------------------------------------------------------------

def test_panel_views_within_mobile_button_limit():
    assert len(panel.AnalyticsPanelView(owner_id=1)._children) <= 9
    assert len(panel.AnalyticsMoreView(owner_id=1)._children) <= 9
    labels = {c.label for c in panel.AnalyticsPanelView(owner_id=1)._children}
    assert {"Last 90 Days", "Last Year", "All Time", "More Views"} <= labels
    more = {c.label for c in panel.AnalyticsMoreView(owner_id=1)._children}
    assert {"Top Members", "Channel History", "Heatmap"} <= more


def test_top_members_embed_empty_is_honest():
    guild = SimpleNamespace(name="G")
    embed = panel._top_members_embed(guild, [])
    assert "started with the latest" in embed.description
    embed = panel._top_members_embed(guild, [{"day": DAY, "user_id": 42, "messages": 3}])
    assert "<@42>" in embed.description and "3 messages" in embed.description


def test_channel_history_embed_plain_words():
    guild = SimpleNamespace(name="G", get_channel=lambda cid: SimpleNamespace(name="general"))
    daily = [{"day": DAY, "channel_id": 10, "messages": 4, "joins": 0, "leaves": 0}]
    embed = panel._channel_history_embed(guild, daily, 10)
    assert "#general" in embed.description and "4 messages" in embed.description
    empty = panel._channel_history_embed(guild, daily, 999)
    assert "no counted messages" in empty.description


# --- real route -> opener chain ------------------------------------------------------------

class _Response:
    def __init__(self):
        self.done = False
        self.sent = []

    def is_done(self):
        return self.done

    async def send_message(self, **kwargs):
        self.done = True
        self.sent.append(kwargs)


def _interaction(guild_id=1514374173517152418):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "The 420 Lobby"
    interaction = SimpleNamespace(
        guild=guild, user=SimpleNamespace(id=777), response=_Response(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    return interaction


def test_real_route_opens_analytics_panel(monkeypatch):
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    async def fake_rollup(guild_id):
        return None

    async def fake_fetch(guild_id, *, days):
        return ([], [])

    monkeypatch.setattr(panel, "rollup_recent", fake_rollup)
    monkeypatch.setattr(panel, "fetch_window", fake_fetch)

    interaction = _interaction()
    asyncio.run(surface._route_feature(interaction, "analytics"))
    sent = interaction.response.sent
    assert sent and isinstance(sent[0].get("embed"), discord.Embed)
    assert isinstance(sent[0].get("view"), panel.AnalyticsPanelView)
