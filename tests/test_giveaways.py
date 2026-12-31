from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import giveaway_service as svc
from stoney_verify import giveaway_runtime as runtime

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def _giveaway(**kw):
    base = dict(
        giveaway_id=1, guild_id=111, channel_id=10, message_id=555, host_id=42,
        prize="Nitro", winner_count=1, required_role_id=0,
        ends_at=NOW + timedelta(hours=1), status=svc.STATUS_ACTIVE,
        winners=(), created_at=NOW, ended_at=None,
    )
    base.update(kw)
    return svc.Giveaway(**base)


# --- parsing / validation --------------------------------------------------------

def test_parse_duration_minutes_forms():
    assert svc.parse_duration_minutes("90") == 90
    assert svc.parse_duration_minutes("2h") == 120
    assert svc.parse_duration_minutes("1d") == 1440
    assert svc.parse_duration_minutes("45m") == 45
    assert svc.parse_duration_minutes(" 3H ") == 180


def test_parse_duration_rejects_garbage_and_zero():
    assert svc.parse_duration_minutes("") is None
    assert svc.parse_duration_minutes("soon") is None
    assert svc.parse_duration_minutes("0") is None
    assert svc.parse_duration_minutes("-5") is None
    assert svc.parse_duration_minutes("1w") is None


def test_parse_duration_clamped_to_thirty_days():
    assert svc.parse_duration_minutes("999d") == svc.MAX_DURATION_MINUTES


def test_winner_count_clamped():
    assert svc.clamp_winner_count(0) == 1
    assert svc.clamp_winner_count(99) == 50  # cap raised 20 -> 50 in deepening Slice 4 (Dyno parity)
    assert svc.clamp_winner_count("nope") == 1
    assert svc.clamp_winner_count(3) == 3


def test_parse_role_id():
    assert svc.parse_role_id("") == 0
    assert svc.parse_role_id("12345") == 12345
    assert svc.parse_role_id("<@&12345>") == 12345
    assert svc.parse_role_id("abc") is None
    assert svc.parse_role_id("0") is None


# --- entry rules -----------------------------------------------------------------

def test_entry_decision_happy_path():
    d = svc.entry_decision(status="active", is_bot=False)
    assert d.allowed and d.reason == "entered"


def test_entry_decision_bot_excluded():
    d = svc.entry_decision(status="active", is_bot=True)
    assert not d.allowed and d.reason == "bot"


def test_entry_decision_ended_and_missing():
    assert svc.entry_decision(status="ended", is_bot=False).reason == "ended"
    assert svc.entry_decision(status=None, is_bot=False).reason == "not_found"


def test_entry_decision_role_gate():
    missing = svc.entry_decision(status="active", is_bot=False, required_role_id=77, member_role_ids=[1, 2])
    assert not missing.allowed and missing.reason == "missing_role"
    has = svc.entry_decision(status="active", is_bot=False, required_role_id=77, member_role_ids=[77])
    assert has.allowed
    no_role_needed = svc.entry_decision(status="active", is_bot=False, required_role_id=0, member_role_ids=[])
    assert no_role_needed.allowed


def test_entry_decision_already_entered():
    d = svc.entry_decision(status="active", is_bot=False, already_entered=True)
    assert not d.allowed and d.reason == "already_entered"


# --- drawing ---------------------------------------------------------------------

def test_pick_winners_only_from_entries():
    entries = [10, 20, 30, 40]
    for seed in range(50):
        winners = svc.pick_winners(entries, 2, rng=random.Random(seed))
        assert len(winners) == 2 and set(winners) <= set(entries)


def test_pick_winners_dedupes_and_caps_at_pool():
    assert sorted(svc.pick_winners([5, 5, 6], 20, rng=random.Random(1))) == [5, 6]
    assert svc.pick_winners([], 3) == []


def test_pick_winners_reroll_excludes_previous_when_enough_others():
    entries = [1, 2, 3, 4, 5]
    for seed in range(50):
        winners = svc.pick_winners(entries, 2, exclude=[1, 2], rng=random.Random(seed))
        assert not ({1, 2} & set(winners)) and len(winners) == 2


def test_pick_winners_reroll_keeps_previous_when_not_enough_others():
    # Only 1 non-previous entry for 2 slots: previous winners stay in.
    winners = svc.pick_winners([1, 2, 3], 2, exclude=[1, 2], rng=random.Random(3))
    assert len(winners) == 2 and set(winners) <= {1, 2, 3}


