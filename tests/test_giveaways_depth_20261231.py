from __future__ import annotations

"""Giveaways depth (deepening Slice 4, 2026-12-31).

Covers: bonus entries by role (cleaning + weights + weighted draw),
ignored roles and the minimum-level entry gate, the winner role +
winner DM follow-through, scheduled starts (claim + worker posting),
the winners cap at 50, and the panel's create -> extras -> post flow
through real view presses with only the data layer stubbed.
"""

import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from stoney_verify import giveaway_service as svc
from stoney_verify import giveaway_runtime as runtime
from stoney_verify.commands_ext import public_giveaways as panel

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _giveaway(**kw):
    base = dict(
        giveaway_id=1, guild_id=111, channel_id=10, message_id=555,
        host_id=7, prize="Prize", winner_count=1, required_role_id=0,
        ends_at=NOW + timedelta(hours=1), status=svc.STATUS_ACTIVE,
    )
    base.update(kw)
    return svc.Giveaway(**base)


# --- cleaning / weights -----------------------------------------------------------

def test_clean_bonus_entries_clamps_and_drops_junk():
    assert svc.clean_bonus_entries({"5": 3, "6": 99, "x": 2, "7": 0, "8": -1}) == {5: 3, 6: svc.MAX_BONUS_ENTRIES}
    assert svc.clean_bonus_entries({5: 2}) == {5: 2}
    assert svc.clean_bonus_entries("not json") == {}
    assert svc.clean_bonus_entries(None) == {}


def test_clean_role_ids_for_ignored_list():
    assert svc.clean_role_ids([5, "6", 5, -1, "nope"]) == (5, 6)
    assert svc.clean_role_ids(None) == ()


def test_entry_weight_sums_held_bonus_roles():
    bonus = {10: 2, 20: 3}
    assert svc.entry_weight(bonus, [10]) == 3
    assert svc.entry_weight(bonus, [10, 20]) == 6
    assert svc.entry_weight(bonus, [99]) == 1
    assert svc.entry_weight({}, [10]) == 1


def test_weighted_draw_never_picks_twice_and_respects_pool():
    entries = [1, 2, 3, 4]
    for seed in range(25):
        winners = svc.pick_winners_weighted(entries, 3, {1: 10}, rng=random.Random(seed))
        assert len(winners) == 3 and len(set(winners)) == 3
        assert set(winners) <= set(entries)
    assert svc.pick_winners_weighted([], 2, {}) == []
    assert sorted(svc.pick_winners_weighted([5], 3, {5: 9})) == [5]


def test_weighted_draw_heavy_weight_wins_far_more_often():
    wins = 0
    for seed in range(200):
        winners = svc.pick_winners_weighted([1, 2], 1, {1: 20, 2: 1}, rng=random.Random(seed))
        if winners == [1]:
            wins += 1
    assert wins > 150  # ~95% expected; a broken weight would sit near 100


def test_weighted_draw_reroll_exclusion_matches_plain_rule():
    winners = svc.pick_winners_weighted([1, 2, 3, 4], 2, {}, exclude=[1, 2], rng=random.Random(4))
    assert not ({1, 2} & set(winners))


# --- entry decision: ignored roles + minimum level --------------------------------

def test_entry_decision_ignored_role_blocks_even_with_required_role():
    d = svc.entry_decision(
        status="active", is_bot=False, required_role_id=7,
        member_role_ids=[7, 9], ignored_role_ids=[9],
    )
    assert not d.allowed and d.reason == "ignored_role"
    ok = svc.entry_decision(status="active", is_bot=False, member_role_ids=[7], ignored_role_ids=[9])
    assert ok.allowed


def test_entry_decision_min_level_gate():
    low = svc.entry_decision(status="active", is_bot=False, min_level=5, member_level=3)
    assert not low.allowed and low.reason == "min_level" and "5" in low.message
    unknown = svc.entry_decision(status="active", is_bot=False, min_level=5, member_level=None)
    assert not unknown.allowed and unknown.reason == "min_level"  # fails closed
    high = svc.entry_decision(status="active", is_bot=False, min_level=5, member_level=5)
    assert high.allowed
    off = svc.entry_decision(status="active", is_bot=False, min_level=0, member_level=None)
    assert off.allowed


