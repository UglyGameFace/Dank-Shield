from __future__ import annotations

"""Giveaway edit-after-publish (remainders R1, 2026-12-31).

Covers: editing prize / winner count / end time on a live giveaway
with entries preserved, the in-panel edit log, the drawn-giveaway
refusal, winner-count cap validation (50, plain words, never below
the number already drawn), and the real /dank route -> opener chain
for the panel that now carries the Edit button. The service edit
core is exercised against a fake Postgres connection so the real
SQL path (row lock + conditional update) runs; the panel tests stub
only the data layer, following the established giveaways pattern.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from stoney_verify import giveaway_service as svc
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


# --- pure edit validation ---------------------------------------------------------

def test_plan_edit_changes_all_three_fields():
    plan = svc.plan_giveaway_edit(
        _giveaway(), prize="Bigger Prize", winner_count=3,
        ends_at=NOW + timedelta(hours=5), now=NOW,
    )
    assert plan.allowed
    assert plan.prize == "Bigger Prize" and plan.winner_count == 3
    assert plan.ends_at == NOW + timedelta(hours=5)
    joined = " ".join(plan.changes)
    assert "Prize" in joined and "Winners" in joined and "End time" in joined


def test_plan_edit_drawn_giveaway_refused_plainly():
    ended = _giveaway(status=svc.STATUS_ENDED, winners=(100,), ended_at=NOW)
    plan = svc.plan_giveaway_edit(ended, prize="New", now=NOW)
    assert not plan.allowed
    assert "already ended" in plan.message and "drawn" in plan.message


def test_plan_edit_winner_count_cap_validation():
    over = svc.plan_giveaway_edit(_giveaway(), winner_count=51, now=NOW)
    assert not over.allowed and "50" in over.message
    zero = svc.plan_giveaway_edit(_giveaway(), winner_count=0, now=NOW)
    assert not zero.allowed
    junk = svc.plan_giveaway_edit(_giveaway(), winner_count="abc", now=NOW)
    assert not junk.allowed
    at_cap = svc.plan_giveaway_edit(_giveaway(), winner_count=50, now=NOW)
    assert at_cap.allowed and at_cap.winner_count == 50


def test_plan_edit_winner_count_never_below_drawn():
    drawn = _giveaway(winners=(100, 101))  # winners already drawn on the row
    plan = svc.plan_giveaway_edit(drawn, winner_count=1, now=NOW)
    assert not plan.allowed and "already drawn" in plan.message
    ok = svc.plan_giveaway_edit(drawn, winner_count=2, now=NOW)
    assert ok.allowed


def test_plan_edit_rejects_blank_prize_past_end_and_no_change():
    assert not svc.plan_giveaway_edit(_giveaway(), prize="   ", now=NOW).allowed
    past = svc.plan_giveaway_edit(_giveaway(), ends_at=NOW - timedelta(minutes=1), now=NOW)
    assert not past.allowed and "future" in past.message
    same = svc.plan_giveaway_edit(_giveaway(), prize="Prize", winner_count=1, now=NOW)
    assert not same.allowed and "Nothing changed" in same.message


def test_clean_edit_history_drops_junk_and_caps():
    raw = [{"editor_id": 5, "edited_at": "t", "changes": ["Prize: a → b"]}, {"nope": 1}, "junk"]
    cleaned = svc.clean_edit_history(raw)
    assert len(cleaned) == 1 and cleaned[0]["editor_id"] == 5
    assert svc.clean_edit_history("not json") == ()
    many = [{"editor_id": 1, "edited_at": "t", "changes": [f"c{i}"]} for i in range(40)]
    assert len(svc.clean_edit_history(many)) == svc.MAX_EDIT_HISTORY


# --- service edit core against a fake Postgres connection ---------------------------

def _row(giveaway):
    return [
        giveaway.giveaway_id, giveaway.guild_id, giveaway.channel_id,
        giveaway.message_id, giveaway.host_id, giveaway.prize,
        giveaway.winner_count, giveaway.required_role_id, giveaway.ends_at,
        giveaway.status, list(giveaway.winners), giveaway.created_at,
        giveaway.ended_at, list(giveaway.ignored_role_ids),
        {str(k): v for k, v in giveaway.bonus_entries.items()},
        giveaway.winner_role_id, giveaway.dm_winners, giveaway.starts_at,
        giveaway.min_level,
        [dict(e) for e in giveaway.edit_history],
    ]


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.db.sql.append(sql)
        if "for update" in sql:
            row = self.db.rows.get(int(params[0]))
            self._row = list(row) if row is not None else None
        elif sql.strip().lower().startswith("update"):
            prize, winners, ends_at, history_json, gid = params[0], params[1], params[2], params[3], int(params[4])
            row = self.db.rows.get(gid)
            if row is not None and row[9] in (svc.STATUS_ACTIVE, svc.STATUS_SCHEDULED):
                row[5], row[6], row[8] = prize, winners, ends_at
                row[19] = json.loads(history_json)
                self._row = list(row)
            else:
                self._row = None

    def fetchone(self):
        return self._row


class FakeConn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return FakeCursor(self.db)


class FakeDB:
    def __init__(self, giveaway):
        self.rows = {giveaway.giveaway_id: _row(giveaway)}
        self.entries = [100, 101, 102]  # entries for giveaway 1
        self.sql = []


@pytest.fixture()
def db(monkeypatch):
    fake = FakeDB(_giveaway())
    monkeypatch.setattr(svc, "_connect", lambda: FakeConn(fake))
    return fake


def test_edit_live_giveaway_preserves_entries_and_logs(db):
    result = svc._edit_giveaway_sync(
        1, editor_id=42, prize="Bigger Prize", winner_count=3,
        duration_minutes=120, now=NOW,
    )
    assert result.edited and result.giveaway is not None
    assert result.giveaway.prize == "Bigger Prize"
    assert result.giveaway.winner_count == 3
    assert result.giveaway.ends_at == NOW + timedelta(minutes=120)
    # the edit log recorded who, and what changed
    history = result.giveaway.edit_history
    assert len(history) == 1 and history[0]["editor_id"] == 42
    joined = " ".join(history[0]["changes"])
    assert "Prize" in joined and "Winners" in joined and "End time" in joined
    # entries preserved: the entries table was never written to
    assert db.entries == [100, 101, 102]
    assert all("dank_giveaway_entries" not in sql for sql in db.sql)
    # a second edit appends, never replaces
    again = svc._edit_giveaway_sync(1, editor_id=42, winner_count=2, now=NOW)
    assert again.edited and len(again.giveaway.edit_history) == 2


def test_edit_drawn_giveaway_refused_and_unchanged(db):
    db.rows[1] = _row(_giveaway(status=svc.STATUS_ENDED, winners=(100,), ended_at=NOW))
    result = svc._edit_giveaway_sync(1, editor_id=42, prize="New", now=NOW)
    assert not result.edited
    assert "already ended" in result.message
    assert db.rows[1][5] == "Prize"  # prize untouched


def test_edit_over_cap_refused_through_storage(db):
    result = svc._edit_giveaway_sync(1, editor_id=42, winner_count=99, now=NOW)
    assert not result.edited and "50" in result.message
    assert db.rows[1][6] == 1


def test_edit_missing_giveaway(db):
    result = svc._edit_giveaway_sync(999, editor_id=42, prize="New", now=NOW)
    assert not result.edited and result.giveaway is None


# --- panel: edit flow through real view/modal presses -------------------------------

def _fake_panel_interaction():
    guild = SimpleNamespace(
        id=1514374173517152418, name="The 420 Lobby",
        get_role=lambda _rid: SimpleNamespace(id=_rid),
        get_channel=lambda _cid: None,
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


def _sent_content(interaction):
    kwargs = interaction.response.send_message.await_args.kwargs
    return kwargs.get("content") or "", kwargs


def test_panel_view_has_edit_button_within_limit():
    view = panel.GiveawaysPanelView(owner_id=1)
    assert 0 < len(view.children) <= 9
    labels = [c.label for c in view.children]
    assert "Edit a Giveaway" in labels


def test_edit_button_without_live_giveaway_answers_plainly():
    async def run():
        interaction = _fake_panel_interaction()
        view = panel.GiveawaysPanelView(owner_id=123456789)
        with patch.object(panel, "list_giveaways", new=AsyncMock(return_value=[])):
            await view.edit_button.callback(interaction)
        content, _ = _sent_content(interaction)
        assert "No live giveaway to edit" in content
    asyncio.run(run())


def test_edit_modal_updates_and_reports_entries_unchanged():
    updated = _giveaway(
        prize="Bigger Prize", winner_count=3,
        edit_history=({"editor_id": 123456789, "edited_at": NOW.isoformat(),
                       "changes": ["Prize: Prize → Bigger Prize", "Winners: 1 → 3"]},),
    )

    async def run():
        interaction = _fake_panel_interaction()
        modal = panel.EditGiveawayModal(owner_id=123456789, giveaway=_giveaway())
        modal.prize._value = "Bigger Prize"
        modal.winners._value = "3"
        modal.time_left._value = ""
        with patch.object(panel, "edit_giveaway", new=AsyncMock(return_value=svc.EditResult(updated, True, "Giveaway updated."))), \
                patch.object(panel, "count_entries", new=AsyncMock(return_value=3)), \
                patch.object(panel, "list_giveaways", new=AsyncMock(return_value=[updated])):
            await modal.on_submit(interaction)
        content, kwargs = _sent_content(interaction)
        assert "Giveaway updated" in content and "Bigger Prize" in content
        assert "Entries are unchanged (3 entered)" in content
        # the refreshed panel shows the edit in its history field
        embed = kwargs.get("embed")
        assert embed is not None
        fields = {f.name: f.value for f in embed.fields}
        assert "Edit history" in fields and "Bigger Prize" in fields["Edit history"]
    asyncio.run(run())


def test_edit_modal_drawn_giveaway_refusal():
    ended = _giveaway(status=svc.STATUS_ENDED, winners=(100,), ended_at=NOW)

    async def run():
        interaction = _fake_panel_interaction()
        modal = panel.EditGiveawayModal(owner_id=123456789, giveaway=_giveaway())
        modal.prize._value = "New Prize"
        with patch.object(panel, "edit_giveaway", new=AsyncMock(return_value=svc.EditResult(ended, False, svc.EDIT_ENDED_MESSAGE))):
            await modal.on_submit(interaction)
        content, _ = _sent_content(interaction)
        assert "already ended" in content and "drawn" in content
    asyncio.run(run())


def test_edit_modal_bad_time_changes_nothing():
    async def run():
        interaction = _fake_panel_interaction()
        modal = panel.EditGiveawayModal(owner_id=123456789, giveaway=_giveaway())
        modal.time_left._value = "whenever"
        edit = AsyncMock()
        with patch.object(panel, "edit_giveaway", new=edit):
            await modal.on_submit(interaction)
        content, _ = _sent_content(interaction)
        assert "didn't parse" in content
        edit.assert_not_awaited()
    asyncio.run(run())


def test_edit_picker_refuses_drawn_giveaway_before_modal():
    ended = _giveaway(status=svc.STATUS_ENDED, winners=(100,), ended_at=NOW)

    async def run():
        interaction = _fake_panel_interaction()
        view = panel._giveaway_pick_view(owner_id=123456789, action="edit", giveaways=[ended])
        with patch.object(panel, "get_giveaway", new=AsyncMock(return_value=ended)):
            await view.on_pick(interaction, "1")
        content, _ = _sent_content(interaction)
        assert "already ended" in content and "drawn" in content
        interaction.response.send_modal.assert_not_awaited()
    asyncio.run(run())


def test_edit_picker_opens_modal_for_live_giveaway():
    async def run():
        interaction = _fake_panel_interaction()
        view = panel._giveaway_pick_view(owner_id=123456789, action="edit", giveaways=[_giveaway()])
        with patch.object(panel, "get_giveaway", new=AsyncMock(return_value=_giveaway())):
            await view.on_pick(interaction, "1")
        interaction.response.send_modal.assert_awaited()
        modal = interaction.response.send_modal.await_args.args[0]
        assert isinstance(modal, panel.EditGiveawayModal)
    asyncio.run(run())


def test_route_opener_panel_answers_with_edit_panel():
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    async def run():
        interaction = _fake_panel_interaction()
        with patch.object(panel, "list_giveaways", new=AsyncMock(return_value=[])):
            await surface._route_feature(interaction, "giveaways")
        payload = interaction.response.send_message.await_args.kwargs
        assert payload.get("embed") is not None and payload.get("view") is not None
        labels = [c.label for c in payload["view"].children]
        assert "Edit a Giveaway" in labels
    asyncio.run(run())


def test_entry_message_embed_shows_last_edit():
    from stoney_verify import giveaway_runtime as runtime
    edited = _giveaway(edit_history=({"editor_id": 42, "edited_at": NOW.isoformat(), "changes": ["Prize: Prize → Bigger Prize"]},))
    embed = runtime.build_giveaway_embed(edited, 3)
    fields = {f.name: f.value for f in embed.fields}
    assert "Edited" in fields and "Bigger Prize" in fields["Edited"]


def test_migration_is_additive_and_idempotent():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / "postgres/migrations/202612310008_giveaway_edits.sql").read_text("utf-8")
    assert "add column if not exists" in sql
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--")).lower()
    assert "drop table" not in body and "delete from" not in body
    assert "dank_giveaway_entries" not in body