# --- in-memory store + runtime ---------------------------------------------------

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
        updated = _giveaway(**{**g.__dict__, "winners": tuple(winners)})
        self.giveaways[gid] = updated
        return updated

    async def due(self, now, limit=25):
        # The fake clock is NOW regardless of the instant passed in, so
        # reconcile tests are deterministic.
        return [g for g in self.giveaways.values() if g.status == svc.STATUS_ACTIVE and g.ends_at <= NOW]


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
    user = SimpleNamespace(
        id=user_id, bot=bot,
        roles=[SimpleNamespace(id=r) for r in role_ids],
    )
    return SimpleNamespace(user=user, response=response, followup=FakeFollowup(response))


def _bot_with_channel():
    sent = []

    async def send(text=None, **kw):
        sent.append((text, kw))
        return SimpleNamespace(id=999)

    async def fetch_message(mid):
        raise RuntimeError("entry message deleted")

    channel = SimpleNamespace(id=10, send=send, fetch_message=fetch_message)
    guild = SimpleNamespace(id=111, get_channel=lambda cid: channel if cid == 10 else None)
    bot = SimpleNamespace(get_guild=lambda gid: guild if gid == 111 else None, guilds=[guild])
    return bot, sent


def test_enter_once_then_already_entered(store):
    store.add(_giveaway())
    first = _interaction(user_id=100)
    assert asyncio.run(runtime.handle_enter(first, 1)) == "entered"
    assert "entered" in first.response.sent[0]
    second = _interaction(user_id=100)
    assert asyncio.run(runtime.handle_enter(second, 1)) == "already_entered"
    assert store.entries[1] == [100]  # exactly one entry, deduped


def test_enter_bot_excluded(store):
    store.add(_giveaway())
    press = _interaction(user_id=200, bot=True)
    assert asyncio.run(runtime.handle_enter(press, 1)) == "bot"
    assert store.entries[1] == []


def test_enter_role_gate_enforced(store):
    store.add(_giveaway(required_role_id=77))
    no_role = _interaction(user_id=300, role_ids=[1])
    assert asyncio.run(runtime.handle_enter(no_role, 1)) == "missing_role"
    assert store.entries[1] == []
    with_role = _interaction(user_id=301, role_ids=[77])
    assert asyncio.run(runtime.handle_enter(with_role, 1)) == "entered"
    assert store.entries[1] == [301]


def test_enter_after_end_answers_ended(store):
    store.add(_giveaway(status=svc.STATUS_ENDED, winners=(100,), ended_at=NOW))
    press = _interaction(user_id=400)
    assert asyncio.run(runtime.handle_enter(press, 1)) == "ended"
    assert store.entries[1] == []


def test_draw_picks_only_from_entries_and_announces_without_everyone(store):
    store.add(_giveaway(winner_count=2))
    store.entries[1] = [10, 20, 30, 40]
    bot, sent = _bot_with_channel()
    finished = asyncio.run(runtime.draw_giveaway(bot, 1))
    assert finished is not None and finished.status == svc.STATUS_ENDED
    assert len(finished.winners) == 2 and set(finished.winners) <= {10, 20, 30, 40}
    assert len(sent) == 1
    text, kw = sent[0]
    assert "@everyone" not in text and "@here" not in text
    assert kw["allowed_mentions"].everyone is False


def test_draw_is_claimed_once_no_double_draw(store):
    store.add(_giveaway())
    store.entries[1] = [10, 20]
    bot, sent = _bot_with_channel()
    assert asyncio.run(runtime.draw_giveaway(bot, 1)) is not None
    assert asyncio.run(runtime.draw_giveaway(bot, 1)) is None  # already ended
    assert len(sent) == 1


def test_end_early_draws_before_end_time(store):
    # ends_at is an hour away; draw_giveaway is also the end-early path.
    store.add(_giveaway(ends_at=NOW + timedelta(hours=1)))
    store.entries[1] = [10]
    bot, _sent = _bot_with_channel()
    finished = asyncio.run(runtime.draw_giveaway(bot, 1))
    assert finished is not None and finished.winners == (10,)


def test_draw_with_no_entries_ends_with_no_winners(store):
    store.add(_giveaway())
    bot, sent = _bot_with_channel()
    finished = asyncio.run(runtime.draw_giveaway(bot, 1))
    assert finished is not None and finished.winners == ()
    assert "no winner" in sent[0][0]


