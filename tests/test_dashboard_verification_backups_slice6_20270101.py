"""Dashboard revamp Slice 6 (2027-01-01): verification + backups bot commands.

The dashboard's Verification page could read counts/results but every
setting lived in Discord panels; Backups had no dashboard surface at
all. These tests prove:

- the verification snapshot derives config through the bot's own
  policy modules (service state, effective mode, ID allowlist, join
  gate), returns the pending staff-review queue + month counts, and
  never includes a token;
- the verification apply writes mode switches through the setup
  saver's own normalization, flat role/channel keys through the
  guild-config writer, and the join gate through its parser — and
  verifies every patched field on read-back; ID verify cannot be
  switched on for a non-allowlisted guild;
- staff decisions resolve the token bot-side and call the same
  service functions the Discord panel calls, then verify the
  recorded decision by re-reading the token;
- the backups snapshot returns schedule + retention + metadata list;
  the schedule apply round-trips with read-back verification;
- the restore plan is a dry run (plan + preflight, no apply), and
  execute rebuilds the plan and runs the engine's apply with the
  delete opt-in passed through;
- pin / delete verify by re-reading the row.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stoney_verify import backups_dashboard as bd
from stoney_verify import verification_dashboard as vd
from stoney_verify.setup_service_state import (
    normalize_custom_service_patch,
    service_state_from_config,
)
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418  # The 420 Lobby (NOT on the ID-verify allowlist)


def run(coro):
    return asyncio.run(coro)


class FakeRole:
    def __init__(self, role_id: int, name: str):
        self.id = role_id
        self.name = name


class FakeChannel:
    def __init__(self, channel_id: int, name: str, type_value: int = 0):
        self.id = channel_id
        self.name = name
        self.type = SimpleNamespace(value=type_value)


class FakeGuild:
    def __init__(self, guild_id: int = GID):
        self.id = guild_id
        self.name = "The 420 Lobby"
        self._members: dict[int, object] = {}
        self._roles = {
            111: FakeRole(111, "Verified 21+"),
            222: FakeRole(222, "Unverified"),
            333: FakeRole(333, "Resident"),
        }
        self._channels = {
            444: FakeChannel(444, "verify", 0),
            555: FakeChannel(555, "vc-verify", 2),
            666: FakeChannel(666, "vc-queue", 0),
        }

    def get_member(self, user_id: int):
        return self._members.get(int(user_id))

    async def fetch_member(self, user_id: int):
        member = self._members.get(int(user_id))
        if member is None:
            raise LookupError("no such member")
        return member

    def get_role(self, role_id: int):
        return self._roles.get(int(role_id))

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))

    async def fetch_channel(self, channel_id: int):
        channel = self._channels.get(int(channel_id))
        if channel is None:
            raise LookupError("no such channel")
        return channel


class FakeConfigStore:
    """In-memory stand-in for guild_config get/upsert."""

    def __init__(self, initial: dict | None = None):
        self.config: dict = dict(initial or {})

    async def get(self, guild_id: int):
        assert int(guild_id) == GID
        return dict(self.config)

    async def upsert(self, guild_id: int, patch: dict):
        assert int(guild_id) == GID
        for key, value in patch.items():
            if key.startswith("__"):
                continue
            if value is None:
                self.config.pop(key, None)
            else:
                self.config[key] = value
        return dict(self.config)


BASE_CONFIG = {
    "basic_verify_enabled": True,
    "verification_enabled": True,
    "verified_role_id": "111",
    "unverified_role_id": "222",
    "resident_role_id": "333",
    "verify_channel_id": "444",
    "vc_verify_channel_id": "555",
    "vc_verify_queue_channel_id": "666",
    "verify_kick_hours": "24",
    "verification_wait_timer_enabled": True,
    "join_gate_v1": {"mode": "off", "threshold": 70},
    "tickets_enabled": True,
    "spam_guard_enabled": True,
    "moderation_enabled": True,
}


@pytest.fixture()
def vstore(monkeypatch):
    fake = FakeConfigStore(BASE_CONFIG)
    monkeypatch.setattr(vd, "get_guild_config", fake.get)
    monkeypatch.setattr(vd, "upsert_guild_config", fake.upsert)

    async def fake_save(guild_id, payload, *, actor=None, allow_id_verify=False):
        normalized = normalize_custom_service_patch(payload, allow_id_verify=allow_id_verify)
        fake.config.update(normalized)
        return service_state_from_config(fake.config)

    monkeypatch.setattr(vd, "save_custom_service_state", fake_save)
    return fake


@pytest.fixture()
def guild():
    return FakeGuild()


def _wire_verification_reads(monkeypatch, *, pending=None, counts=None, provider=None):
    monkeypatch.setattr(vd, "_pending_tokens_sync", lambda gid, limit: pending)
    monkeypatch.setattr(vd, "_decision_counts_sync", lambda gid, start: counts)
    monkeypatch.setattr(vd, "_provider_month_sync", lambda gid, start: provider)


# ---------------------------------------------------------------------------
# Verification snapshot
# ---------------------------------------------------------------------------


def test_verification_snapshot_shape(vstore, guild, monkeypatch):
    _wire_verification_reads(
        monkeypatch,
        pending=[
            {
                "token": "SECRET-TOKEN",
                "requester_id": "777",
                "channel_id": "444",
                "submitted_at": "2026-12-31T20:00:00+00:00",
                "expires_at": "2027-01-01T20:00:00+00:00",
            }
        ],
        counts={"approved": 5, "denied": 2},
        provider={"passed": 9, "failed": 1, "by_provider": {"didit": 8, "shufti": 2}},
    )
    result = run(vd.build_verification_snapshot(guild, 10))
    assert result["status"] == "ok"
    config = result["config"]
    assert config["modes"]["simple_verify"] is True
    assert config["modes"]["effective_mode"] == "basic_button"
    assert config["modes"]["id_allowed"] is False
    assert config["roles"]["verified"] == {"id": "111", "name": "Verified 21+"}
    assert config["channels"]["vc_verify"] == {"id": "555", "name": "vc-verify"}
    assert config["unverified_handling"] == {"wait_timer_enabled": True, "kick_hours": 24}
    assert config["join_gate"] == {"mode": "off", "threshold": 70}
    assert config["age_gate"] == {"minimum_age": 21, "editable": False}
    assert config["storage_rule"] == "pass_fail_provider_date_only"
    assert result["pending_count"] == 1
    assert result["queue"][0]["user_id"] == "777"
    assert result["queue"][0]["channel_name"] == "verify"
    # The token itself must never travel to the dashboard.
    assert "token" not in result["queue"][0]
    assert "SECRET-TOKEN" not in str(result)
    assert result["counts"]["decided_this_month"] == {"approved": 5, "denied": 2}
    assert result["counts"]["provider_this_month"]["by_provider"]["shufti"] == 2


def test_verification_snapshot_queue_unavailable(vstore, guild, monkeypatch):
    _wire_verification_reads(monkeypatch, pending=None, counts=None, provider=None)
    result = run(vd.build_verification_snapshot(guild, 10))
    assert result["status"] == "ok"
    assert result["queue_available"] is False
    assert result["pending_count"] is None
    assert result["counts"]["decided_this_month"] is None


def test_verification_snapshot_config_unavailable(guild, monkeypatch):
    async def boom(guild_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(vd, "get_guild_config", boom)
    result = run(vd.build_verification_snapshot(guild, 10))
    assert result == {"status": "storage_unavailable"}


# ---------------------------------------------------------------------------
# Verification apply
# ---------------------------------------------------------------------------


def test_verification_apply_modes_roundtrip(vstore, guild):
    result = run(vd.apply_verification_settings(guild, {"voice_verify": True}))
    assert result["status"] == "ok"
    assert result["config"]["modes"]["voice_verify"] is True
    # Untouched services ride through the full-payload saver.
    assert vstore.config["tickets_enabled"] is True
    assert vstore.config["spam_guard_enabled"] is True


def test_verification_apply_id_on_refused_when_not_allowlisted(vstore, guild):
    result = run(vd.apply_verification_settings(guild, {"id_verify": True}))
    assert result["status"] == "id_not_allowed"
    assert not vstore.config.get("id_verify_enabled")


def test_verification_apply_roles_and_kick_hours(vstore, guild):
    result = run(
        vd.apply_verification_settings(
            guild, {"verified_role_id": 222, "verify_kick_hours": 48, "resident_role_id": None}
        )
    )
    assert result["status"] == "ok"
    assert vstore.config["verified_role_id"] == "222"
    assert vstore.config["verify_kick_hours"] == "48"
    assert "resident_role_id" not in vstore.config
    assert result["config"]["roles"]["verified"]["id"] == "222"
    assert result["config"]["roles"]["resident"]["id"] is None


def test_verification_apply_rejects_unknown_role(vstore, guild):
    result = run(vd.apply_verification_settings(guild, {"verified_role_id": 999999}))
    assert result["status"] == "invalid"
    assert vstore.config["verified_role_id"] == "111"  # nothing written


def test_verification_apply_rejects_wrong_channel_kind(vstore, guild):
    # 444 is a text channel; the voice-verify slot requires voice.
    result = run(vd.apply_verification_settings(guild, {"vc_verify_channel_id": 444}))
    assert result["status"] == "invalid"


def test_verification_apply_join_gate(vstore, guild):
    result = run(
        vd.apply_verification_settings(guild, {"join_gate_mode": "flag", "join_gate_threshold": 55})
    )
    assert result["status"] == "ok"
    assert vstore.config["join_gate_v1"] == {"mode": "flag", "threshold": 55}


def test_verification_apply_ignores_unknown_keys(vstore, guild):
    result = run(vd.apply_verification_settings(guild, {"provider_primary": "shufti"}))
    assert result["status"] == "invalid"  # nothing editable in the patch


# ---------------------------------------------------------------------------
# Verification decisions
# ---------------------------------------------------------------------------


def test_decide_verification_approve(guild, monkeypatch):
    import stoney_verify.verification_new.service as service
    import stoney_verify.store as store_module

    staff = SimpleNamespace(id=424242, display_name="Staff", name="staff")
    owner = SimpleNamespace(id=777, display_name="New Member", name="newbie")
    guild._members[424242] = staff
    guild._members[777] = owner

    monkeypatch.setattr(
        vd,
        "_find_pending_token_sync",
        lambda gid, uid: {
            "token": "tok-1",
            "channel_id": "444",
            "requester_id": "777",
            "decision": "PENDING",
        },
    )
    calls = {}

    async def fake_approve(**kwargs):
        calls.update(kwargs)
        return {"ok": True, "message": "approved"}

    async def fake_deny(**kwargs):  # pragma: no cover - not used here
        raise AssertionError("deny should not be called")

    monkeypatch.setattr(service, "approve_verification", fake_approve)
    monkeypatch.setattr(service, "deny_verification", fake_deny)
    monkeypatch.setattr(
        store_module,
        "sb_get_token_info",
        lambda token: {"token": token, "decision": "APPROVED", "decided_by": "424242"},
    )

    result = run(vd.decide_verification(guild, user_id=777, decision="approve", staff_id=424242))
    assert result["status"] == "ok"
    assert result["recorded_decision"] == "APPROVED"
    assert calls["token"] == "tok-1"
    assert calls["staff_member"] is staff
    assert calls["owner"] is owner


def test_decide_verification_not_pending(guild, monkeypatch):
    guild._members[424242] = SimpleNamespace(id=424242, display_name="Staff", name="staff")
    monkeypatch.setattr(vd, "_find_pending_token_sync", lambda gid, uid: None)
    result = run(vd.decide_verification(guild, user_id=777, decision="deny", staff_id=424242))
    assert result["status"] == "not_pending"


def test_decide_verification_staff_missing(guild):
    result = run(vd.decide_verification(guild, user_id=777, decision="approve", staff_id=0))
    assert result["status"] == "staff_unavailable"


# ---------------------------------------------------------------------------
# Backups snapshot / schedule
# ---------------------------------------------------------------------------


@pytest.fixture()
def bstore(monkeypatch):
    fake = FakeConfigStore({"server_backup_schedule_v1": {"enabled": True, "interval": "daily"}})
    monkeypatch.setattr(bd, "get_guild_config", fake.get)
    monkeypatch.setattr(bd, "upsert_guild_config", fake.upsert)
    return fake


def _backup_row(backup_id=7, **overrides):
    row = {
        "backup_id": backup_id,
        "guild_id": GID,
        "created_by": 424242,
        "label": "Before the wave",
        "created_at": "2026-12-30T03:00:00+00:00",
        "schema_version": 1,
        "snapshot_bytes": 421_000,
        "restore_state": None,
        "pinned": False,
    }
    row.update(overrides)
    return row


def _wire_backup_reads(monkeypatch, rows=(), *, ready=True):
    monkeypatch.setattr(bd.backup_service, "backups_ready_sync", lambda: ready)
    monkeypatch.setattr(bd.backup_service, "list_backups_sync", lambda gid, limit=10: tuple(rows))
    monkeypatch.setattr(bd.membership_gate.membership, "membership_configured", lambda: False)


def test_backups_snapshot_shape(bstore, guild, monkeypatch):
    _wire_backup_reads(
        monkeypatch,
        rows=(
            _backup_row(8, restore_state={"status": "done", "finished_at": "2026-12-30T04:00:00+00:00"}),
            _backup_row(7),
        ),
    )
    result = run(bd.build_backups_snapshot(guild, 10))
    assert result["status"] == "ok"
    assert result["backups_available"] is True
    assert result["schedule"]["enabled"] is True
    assert result["schedule"]["interval"] == "daily"
    assert result["retention"] == {"max_per_guild": 10, "pinned_exempt": True, "editable": False}
    assert [b["backup_id"] for b in result["backups"]] == [8, 7]
    assert result["backups"][0]["snapshot_bytes"] == 421_000
    assert "snapshot" not in result["backups"][0]  # bodies never travel
    assert result["last_restore"]["backup_id"] == 8
    assert result["last_restore"]["status"] == "done"


def test_backups_snapshot_store_not_ready(bstore, guild, monkeypatch):
    _wire_backup_reads(monkeypatch, ready=False)
    result = run(bd.build_backups_snapshot(guild, 10))
    assert result["status"] == "ok"
    assert result["backups_available"] is False
    assert result["backups"] == []


def test_backup_schedule_apply_roundtrip(bstore, guild):
    result = run(bd.apply_backup_schedule(guild, {"enabled": False, "interval": "weekly"}))
    assert result["status"] == "ok"
    assert bstore.config["server_backup_schedule_v1"]["enabled"] is False
    assert bstore.config["server_backup_schedule_v1"]["interval"] == "weekly"
    assert result["schedule"]["interval"] == "weekly"


def test_backup_schedule_apply_preserves_last_run(bstore, guild):
    bstore.config["server_backup_schedule_v1"] = {
        "enabled": False,
        "interval": "daily",
        "last_run_at": "2026-12-31T03:00:00+00:00",
    }
    result = run(bd.apply_backup_schedule(guild, {"enabled": True}))
    assert result["status"] == "ok"
    assert bstore.config["server_backup_schedule_v1"]["last_run_at"] == "2026-12-31T03:00:00+00:00"


# ---------------------------------------------------------------------------
# Backups create / plan / execute / pin / delete
# ---------------------------------------------------------------------------


def _wire_backup_actions(monkeypatch, rows):
    state = {"rows": {row["backup_id"]: dict(row) for row in rows}, "applied": None}

    async def fake_list(guild_id, *, limit=10):
        return tuple(state["rows"].values())

    async def fake_get(guild_id, backup_id):
        row = state["rows"].get(int(backup_id))
        if row is None:
            return None
        out = dict(row)
        out["snapshot"] = {"roles": [], "channels": [], "categories": []}
        return out

    async def fake_create(guild, *, created_by, label):
        row = _backup_row(99, created_by=created_by, label=label)
        state["rows"][99] = row
        return row

    async def fake_set_pinned(guild_id, backup_id, *, pinned):
        row = state["rows"].get(int(backup_id))
        if row is None:
            return False
        row["pinned"] = pinned
        return True

    async def fake_delete(guild_id, backup_id):
        return state["rows"].pop(int(backup_id), None) is not None

    async def fake_gate(**kwargs):
        return None

    monkeypatch.setattr(bd.backup_service, "list_backups", fake_list)
    monkeypatch.setattr(bd.backup_service, "get_backup", fake_get)
    monkeypatch.setattr(bd.backup_service, "create_backup", fake_create)
    monkeypatch.setattr(bd.backup_service, "set_pinned", fake_set_pinned)
    monkeypatch.setattr(bd.backup_service, "delete_backup", fake_delete)
    monkeypatch.setattr(bd.membership_gate, "premium_decision", fake_gate)
    return state


def test_backup_create_reads_back(guild, monkeypatch):
    state = _wire_backup_actions(monkeypatch, [_backup_row(7)])
    result = run(bd.create_backup_now(SimpleNamespace(), guild, 424242))
    assert result["status"] == "ok"
    assert result["backup"]["backup_id"] == 99
    assert 99 in state["rows"]


def test_backup_plan_is_dry_run(guild, monkeypatch):
    _wire_backup_actions(monkeypatch, [_backup_row(7)])
    plan_rows = [
        {"kind": "role", "key": "role:111", "action": "create", "status": "changed",
         "before": None, "after": {"name": "Verified 21+"}, "blockers": []},
        {"kind": "channel", "key": "chan:9", "action": "delete_candidate", "status": "changed",
         "before": {"name": "old-channel"}, "after": None, "blockers": []},
        {"kind": "channel", "key": "chan:10", "action": "blocked", "status": "failed",
         "before": None, "after": {"name": "locked"}, "blockers": ["above the bot's top role"]},
    ]
    monkeypatch.setattr(bd.restore_engine, "build_restore_plan", lambda g, snap, mode="all": plan_rows)

    async def fake_preflight(g, plan, *, delete_confirmed=False):
        assert delete_confirmed is False
        return []

    applied = []
    monkeypatch.setattr(bd.restore_engine, "preflight_restore", fake_preflight)
    monkeypatch.setattr(
        bd.restore_engine, "apply_restore_plan",
        lambda *a, **k: applied.append((a, k)),
    )
    result = run(bd.plan_backup_restore(guild, 7))
    assert result["status"] == "ok"
    assert result["counts"]["creates"] == 1
    assert result["counts"]["delete_candidates"] == 1
    assert result["counts"]["blocked"] == 1
    assert result["counts"]["blocked_reasons"] == ["above the bot's top role"]
    assert result["items"][0]["name"] == "Verified 21+"
    assert applied == []  # dry run: the apply engine was never touched


def test_backup_execute_rebuilds_and_applies(guild, monkeypatch):
    state = _wire_backup_actions(monkeypatch, [_backup_row(7)])
    builds = []
    monkeypatch.setattr(
        bd.restore_engine, "build_restore_plan",
        lambda g, snap, mode="all": builds.append(mode) or [],
    )

    class FakeResult:
        def to_dict(self):
            return {
                "ok": True, "applied": ["role:1"], "failure": "", "compensated": [],
                "residual": [], "pre_restore_backup_id": 12, "skipped_deletes": ["chan:9"],
                "delete_results": [],
            }

    calls = {}

    async def fake_apply(g, plan, **kwargs):
        calls.update(kwargs)
        return FakeResult()

    monkeypatch.setattr(bd.restore_engine, "apply_restore_plan", fake_apply)
    result = run(
        bd.execute_backup_restore(SimpleNamespace(), guild, 7, actor_id=424242, delete_confirmed=True)
    )
    assert result["status"] == "ok"
    assert result["result"]["pre_restore_backup_id"] == 12
    assert result["result"]["applied"] == 1
    assert calls["delete_confirmed"] is True
    assert calls["user_id"] == 424242
    assert builds == ["all"]  # plan rebuilt inside execute, not round-tripped


def test_backup_pin_and_delete_verify(guild, monkeypatch):
    _wire_backup_actions(monkeypatch, [_backup_row(7)])
    pin = run(bd.set_backup_pinned(guild, 7, True))
    assert pin == {"status": "ok", "backup_id": 7, "pinned": True}
    deleted = run(bd.delete_backup(guild, 7))
    assert deleted["status"] == "ok" and deleted["label"] == "Before the wave"
    missing = run(bd.delete_backup(guild, 7))
    assert missing["status"] == "not_found"


# ---------------------------------------------------------------------------
# Worker dispatch
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_bot(monkeypatch):
    guild = FakeGuild()
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )
    return guild


def _cmd(action: str, payload: dict | None = None) -> dict:
    return {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": action,
        "payload": payload or {},
        "requested_by": "424242",
    }


def test_dispatch_verification_snapshot(fake_bot, vstore, monkeypatch):
    _wire_verification_reads(monkeypatch, pending=[], counts={"approved": 0, "denied": 0},
                             provider={"passed": 0, "failed": 0, "by_provider": {"didit": 0, "shufti": 0}})
    result = run(worker.execute_command(_cmd("verification_snapshot", {})))
    assert result["status"] == "ok"
    assert result["config"]["modes"]["simple_verify"] is True


def test_dispatch_verification_update_requires_settings(fake_bot):
    with pytest.raises(RuntimeError):
        run(worker.execute_command(_cmd("verification_update_settings", {})))


def test_dispatch_backups_snapshot(fake_bot, bstore, monkeypatch):
    _wire_backup_reads(monkeypatch, rows=(_backup_row(7),))
    result = run(worker.execute_command(_cmd("backups_snapshot", {})))
    assert result["status"] == "ok"
    assert result["backups"][0]["backup_id"] == 7


def test_dispatch_backup_restore_plan(fake_bot, monkeypatch):
    _wire_backup_actions(monkeypatch, [_backup_row(7)])
    monkeypatch.setattr(bd.restore_engine, "build_restore_plan", lambda g, snap, mode="all": [])

    async def fake_preflight(g, plan, *, delete_confirmed=False):
        return []

    monkeypatch.setattr(bd.restore_engine, "preflight_restore", fake_preflight)
    result = run(worker.execute_command(_cmd("backup_restore_plan", {"backup_id": 7})))
    assert result["status"] == "ok"
    assert result["counts"]["actionable"] == 0
