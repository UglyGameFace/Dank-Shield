from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from stoney_verify import modlog

GUILD_A = 1514374173517152418
GUILD_B = 1232631147649830992


# ----------------------------------------------------------------------
# Fake Supabase (staff_action_logs only)
# ----------------------------------------------------------------------

class _FakeQuery:
    def __init__(self, fake, table):
        self._fake = fake
        self._table = table
        self._eq = {}
        self._in = {}
        self._order = None
        self._limit = None
        self._insert = None

    def select(self, *_a, **_k):
        return self

    def eq(self, key, value):
        self._eq[key] = str(value)
        return self

    def in_(self, key, values):
        self._in[key] = [str(v) for v in values]
        return self

    def order(self, key, desc=False):
        self._order = (key, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def insert(self, payload):
        self._insert = payload
        return self

    def execute(self):
        if self._insert is not None:
            self._fake._do_insert(self._table, self._insert)
            return SimpleNamespace(data=[self._insert])
        rows = list(self._fake.rows(self._table))
        for key, value in self._eq.items():
            rows = [r for r in rows if str(r.get(key)) == value]
        for key, values in self._in.items():
            rows = [r for r in rows if str(r.get(key)) in values]
        if self._order:
            key, desc = self._order
            rows.sort(key=lambda r: r.get(key) or 0, reverse=desc)
        if self._limit:
            rows = rows[: self._limit]
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, rows=None):
        self._tables = {"staff_action_logs": list(rows or []), "warns": []}

    def table(self, name):
        return _FakeQuery(self, name)

    def rows(self, name):
        return self._tables.get(name, [])

    def _do_insert(self, table, payload):
        self._tables.setdefault(table, []).append(dict(payload))


class _FlakyInsertSupabase(_FakeSupabase):
    """First insert loses the id race (23505), second succeeds."""

    def __init__(self, rows=None):
        super().__init__(rows)
        self.attempts = 0

    def _do_insert(self, table, payload):
        self.attempts += 1
        if self.attempts == 1:
            raise Exception('Error 23505: duplicate key value violates unique constraint')
        super()._do_insert(table, payload)


def _seed_row(**over):
    row = {
        "id": 3369,
        "guild_id": str(GUILD_B),
        "actor_id": "111",
        "actor_display": "Mod / mod (111)",
        "target_id": "42",
        "target_display": "Target (42)",
        "action": "ban",
        "reason": "historical",
        "duration": None,
        "metadata": {"until": None, "added_roles": [], "removed_roles": [], "extra_fields": []},
        "created_at": "2026-05-02T00:00:00+00:00",
    }
    row.update(over)
    return row


def _user(user_id, username, display=None):
    return SimpleNamespace(
        id=user_id,
        name=username,
        global_name=display,
        display_name=display,
    )


# ----------------------------------------------------------------------
# Display convention
# ----------------------------------------------------------------------

def test_display_matches_historical_convention():
    assert modlog._staff_action_display(_user(7, "rj_420", "Rj")) == "Rj / rj_420 (7)"
    assert modlog._staff_action_display(_user(7, "rj_420", "rj_420")) == "rj_420 (7)"
    assert modlog._staff_action_display(None) == "Unknown"


# ----------------------------------------------------------------------
# Sync writer
# ----------------------------------------------------------------------

def test_insert_allocates_next_id_and_matches_historical_shape(monkeypatch):
    fake = _FakeSupabase([_seed_row()])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)

    ok = modlog._sb_insert_staff_action_log_sync(
        guild_id=GUILD_B,
        action="KICK",
        actor_id=111,
        actor_display="Mod / mod (111)",
        target_id=42,
        target_display="Target (42)",
        reason="spam",
    )
    assert ok is True
    rows = fake.rows("staff_action_logs")
    assert len(rows) == 2
    new = rows[-1]
    assert new["id"] == 3370
    assert new["guild_id"] == str(GUILD_B)
    assert new["actor_id"] == "111"
    assert new["target_id"] == "42"
    assert new["action"] == "kick"
    assert new["reason"] == "spam"
    assert new["duration"] is None
    assert sorted(new["metadata"].keys()) == [
        "added_roles",
        "extra_fields",
        "removed_roles",
        "until",
    ]
    assert new["metadata"]["until"] is None
    assert new["created_at"].endswith("+00:00")


def test_insert_rejects_unknown_action_and_bad_ids(monkeypatch):
    fake = _FakeSupabase([_seed_row()])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    assert modlog._sb_insert_staff_action_log_sync(
        guild_id=GUILD_B, action="voice_move", actor_id=1,
        actor_display="A (1)", target_id=42, target_display="T (42)",
    ) is False
    assert modlog._sb_insert_staff_action_log_sync(
        guild_id=0, action="kick", actor_id=1,
        actor_display="A (1)", target_id=42, target_display="T (42)",
    ) is False
    assert len(fake.rows("staff_action_logs")) == 1


