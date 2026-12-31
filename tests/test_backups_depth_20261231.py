"""Deepening Slice 7 (2026-12-31): backups depth.

Covers: history cap 500, pinned backups surviving rotation (and not
counting toward the cap), the schedule settings + due maths, the
role-snapshot cleaning + toggle, the rejoin re-apply listener
(grants only grantable roles, only when the toggle is on), and the
REAL registry route -> open_server_backups chain (PR #1019 pattern —
the opener is never mocked, only the storage layer).
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from stoney_verify import member_recovery_runtime as recovery_runtime  # noqa: E402
from stoney_verify import server_backup_ui as ui  # noqa: E402
from stoney_verify.services import member_recovery_service as recovery  # noqa: E402
from stoney_verify.services import member_role_snapshot_service as snapshots  # noqa: E402
from stoney_verify.services import server_backup_service as backups  # noqa: E402
from stoney_verify.services.server_backup_schedule import (  # noqa: E402
    BackupSchedule,
    parse_schedule,
    schedule_from_config,
    schedule_payload,
)

GUILD_ID = 1514374173517152418
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


# --- history cap -----------------------------------------------------------------

def test_history_cap_is_now_500():
    assert recovery.MAX_HISTORY_PER_CHANNEL == 500
    assert recovery.clamp_history_per_channel(10_000) == 500
    assert recovery.clamp_history_per_channel(300) == 300


# --- schedule ----------------------------------------------------------------------

def test_schedule_parse_defaults_and_roundtrip():
    assert parse_schedule(None) == BackupSchedule()
    custom = parse_schedule({"enabled": True, "interval": "weekly", "last_run_at": NOW.isoformat()})
    assert custom.enabled and custom.interval == "weekly" and custom.last_run_at == NOW
    assert parse_schedule(schedule_payload(custom)) == custom
    assert parse_schedule({"interval": "hourly"}).interval == "daily"
    assert schedule_from_config({}).enabled is False


def test_schedule_due_maths():
    daily = BackupSchedule(enabled=True, interval="daily", last_run_at=NOW)
    assert not daily.is_due(NOW + timedelta(hours=23))
    assert daily.is_due(NOW + timedelta(hours=24))
    weekly = BackupSchedule(enabled=True, interval="weekly", last_run_at=NOW)
    assert not weekly.is_due(NOW + timedelta(days=6))
    assert weekly.is_due(NOW + timedelta(days=7))
    assert BackupSchedule(enabled=True, interval="daily").is_due(NOW)  # never ran
    assert not BackupSchedule(enabled=False, interval="daily").is_due(NOW + timedelta(days=30))


# --- role snapshots ------------------------------------------------------------------

def test_clean_role_ids_drops_everyone_dupes_and_junk():
    assert snapshots.clean_role_ids([GUILD_ID, 5, 5, 0, -1, "x", 7], guild_id=GUILD_ID) == [5, 7]


def test_role_reapply_toggle_reads_one_config_key():
    assert snapshots.role_reapply_enabled({snapshots.SETTINGS_KEY: {"role_reapply": True}}) is True
    assert snapshots.role_reapply_enabled({snapshots.SETTINGS_KEY: {"role_reapply": False}}) is False
    assert snapshots.role_reapply_enabled({}) is False
    assert snapshots.role_reapply_enabled(None) is False


# --- rejoin re-apply listener ----------------------------------------------------------

class _Role:
    def __init__(self, role_id, *, managed=False, position=1):
        self.id = role_id
        self.managed = managed
        self.position = position

    def __gt__(self, other):
        return self.position > other.position


def _member(guild, user_id=42, roles=()):
    member = SimpleNamespace(
        id=user_id, bot=False, guild=guild, roles=list(roles),
        add_roles=AsyncMock(),
    )
    return member


def _guild(saved_roles, *, top_position=99):
    guild = SimpleNamespace(id=GUILD_ID)
    guild.me = SimpleNamespace(top_role=_Role(1, position=top_position))
    roles = {5: _Role(5), 6: _Role(6, managed=True), 7: _Role(7, position=500)}
    guild.get_role = lambda rid: roles.get(int(rid))
    return guild


def test_rejoin_reapply_grants_only_grantable_roles(monkeypatch):
    async def fake_config(guild_id):
        return {snapshots.SETTINGS_KEY: {"role_reapply": True}}

    async def fake_fetch(guild_id, user_id):
        return [5, 6, 7, 8]  # ok, managed, above bot, deleted

    monkeypatch.setattr(recovery_runtime, "get_guild_config", fake_config)
    monkeypatch.setattr(recovery_runtime.snapshots, "fetch_roles", fake_fetch)
    guild = _guild([5, 6, 7, 8])
    member = _member(guild)
    asyncio.run(recovery_runtime.on_member_join(member))
    granted = [call.args[0].id for call in member.add_roles.call_args_list]
    assert granted == [5]


def test_rejoin_reapply_off_by_default(monkeypatch):
    async def fake_config(guild_id):
        return {}

    async def fake_fetch(guild_id, user_id):  # pragma: no cover - must not be reached
        raise AssertionError("fetch must not run when the toggle is off")

    monkeypatch.setattr(recovery_runtime, "get_guild_config", fake_config)
    monkeypatch.setattr(recovery_runtime.snapshots, "fetch_roles", fake_fetch)
    member = _member(_guild([]))
    asyncio.run(recovery_runtime.on_member_join(member))
    member.add_roles.assert_not_called()


def test_departure_saves_roles(monkeypatch):
    saved = {}

    async def fake_save(guild_id, user_id, role_ids):
        saved.update(guild_id=guild_id, user_id=user_id, role_ids=role_ids)

    monkeypatch.setattr(recovery_runtime.snapshots, "save_roles", fake_save)
    guild = _guild([])
    member = _member(guild, roles=[_Role(GUILD_ID), _Role(5)])
    asyncio.run(recovery_runtime.on_member_remove(member))
    assert saved["guild_id"] == GUILD_ID and saved["role_ids"] == [GUILD_ID, 5]


# --- pin + rotation (via the shared fake DB from the backup suite) ---------------------

from tests.test_server_backups import _backup_db, _snapshot  # noqa: E402


def test_pinned_backup_survives_rotation_and_does_not_count(monkeypatch):
    connection = _backup_db(monkeypatch)
    first = backups.create_backup_sync(GUILD_ID, created_by=1, label="pinned", snapshot=_snapshot())
    assert backups.set_pinned_sync(GUILD_ID, first["backup_id"], pinned=True) is True
    for _ in range(backups.MAX_BACKUPS_PER_GUILD):
        backups.create_backup_sync(GUILD_ID, created_by=1, label="filler", snapshot=_snapshot())
    rows = backups.list_backups_sync(GUILD_ID, limit=25)
    ids = [row["backup_id"] for row in rows]
    assert first["backup_id"] in ids  # pinned survived a full rotation
    assert len(rows) == backups.MAX_BACKUPS_PER_GUILD + 1
    pinned_row = next(row for row in rows if row["backup_id"] == first["backup_id"])
    assert pinned_row["pinned"] is True
    # Unpinning puts it back in the rotation pool.
    assert backups.set_pinned_sync(GUILD_ID, first["backup_id"], pinned=False) is True
    backups.create_backup_sync(GUILD_ID, created_by=1, label="one more", snapshot=_snapshot())
    ids = [row["backup_id"] for row in backups.list_backups_sync(GUILD_ID, limit=25)]
    assert first["backup_id"] not in ids


# --- panel structure + real route --------------------------------------------------------

def test_backup_option_views_within_button_limit():
    assert len(ui.BackupOptionsView(selected_id=1)._children) <= 9
    assert len(ui.ScheduleView()._children) <= 9
    member_view = ui.MemberRecoveryView([], selected_backup_id=0)
    assert len(member_view._children) <= 9
    assert "Role Re-Apply on Rejoin: On / Off" in {c.label for c in member_view._children}


def test_recovery_embed_copy_matches_reapply_state():
    off = ui._recovery_embed([], role_reapply=False)
    on = ui._recovery_embed([], role_reapply=True)
    assert "Role re-apply is OFF" in off.description
    assert "Role re-apply is ON" in on.description
    assert "cannot re-apply" not in off.description and "cannot re-apply" not in on.description


def test_backup_line_marks_pinned():
    row = {"backup_id": 3, "label": "x", "created_at": "2026-12-31T00:00:00+00:00", "snapshot_bytes": 10, "created_by": 0, "pinned": True}
    assert ui._backup_line(row).startswith("📌")


class _Response:
    def __init__(self):
        self.done = False

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True

    async def send_message(self, **kwargs):
        self.done = True


def test_real_route_opens_server_backups_panel(monkeypatch):
    from stoney_verify.commands_ext import public_command_surface_v2 as surface

    async def fake_ready():
        return True

    async def fake_list(guild_id, *, limit=10):
        return ()

    async def fake_gate(*args, **kwargs):
        return None

    monkeypatch.setattr(ui, "_require_setup_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(ui, "_safe_defer_update", AsyncMock())
    monkeypatch.setattr(ui, "_gate_denial", fake_gate)
    monkeypatch.setattr(backups, "backups_ready_sync", lambda: True)
    monkeypatch.setattr(backups, "list_backups", fake_list)

    edited = {}

    async def fake_edit(interaction, *, embed, view):
        edited["embed"] = embed
        edited["view"] = view

    monkeypatch.setattr(ui, "_edit", fake_edit)
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.name = "The 420 Lobby"
    interaction = SimpleNamespace(
        guild=guild, user=SimpleNamespace(id=777), response=_Response(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    asyncio.run(surface._route_feature(interaction, "server_backups"))
    assert isinstance(edited.get("embed"), discord.Embed)
    assert isinstance(edited.get("view"), ui.ServerBackupsView)
    assert "Pin & Automatic" in {c.label for c in edited["view"]._children}