def test_reroll_excludes_previous_winners_when_enough_others(store):
    store.add(_giveaway(status=svc.STATUS_ENDED, winners=(10,), ended_at=NOW, winner_count=1))
    store.entries[1] = [10, 20, 30, 40]
    bot, sent = _bot_with_channel()
    for _ in range(5):
        updated = asyncio.run(runtime.reroll_giveaway(bot, 1))
        assert updated is not None and updated.winners != (10,)
        store.giveaways[1] = _giveaway(status=svc.STATUS_ENDED, winners=(10,), ended_at=NOW, winner_count=1)
    assert any("New winners" in text for text, _kw in sent)


def test_reroll_active_giveaway_refused(store):
    store.add(_giveaway())
    bot, _sent = _bot_with_channel()
    assert asyncio.run(runtime.reroll_giveaway(bot, 1)) is None


def test_reconcile_draws_overdue_and_leaves_future_alone(store):
    overdue = _giveaway(giveaway_id=1, ends_at=NOW - timedelta(hours=2))
    future = _giveaway(giveaway_id=2, ends_at=NOW + timedelta(hours=2))
    store.add(overdue)
    store.add(future)
    store.entries[1] = [10, 20]
    store.entries[2] = [30]
    bot, sent = _bot_with_channel()
    assert asyncio.run(runtime.reconcile_due_giveaways(bot)) == 1
    assert store.giveaways[1].status == svc.STATUS_ENDED
    assert store.giveaways[2].status == svc.STATUS_ACTIVE


def test_reconcile_due_query_selects_only_overdue_active():
    # The restart-reconcile contract: due = active AND ends_at <= now.
    overdue_active = _giveaway(giveaway_id=1, ends_at=NOW - timedelta(minutes=5))
    overdue_ended = _giveaway(giveaway_id=2, ends_at=NOW - timedelta(minutes=5), status=svc.STATUS_ENDED, winners=(1,), ended_at=NOW)
    future_active = _giveaway(giveaway_id=3, ends_at=NOW + timedelta(minutes=5))
    fake = FakeStore()
    for g in (overdue_active, overdue_ended, future_active):
        fake.add(g)
    due = asyncio.run(fake.due(NOW))
    assert [g.giveaway_id for g in due] == [1]


# --- panel -----------------------------------------------------------------------

def test_panel_views_within_mobile_button_limit():
    from stoney_verify.commands_ext.public_giveaways import GiveawaysPanelView, _giveaway_pick_view
    view = GiveawaysPanelView(owner_id=1)
    assert 0 < len(view.children) <= 9
    pick = _giveaway_pick_view(owner_id=1, action="end", giveaways=[_giveaway()])
    assert 0 < len(pick.children) <= 9


def test_enter_view_is_persistent_with_giveaway_custom_id():
    view = runtime.GiveawayEnterView(7)
    assert view.timeout is None
    button = view.children[0]
    assert button.custom_id == "dank:giveaway:enter:7"
    assert button.disabled is False
    ended = runtime.GiveawayEnterView(7, ended=True)
    assert ended.children[0].disabled is True


def test_panel_embed_states_reroll_rule(store):
    from stoney_verify.commands_ext.public_giveaways import _panel_embed
    async def fake_list(guild_id, status=None, limit=10):
        return []
    async def fake_count(gid):
        return 0
    import stoney_verify.commands_ext.public_giveaways as panel
    orig_list, orig_count = panel.list_giveaways, panel.count_entries
    panel.list_giveaways, panel.count_entries = fake_list, fake_count
    try:
        guild = SimpleNamespace(id=111, name="G")
        embed = asyncio.run(_panel_embed(guild, 111))
    finally:
        panel.list_giveaways, panel.count_entries = orig_list, orig_count
    assert "leaves the last winners out" in embed.description
    assert "Running now" in [f.name for f in embed.fields]


def test_giveaway_embed_shows_prize_and_end():
    embed = runtime.build_giveaway_embed(_giveaway(prize="Big Prize", winner_count=3), 12)
    assert "Big Prize" in embed.description
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Entries"] == "12" and fields["Winners"] == "3"


# --- migration -------------------------------------------------------------------

def test_migration_is_additive_and_idempotent():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / "postgres/migrations/202612300005_giveaways.sql").read_text("utf-8")
    assert "create table if not exists public.dank_giveaways" in sql
    assert "create table if not exists public.dank_giveaway_entries" in sql
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--")).lower()
    assert "drop table" not in body and "delete from" not in body
    assert "primary key (giveaway_id, user_id)" in sql
