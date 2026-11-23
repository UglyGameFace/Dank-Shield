from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from stoney_verify import modlog

OWNER = 629459300854661120
OTHER_OWNER = 1316915553193164892

GUILD_A = 1514374173517152418  # viewing guild
GUILD_B = 1232631147649830992  # same owner
GUILD_C = 1357215261001912320  # different owner


def _guild(guild_id, name, owner_id):
    return SimpleNamespace(id=guild_id, name=name, owner_id=owner_id)


def _viewing_guild():
    guild = _guild(GUILD_A, "Viewing Server", OWNER)
    guild._state = SimpleNamespace(
        _guilds={
            GUILD_A: guild,
            GUILD_B: _guild(GUILD_B, "Sibling Server", OWNER),
            GUILD_C: _guild(GUILD_C, "Stranger Server", OTHER_OWNER),
        }
    )
    return guild


def test_siblings_only_same_owner_excluding_self():
    siblings = modlog._same_owner_sibling_guilds(_viewing_guild())
    assert siblings == [(GUILD_B, "Sibling Server")]


def test_siblings_fail_closed_without_owner_or_state():
    assert modlog._same_owner_sibling_guilds(_guild(GUILD_A, "X", 0)) == []
    assert modlog._same_owner_sibling_guilds(_guild(GUILD_A, "X", OWNER)) == []


def test_format_counts_pluralization_and_latest_date():
    history = {
        GUILD_B: {
            "warnings": 1,
            "bans": 0,
            "kicks": 3,
            "timeouts": 1,
            "latest": "2026-05-02T23:12:12+00:00",
        }
    }
    value = modlog._format_same_owner_history(history, [(GUILD_B, "Sibling Server")])
    assert value == (
        "**Sibling Server**: 1 warning, 3 kicks, 1 timeout"
        " — most recent 2026-05-02"
    )


def test_format_empty_when_no_counts():
    assert modlog._format_same_owner_history({}, [(GUILD_B, "Sibling Server")]) == ""
    assert (
        modlog._format_same_owner_history(
            {GUILD_B: {"warnings": 0, "bans": 0, "kicks": 0, "timeouts": 0, "latest": ""}},
            [(GUILD_B, "Sibling Server")],
        )
        == ""
    )


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows
        self._eq = {}
        self._in = {}

    def select(self, *_a, **_k):
        return self

    def eq(self, key, value):
        self._eq[key] = str(value)
        return self

    def in_(self, key, values):
        self._in[key] = [str(v) for v in values]
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        rows = []
        for row in self._rows:
            if any(str(row.get(k)) != v for k, v in self._eq.items()):
                continue
            if any(str(row.get(k)) not in vs for k, vs in self._in.items()):
                continue
            rows.append(row)
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, tables):
        self._tables = tables

    def table(self, name):
        return _FakeQuery(self._tables.get(name, []))


def _fake_sb():
    return _FakeSupabase(
        {
            "warns": [
                {"guild_id": str(GUILD_B), "user_id": "42", "created_at": "2026-04-01T00:00:00+00:00"},
                {"guild_id": str(GUILD_C), "user_id": "42", "created_at": "2026-04-02T00:00:00+00:00"},
            ],
            "staff_action_logs": [
                {"guild_id": str(GUILD_B), "target_id": "42", "action": "kick", "created_at": "2026-05-02T00:00:00+00:00", "reason": "must never surface"},
                {"guild_id": str(GUILD_B), "target_id": "42", "action": "kick", "created_at": "2026-05-01T00:00:00+00:00", "reason": "must never surface"},
                {"guild_id": str(GUILD_B), "target_id": "42", "action": "voice_move", "created_at": "2026-05-03T00:00:00+00:00"},
                {"guild_id": str(GUILD_C), "target_id": "42", "action": "ban", "created_at": "2026-05-04T00:00:00+00:00", "reason": "must never surface"},
            ],
        }
    )


def test_aggregation_counts_only_requested_guilds_and_mod_actions(monkeypatch):
    monkeypatch.setattr(modlog, "get_supabase", _fake_sb)
    history = modlog._sb_select_same_owner_history_sync([GUILD_B], 42)
    entry = history[GUILD_B]
    assert entry["warnings"] == 1
    assert entry["kicks"] == 2
    assert entry["bans"] == 0
    assert entry["timeouts"] == 0
    assert entry["latest"] == "2026-05-02T00:00:00+00:00"
    # The different-owner guild was never queried, so nothing from it exists.
    assert GUILD_C not in history
    # Reason text is never carried into the aggregate.
    assert "must never surface" not in repr(history)


def _stub_context_deps(monkeypatch):
    monkeypatch.setattr(modlog, "_sb_select_guild_member_sync", lambda *a: {})
    monkeypatch.setattr(modlog, "_sb_select_latest_join_sync", lambda *a: {})
    monkeypatch.setattr(modlog, "_sb_select_warn_count_sync", lambda *a: 0)
    monkeypatch.setattr(modlog, "_sb_get_identity_truth_context_sync", lambda *a: {})
    monkeypatch.setattr(modlog, "_sb_select_source_reputation_sync", lambda *a: {})

    async def _cfg(_guild_id):
        return {}

    monkeypatch.setattr(modlog, "get_guild_config", _cfg)
    monkeypatch.setattr(modlog, "get_supabase", _fake_sb)


def _user(user_id=42):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=user_id,
        bot=False,
        created_at=now - timedelta(days=400),
        name="someone",
    )


def test_context_field_shows_same_owner_history_only(monkeypatch):
    _stub_context_deps(monkeypatch)
    fields = asyncio.run(
        modlog._build_member_context_fields(_viewing_guild(), _user())
    )
    names = [name for name, _value, _inline in fields]
    assert "History In This Owner's Other Servers" in names
    value = dict((n, v) for n, v, _i in fields)["History In This Owner's Other Servers"]
    assert "**Sibling Server**: 1 warning, 2 kicks — most recent 2026-05-02" == value
    # Cross-owner leakage check: the stranger server's ban never appears.
    assert "Stranger Server" not in value
    assert "ban" not in value


def test_context_field_absent_without_history(monkeypatch):
    _stub_context_deps(monkeypatch)
    fields = asyncio.run(
        modlog._build_member_context_fields(_viewing_guild(), _user(user_id=999))
    )
    names = [name for name, _value, _inline in fields]
    assert "History In This Owner's Other Servers" not in names
    # The pre-existing fields are unchanged.
    assert names[:2] == ["Assessment", "Relevant Context"]