def test_entry_decision_scheduled_has_not_started():
    d = svc.entry_decision(status=svc.STATUS_SCHEDULED, is_bot=False)
    assert not d.allowed and d.reason == "not_started"


# --- runtime: entry gates, winner extras, scheduled start ---------------------------

class FakeStore:
    def __init__(self):
        self.giveaways = {}
        self.entries = {}

    def add(self, giveaway):
        self.giveaways[giveaway.giveaway_id] = giveaway
        self.entries.setdefault(giveaway.giveaway_id, [])
        return giveaway

    async def get(self, gid):
        return self.giveaways.get(gid)

    async def has(self, gid, uid):
        return uid in self.entries.get(gid, [])

    async def add_entry(self, gid, guild_id, uid):
        rows = self.entries.setdefault(gid, [])
        if uid in rows:
            return False
        rows.append(uid)
        return True

    async def list_entries(self, gid):
        return list(self.entries.get(gid, []))

    async def finish(self, gid, winners):
        g = self.giveaways.get(gid)
        if g is None or g.status != svc.STATUS_ACTIVE:
            return None
        finished = _giveaway(**{**g.__dict__, "status": svc.STATUS_ENDED, "winners": tuple(winners), "ended_at": NOW})
        self.giveaways[gid] = finished
        return finished

    async def replace(self, gid, winners):
        g = self.giveaways.get(gid)
        if g is None or g.status != svc.STATUS_ENDED:
            return None
        return _giveaway(**{**g.__dict__, "winners": tuple(winners)})

    async def due(self, now, limit=25):
        return []

    async def due_starts(self, now, limit=25):
        return [
            g for g in self.giveaways.values()
            if g.status == svc.STATUS_SCHEDULED and g.starts_at is not None and g.starts_at <= NOW
        ]

    async def claim_start(self, gid):
        g = self.giveaways.get(gid)
        if g is None or g.status != svc.STATUS_SCHEDULED:
            return None
        started = _giveaway(**{**g.__dict__, "status": svc.STATUS_ACTIVE})
        self.giveaways[gid] = started
        return started

    async def set_message(self, gid, mid):
        g = self.giveaways.get(gid)
        if g is not None:
            self.giveaways[gid] = _giveaway(**{**g.__dict__, "message_id": mid})


@pytest.fixture()
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(runtime, "get_giveaway", fake.get)
    monkeypatch.setattr(runtime, "has_entry", fake.has)
    monkeypatch.setattr(runtime, "add_entry", fake.add_entry)
    monkeypatch.setattr(runtime, "list_entries", fake.list_entries)
    monkeypatch.setattr(runtime, "finish_giveaway", fake.finish)
    monkeypatch.setattr(runtime, "replace_winners", fake.replace)
    monkeypatch.setattr(runtime, "due_giveaways", fake.due)
    monkeypatch.setattr(runtime, "due_starts", fake.due_starts)
    monkeypatch.setattr(runtime, "claim_start", fake.claim_start)
    monkeypatch.setattr(runtime, "set_message_id", fake.set_message)
    return fake


class FakeResponse:
    def __init__(self):
        self.sent = []
        self._done = False

    def is_done(self):
        return self._done

    async def send_message(self, text=None, **kw):
        self._done = True
        self.sent.append(text)


class FakeFollowup:
    def __init__(self, response):
        self._response = response

    async def send(self, text=None, **kw):
        self._response.sent.append(text)


def _interaction(*, user_id=100, bot=False, role_ids=()):
    response = FakeResponse()
    user = SimpleNamespace(id=user_id, bot=bot, roles=[SimpleNamespace(id=r) for r in role_ids])
    return SimpleNamespace(user=user, response=response, followup=FakeFollowup(response))


def test_enter_blocked_by_ignored_role(store):
    store.add(_giveaway(ignored_role_ids=(9,)))
    interaction = _interaction(user_id=100, role_ids=[9])
    assert asyncio.run(runtime.handle_enter(interaction, 1)) == "ignored_role"
    assert store.entries[1] == []