def test_insert_fail_soft_without_supabase(monkeypatch):
    monkeypatch.setattr(modlog, "get_supabase", lambda: None)
    assert modlog._sb_insert_staff_action_log_sync(
        guild_id=GUILD_B, action="ban", actor_id=1,
        actor_display="A (1)", target_id=42, target_display="T (42)",
    ) is False

    def _boom():
        raise RuntimeError("no db")

    monkeypatch.setattr(modlog, "get_supabase", _boom)
    assert modlog._sb_insert_staff_action_log_sync(
        guild_id=GUILD_B, action="ban", actor_id=1,
        actor_display="A (1)", target_id=42, target_display="T (42)",
    ) is False


def test_insert_retries_id_race(monkeypatch):
    fake = _FlakyInsertSupabase([_seed_row()])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    ok = modlog._sb_insert_staff_action_log_sync(
        guild_id=GUILD_B, action="ban", actor_id=1,
        actor_display="A (1)", target_id=42, target_display="T (42)",
    )
    assert ok is True
    assert fake.attempts == 2
    assert len(fake.rows("staff_action_logs")) == 2


def test_new_row_accrues_into_913_reader(monkeypatch):
    fake = _FakeSupabase([_seed_row()])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    assert modlog._sb_insert_staff_action_log_sync(
        guild_id=GUILD_B, action="timeout", actor_id=1,
        actor_display="A (1)", target_id=42, target_display="T (42)",
        duration="10 minute(s)",
    ) is True
    history = modlog._sb_select_same_owner_history_sync([GUILD_B], 42)
    entry = history[GUILD_B]
    assert entry["bans"] == 1  # historical seed
    assert entry["timeouts"] == 1  # newly accrued


# ----------------------------------------------------------------------
# Async wrapper
# ----------------------------------------------------------------------

def test_record_wrapper_builds_displays_and_until(monkeypatch):
    fake = _FakeSupabase([])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    guild = SimpleNamespace(id=GUILD_B)
    until = datetime.now(timezone.utc) + timedelta(minutes=30)
    ok = asyncio.run(
        modlog.record_staff_action_log(
            guild,
            action="timeout",
            target=_user(42, "target", "Target"),
            actor=_user(111, "mod"),
            reason="loud",
            duration="30 minute(s)",
            until=until,
        )
    )
    assert ok is True
    (row,) = fake.rows("staff_action_logs")
    assert row["id"] == 1
    assert row["target_display"] == "Target / target (42)"
    assert row["actor_display"] == "mod (111)"
    assert row["metadata"]["until"] == until.isoformat()


def test_record_wrapper_never_raises(monkeypatch):
    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(modlog, "get_supabase", _boom)
    guild = SimpleNamespace(id=GUILD_B)
    ok = asyncio.run(
        modlog.record_staff_action_log(
            guild, action="kick", target=_user(42, "target")
        )
    )
    assert ok is False


# ----------------------------------------------------------------------
# Recorder hooks
# ----------------------------------------------------------------------

def _stub_post_modlog(monkeypatch):
    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(modlog, "_post_modlog", _noop)


def _entry(actor_id=111, reason="because"):
    return SimpleNamespace(user=_user(actor_id, "mod", "Mod"), reason=reason)


def test_ban_hook_writes_row(monkeypatch):
    fake = _FakeSupabase([])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    _stub_post_modlog(monkeypatch)

    async def _find(_guild, _uid):
        return _entry(reason="raid")

    monkeypatch.setattr(modlog, "_audit_find_recent_ban", _find)
    guild = SimpleNamespace(id=GUILD_A)
    user = _user(42, "target", "Target")
    assert asyncio.run(modlog.maybe_log_recent_ban(guild, user)) is True
    (row,) = fake.rows("staff_action_logs")
    assert row["action"] == "ban"
    assert row["guild_id"] == str(GUILD_A)
    assert row["actor_id"] == "111"
    assert row["actor_display"] == "Mod / mod (111)"
    assert row["target_id"] == "42"
    assert row["reason"] == "raid"


