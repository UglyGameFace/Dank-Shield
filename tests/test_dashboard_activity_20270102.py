# tests/test_dashboard_activity_20270102.py
"""Second-wave Slice 3 — dashboard-change audit log.

Covers: mutating-action classification (snapshots are never audited),
entry building (actor, requested change, read-back after-state),
before-state chaining per settings surface, the bot_commands fallback
derivation, the dedicated-log fetch, honest degradation, worker
recording hook behaviour, and dispatch of the fetch action.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from stoney_verify import dashboard_activity as da
from stoney_verify.workers import bot_command_worker as worker

GID = 123456789012345678


def run(coro):
    # A fresh loop per call: the full suite clears the ambient loop in
    # earlier files, and get_event_loop() then raises instead of
    # creating one (measured in CI on this file's first run).
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _cmd_row(action, *, status="completed", payload=None, result=None, ts="2027-01-02T10:00:00+00:00"):
    return {
        "guild_id": str(GID),
        "action": action,
        "payload": payload or {},
        "status": status,
        "result": result or {},
        "error": None,
        "requested_by": "424242",
        "created_at": ts,
        "completed_at": ts,
    }


def test_snapshots_and_reads_are_not_mutating():
    for action in (
        "analytics_snapshot",
        "ticket_period_stats",
        "dashboard_activity_snapshot",
        "leveling_snapshot",
        "members_snapshot",
        "quarantine_list",
        "backup_restore_plan",
        "embed_library_snapshot",
    ):
        assert not da.is_mutating_action(action)
    for action in (
        "leveling_update_settings",
        "backup_restore_execute",
        "verification_decide",
        "giveaway_create",
        "escalate_ticket",
        "panic_engage",
    ):
        assert da.is_mutating_action(action)


def test_entry_carries_actor_change_and_after_state():
    entry = da.build_activity_entry(
        guild_id=GID,
        action="server_settings_update",
        actor_id="424242",
        payload={"settings": {"staff_role_id": 111}},
        status="completed",
        result={"status": "ok", "settings": {"staff_role_id": 111, "modlog_channel_id": 222}},
        created_at="2027-01-02T10:00:00+00:00",
    )
    assert entry["actor_id"] == "424242"
    assert entry["surface"] == "server_settings"
    assert entry["changes"] == {"settings": {"staff_role_id": 111}}
    assert entry["after"] == {"settings": {"staff_role_id": 111, "modlog_channel_id": 222}}
    assert entry["status"] == "completed"


def test_before_chains_from_previous_after_per_surface():
    rows = [
        _cmd_row(
            "leveling_update_settings",
            payload={"settings": {"xp_rate": 1}},
            result={"settings": {"xp_rate": 1}},
            ts="2027-01-02T10:00:00+00:00",
        ),
        _cmd_row(
            "leveling_update_settings",
            payload={"settings": {"xp_rate": 2}},
            result={"settings": {"xp_rate": 2}},
            ts="2027-01-02T11:00:00+00:00",
        ),
        _cmd_row(
            "economy_update_settings",
            payload={"settings": {"enabled": True}},
            result={"settings": {"enabled": True}},
            ts="2027-01-02T12:00:00+00:00",
        ),
    ]
    entries = da.entries_from_command_rows(rows)
    assert [e["before"] for e in entries] == [
        None,
        {"settings": {"xp_rate": 1}},
        None,  # different surface: no invented before
    ]
    assert entries[1]["after"] == {"settings": {"xp_rate": 2}}


def test_fallback_skips_reads_and_unfinished_rows():
    rows = [
        _cmd_row("analytics_snapshot"),
        _cmd_row("giveaway_create", status="pending"),
        _cmd_row("giveaway_create", status="failed"),
    ]
    entries = da.entries_from_command_rows(rows)
    assert len(entries) == 1
    assert entries[0]["action"] == "giveaway_create"
    assert entries[0]["status"] == "failed"


class _FakeQuery:
    def __init__(self, tables, table):
        self._tables = tables
        self._table = table

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        rows = self._tables[self._table]
        if isinstance(rows, Exception):
            raise rows
        return SimpleNamespace(data=list(rows))


class _FakeSB:
    def __init__(self, tables):
        self._tables = tables

    def table(self, name):
        return _FakeQuery(self._tables, name)


def test_snapshot_prefers_activity_log(monkeypatch):
    tables = {
        da.ACTIVITY_TABLE: [
            {
                "guild_id": str(GID),
                "actor_id": "424242",
                "action": "alerts_set_enabled",
                "status": "completed",
                "changes": {},
                "after": None,
                "error": None,
                "created_at": "2027-01-02T10:00:00+00:00",
            }
        ],
        da.COMMANDS_TABLE: [],
    }
    monkeypatch.setattr(da, "get_supabase", lambda: _FakeSB(tables))
    out = run(da.build_dashboard_activity_snapshot(SimpleNamespace(id=GID)))
    assert out["status"] == "ok"
    assert out["source"] == "activity_log"
    assert out["count"] == 1
    assert out["entries"][0]["action"] == "alerts_set_enabled"


def test_snapshot_falls_back_to_bot_commands(monkeypatch):
    tables = {
        da.ACTIVITY_TABLE: RuntimeError("relation does not exist"),
        da.COMMANDS_TABLE: [_cmd_row("backup_delete")],
    }
    monkeypatch.setattr(da, "get_supabase", lambda: _FakeSB(tables))
    out = run(da.build_dashboard_activity_snapshot(SimpleNamespace(id=GID)))
    assert out["status"] == "ok"
    assert out["source"] == "bot_commands_fallback"
    assert out["entries"][0]["action"] == "backup_delete"


def test_snapshot_degrades_without_storage(monkeypatch):
    monkeypatch.setattr(da, "get_supabase", lambda: None)
    out = run(da.build_dashboard_activity_snapshot(SimpleNamespace(id=GID)))
    assert out == {"status": "storage_unavailable", "entries": []}


def test_record_hook_skips_reads_and_records_mutations(monkeypatch):
    recorded = []

    async def fake_record(entry):
        recorded.append(entry)
        return True

    import stoney_verify.dashboard_activity as da_mod

    monkeypatch.setattr(da_mod, "record_dashboard_activity", fake_record)
    run(
        worker._record_dashboard_activity(
            {"action": "analytics_snapshot", "guild_id": str(GID), "payload": {}},
            status="completed",
            result={},
        )
    )
    assert recorded == []
    run(
        worker._record_dashboard_activity(
            {
                "action": "giveaway_reroll",
                "guild_id": str(GID),
                "payload": {"giveaway_id": "g1"},
                "requested_by": "424242",
            },
            status="failed",
            error="boom",
        )
    )
    assert len(recorded) == 1
    assert recorded[0]["status"] == "failed"
    assert recorded[0]["actor_id"] == "424242"


def test_dispatch_reaches_snapshot_builder(monkeypatch):
    guild = SimpleNamespace(id=GID)
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )
    seen = {}

    async def fake_build(g, limit=50, action_filter=None):
        seen.update(limit=limit, action_filter=action_filter)
        return {"status": "ok", "entries": []}

    monkeypatch.setattr(da, "build_dashboard_activity_snapshot", fake_build)
    cmd = {
        "id": "cmd-9",
        "guild_id": str(GID),
        "action": "dashboard_activity_snapshot",
        "payload": {"limit": 25, "action": "giveaway_create"},
        "requested_by": "424242",
    }
    result = run(worker.execute_command(cmd))
    assert result["status"] == "ok"
    assert seen == {"limit": 25, "action_filter": "giveaway_create"}