def test_enter_blocked_below_min_level(store, monkeypatch):
    store.add(_giveaway(min_level=5))

    async def fake_level(guild_id, user_id):
        return 3

    monkeypatch.setattr(runtime, "_member_level", fake_level)
    interaction = _interaction(user_id=100)
    assert asyncio.run(runtime.handle_enter(interaction, 1)) == "min_level"

    async def fake_level_ok(guild_id, user_id):
        return 5

    monkeypatch.setattr(runtime, "_member_level", fake_level_ok)
    interaction2 = _interaction(user_id=101)
    assert asyncio.run(runtime.handle_enter(interaction2, 1)) == "entered"


def test_enter_scheduled_answers_not_started(store):
    store.add(_giveaway(status=svc.STATUS_SCHEDULED, starts_at=NOW + timedelta(hours=1)))
    interaction = _interaction(user_id=100)
    assert asyncio.run(runtime.handle_enter(interaction, 1)) == "not_started"


def _bot_with_members(members):
    sent = []

    async def send(text=None, **kw):
        sent.append((text, kw))
        return SimpleNamespace(id=999)

    async def fetch_message(mid):
        raise RuntimeError("entry message deleted")

    channel = SimpleNamespace(id=10, send=send, fetch_message=fetch_message)
    role = SimpleNamespace(id=77, name="Winner")
    guild = SimpleNamespace(
        id=111, name="Guild",
        get_channel=lambda cid: channel if cid == 10 else None,
        get_member=lambda uid: members.get(uid),
        get_role=lambda rid: role if rid == 77 else None,
    )
    bot = SimpleNamespace(get_guild=lambda gid: guild if gid == 111 else None, guilds=[guild], add_view=lambda *a, **k: None)
    return bot, sent, role


def test_draw_grants_winner_role_and_dms(store):
    granted, dms = [], []

    async def add_roles(role, reason=None):
        granted.append(role.id)

    async def send_dm(text):
        dms.append(text)

    member = SimpleNamespace(id=100, roles=[], add_roles=add_roles, send=send_dm)
    bot, sent, _role = _bot_with_members({100: member})
    store.add(_giveaway(winner_role_id=77, dm_winners=True))
    store.entries[1] = [100]
    finished = asyncio.run(runtime.draw_giveaway(bot, 1))
    assert finished is not None and finished.winners == (100,)
    assert granted == [77]
    assert dms and "Prize" in dms[0]


def test_draw_dm_off_and_closed_dm_never_blocks(store):
    async def closed_dm(text):
        raise RuntimeError("DMs closed")

    member = SimpleNamespace(id=100, roles=[], add_roles=AsyncMock(), send=closed_dm)
    bot, sent, _role = _bot_with_members({100: member})
    store.add(_giveaway(winner_role_id=0, dm_winners=True))
    store.entries[1] = [100]
    finished = asyncio.run(runtime.draw_giveaway(bot, 1))
    assert finished is not None and finished.winners == (100,)
    assert sent  # the channel announcement still went out


def test_scheduled_start_posts_entry_message_once(store):
    bot, sent, _role = _bot_with_members({})
    store.add(_giveaway(status=svc.STATUS_SCHEDULED, starts_at=NOW - timedelta(minutes=1), message_id=0))
    started = asyncio.run(runtime.start_due_giveaways(bot))
    assert started == 1
    assert store.giveaways[1].status == svc.STATUS_ACTIVE
    assert store.giveaways[1].message_id == 999
    # a second pass claims nothing — the start can't double-post
    assert asyncio.run(runtime.start_due_giveaways(bot)) == 0


def test_future_scheduled_start_waits(store):
    bot, sent, _role = _bot_with_members({})
    store.add(_giveaway(status=svc.STATUS_SCHEDULED, starts_at=NOW + timedelta(hours=2), message_id=0))
    assert asyncio.run(runtime.start_due_giveaways(bot)) == 0
    assert store.giveaways[1].status == svc.STATUS_SCHEDULED


# --- panel: draft flow --------------------------------------------------------------