def test_kick_hook_writes_row(monkeypatch):
    fake = _FakeSupabase([])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    _stub_post_modlog(monkeypatch)

    async def _find(_guild, _uid):
        return _entry(reason="idle")

    async def _ctx(_guild, _member):
        return []

    monkeypatch.setattr(modlog, "_audit_find_recent_kick", _find)
    monkeypatch.setattr(modlog, "_build_member_context_fields", _ctx)
    guild = SimpleNamespace(id=GUILD_A)
    member = SimpleNamespace(
        id=42, mention="<@42>", name="target", global_name="Target",
        display_name="Target",
    )
    member.__str__ = lambda self: "target"  # noqa: SLF001
    assert asyncio.run(modlog.maybe_log_recent_kick(guild, member)) is True
    (row,) = fake.rows("staff_action_logs")
    assert row["action"] == "kick"
    assert row["reason"] == "idle"


def test_kick_hook_no_entry_no_row(monkeypatch):
    fake = _FakeSupabase([])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    _stub_post_modlog(monkeypatch)

    async def _find(_guild, _uid):
        return None

    monkeypatch.setattr(modlog, "_audit_find_recent_kick", _find)
    guild = SimpleNamespace(id=GUILD_A)
    member = SimpleNamespace(id=42, mention="<@42>")
    assert asyncio.run(modlog.maybe_log_recent_kick(guild, member)) is False
    assert fake.rows("staff_action_logs") == []


def _member_for_update(timed_out_until):
    return SimpleNamespace(
        id=42,
        roles=[],
        nick=None,
        timed_out_until=timed_out_until,
        mention="<@42>",
        name="target",
        global_name="Target",
        display_name="Target",
    )


def _stub_update_deps(monkeypatch, fake):
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    _stub_post_modlog(monkeypatch)

    async def _not_expected(*_a, **_k):
        return False

    async def _find(*_a, **_k):
        return _entry(reason="noise")

    monkeypatch.setattr(modlog, "_is_expected_recent_unverified_assignment", _not_expected)
    monkeypatch.setattr(modlog, "_audit_find_best_member_update_match", _find)


def test_timeout_hook_writes_row(monkeypatch):
    fake = _FakeSupabase([])
    _stub_update_deps(monkeypatch, fake)
    guild = SimpleNamespace(id=GUILD_A)
    before = _member_for_update(None)
    after = _member_for_update(datetime.now(timezone.utc) + timedelta(minutes=45))
    assert asyncio.run(modlog.maybe_log_member_update_diff(guild, before, after)) is True
    (row,) = fake.rows("staff_action_logs")
    assert row["action"] == "timeout"
    assert row["duration"].endswith("minute(s)")
    assert row["metadata"]["until"] is not None


def test_untimeout_hook_writes_row(monkeypatch):
    fake = _FakeSupabase([])
    _stub_update_deps(monkeypatch, fake)
    guild = SimpleNamespace(id=GUILD_A)
    before = _member_for_update(datetime.now(timezone.utc) + timedelta(minutes=45))
    after = _member_for_update(None)
    assert asyncio.run(modlog.maybe_log_member_update_diff(guild, before, after)) is True
    (row,) = fake.rows("staff_action_logs")
    assert row["action"] == "untimeout"
    assert row["duration"] is None


def test_voice_server_mute_hook_writes_row(monkeypatch):
    fake = _FakeSupabase([])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)
    _stub_post_modlog(monkeypatch)

    async def _find(*_a, **_k):
        return _entry(reason="")

    monkeypatch.setattr(modlog, "_audit_find_recent_voice_action", _find)
    channel = SimpleNamespace(id=999, name="vc")
    before = SimpleNamespace(
        channel=channel, mute=False, deaf=False,
        self_mute=False, self_deaf=False, self_stream=False, self_video=False,
    )
    after = SimpleNamespace(
        channel=channel, mute=True, deaf=False,
        self_mute=False, self_deaf=False, self_stream=False, self_video=False,
    )
    guild = SimpleNamespace(id=GUILD_A)
    member = SimpleNamespace(
        id=42, mention="<@42>", name="target", global_name="Target",
        display_name="Target",
    )
    assert asyncio.run(
        modlog.maybe_log_voice_state_update(guild, member, before, after)
    ) is True
    (row,) = fake.rows("staff_action_logs")
    assert row["action"] == "server_mute"
    assert row["reason"] == "Updated server mute state."


def test_unban_recorder_writes_row(monkeypatch):
    fake = _FakeSupabase([])
    monkeypatch.setattr(modlog, "get_supabase", lambda: fake)

    async def _find(_guild, _uid):
        return _entry(reason="appeal accepted")

    monkeypatch.setattr(modlog, "_audit_find_recent_unban", _find)
    guild = SimpleNamespace(id=GUILD_A)
    ok = asyncio.run(modlog.record_recent_unban(guild, _user(42, "target")))
    assert ok is True
    (row,) = fake.rows("staff_action_logs")
    assert row["action"] == "unban"
    assert row["reason"] == "appeal accepted"