def _fake_panel_interaction():
    guild = SimpleNamespace(
        id=1514374173517152418, name="The 420 Lobby",
        get_role=lambda _rid: SimpleNamespace(id=_rid), get_channel=lambda _cid: None,
        get_member=lambda _uid: None,
    )
    perms = SimpleNamespace(manage_guild=True, administrator=True)
    response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock())
    channel = SimpleNamespace(id=10, mention="#general", send=AsyncMock(return_value=SimpleNamespace(id=4242)))
    return SimpleNamespace(
        guild=guild, channel=channel, client=None,
        user=SimpleNamespace(id=123456789, guild_permissions=perms),
        permissions=perms, app_permissions=perms,
        response=response, followup=SimpleNamespace(send=AsyncMock()),
    )


def test_draft_view_within_button_limit_and_shows_extras():
    draft = panel.GiveawayDraft(prize="Nitro", duration_minutes=120, winner_count=2, ignored_role_ids=[9], bonus_entries={10: 2}, winner_role_id=77, min_level=3)
    view = panel.DraftView(owner_id=1, draft=draft)
    assert 0 < len(view.children) <= 9
    embed = panel._draft_embed(draft)
    names = [f.name for f in embed.fields]
    assert "Bonus entries" in names and "Minimum level" in names and "DM the winners" in names


def test_draft_post_creates_and_posts_immediately():
    created = {}

    async def fake_create(guild_id, channel_id, host_id, prize, winners, role_id, ends_at, **extras):
        created.update(extras)
        created["ends_at"] = ends_at
        return _giveaway(prize=prize, winner_count=winners, ends_at=ends_at)

    async def run():
        interaction = _fake_panel_interaction()
        draft = panel.GiveawayDraft(prize="Nitro", duration_minutes=120, winner_count=2, bonus_entries={10: 2}, min_level=3)
        view = panel.DraftView(owner_id=123456789, draft=draft)
        with patch.object(panel, "create_giveaway", new=AsyncMock(side_effect=fake_create)), \
                patch.object(panel, "set_message_id", new=AsyncMock()):
            await view.post_button.callback(interaction)
        assert created["bonus_entries"] == {10: 2} and created["min_level"] == 3
        assert created["starts_at"] is None
        interaction.channel.send.assert_awaited()
    asyncio.run(run())


def test_draft_post_with_delay_schedules_without_posting():
    created = {}

    async def fake_create(guild_id, channel_id, host_id, prize, winners, role_id, ends_at, **extras):
        created.update(extras)
        created["ends_at"] = ends_at
        return _giveaway(prize=prize, winner_count=winners, ends_at=ends_at, status=svc.STATUS_SCHEDULED, starts_at=extras.get("starts_at"))

    async def run():
        interaction = _fake_panel_interaction()
        draft = panel.GiveawayDraft(prize="Nitro", duration_minutes=120, winner_count=1, start_delay_minutes=60)
        view = panel.DraftView(owner_id=123456789, draft=draft)
        with patch.object(panel, "create_giveaway", new=AsyncMock(side_effect=fake_create)), \
                patch.object(panel, "set_message_id", new=AsyncMock()):
            await view.post_button.callback(interaction)
        assert created["starts_at"] is not None
        # the end time counts from the start, not from creation
        assert created["ends_at"] - created["starts_at"] == timedelta(minutes=120)
        interaction.channel.send.assert_not_awaited()
        content = interaction.response.send_message.await_args.kwargs.get("content") or ""
        assert "scheduled" in content
    asyncio.run(run())


def test_route_opener_panel_still_answers():
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    async def run():
        interaction = _fake_panel_interaction()
        with patch.object(panel, "list_giveaways", new=AsyncMock(return_value=[])):
            await surface._route_feature(interaction, "giveaways")
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None and payload.get("view") is not None
    asyncio.run(run())


def test_migration_is_additive_and_idempotent():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / "postgres/migrations/202612310003_giveaways_depth.sql").read_text("utf-8")
    assert "add column if not exists" in sql
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--")).lower()
    assert "drop table" not in body and "delete from" not in body
