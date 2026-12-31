"""Remainders R4 (2026-12-31): Restore From Backup on the panic post.

The panic incident post gains a staff-only, persistent **Restore From
Backup** button. Pressing it restores nothing by itself — it opens the
EXISTING Server Backups restore flow (``server_backup_ui._open_restore_flow``
→ RestoreModeView → plan preview → confirm) for the pre-panic snapshot:
the newest server-structure backup created before the panic started,
recorded in the panic state at engage time.

These tests drive the REAL button callback and the REAL restore-flow
opener (the PR #1019 pattern — the opener is never mocked). Only the
data layer is stubbed: guild config, the backup service, and (for the
preview step, exactly as in test_server_backup_ui) the restore
engine's plan builder.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest

from stoney_verify import panic_mode_runtime as panic
from stoney_verify import security_depth_runtime as runtime
from stoney_verify import server_backup_ui as ui

GID = 1514374173517152418
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self) -> None:
        self.messages: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        self._done = True
        self.messages.append((args, kwargs))

    async def defer(self, **kwargs: Any) -> None:
        self._done = True

    async def send_modal(self, modal: Any) -> None:  # pragma: no cover
        raise AssertionError("no modal expected")


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def send(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append((args, kwargs))


class FakeInteraction:
    """Interaction shaped for both gates: the button's own staff gate
    (guild_permissions) and the restore flow's real setup-permission
    gate (guild owner identity + Discord-resolved permissions)."""

    def __init__(self, *, staff: bool = True, user_id: int = 77) -> None:
        self.guild = SimpleNamespace(id=GID, name="The 420 Lobby", owner_id=77)
        perms = SimpleNamespace(
            administrator=staff, manage_roles=staff, manage_guild=staff,
            manage_messages=staff,
        )
        self.user = SimpleNamespace(id=user_id, guild_permissions=perms)
        self.permissions = perms
        self.data = {"custom_id": f"{runtime.PANIC_RESTORE_BUTTON_PREFIX}{GID}"}
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.original_edits: list[dict[str, Any]] = []

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.original_edits.append(dict(kwargs))


def backup_row(backup_id: int, created_at: datetime, **overrides: Any) -> dict[str, Any]:
    row = {
        "backup_id": backup_id,
        "guild_id": GID,
        "created_by": 77,
        "label": f"Backup {backup_id}",
        "created_at": created_at.isoformat(),
        "schema_version": 1,
        "snapshot_bytes": 2048,
        "restore_state": None,
        "pinned": False,
        "snapshot": {"schema_version": 1, "roles": [], "categories": [], "channels": []},
    }
    row.update(overrides)
    return row


@pytest.fixture()
def backup_data(monkeypatch):
    """Stub the backup data layer at the service module both runtimes use."""
    rows: list[dict[str, Any]] = []
    service = runtime.backup_service

    async def fake_list(guild_id, *, limit=10):
        return tuple(rows[:limit])

    async def fake_get(guild_id, backup_id):
        for row in rows:
            if row["backup_id"] == backup_id:
                return dict(row)
        return None

    monkeypatch.setattr(service, "list_backups", fake_list)
    monkeypatch.setattr(service, "get_backup", fake_get)
    return rows


@pytest.fixture()
def panic_state(monkeypatch):
    state: dict[str, Any] = {
        "active": True,
        "snapshot": {},
        "engaged_at": NOW.isoformat(),
        "engaged_by": "77",
        "message_id": 999,
        "pre_panic_backup_id": 0,
    }

    async def fake_state(guild_id):
        return dict(state)

    monkeypatch.setattr(panic, "get_panic_state", fake_state)
    return state


def _press(view: runtime.PanicRestoreBackupView, interaction: FakeInteraction) -> Any:
    button = view.children[0]
    return run(button.callback(interaction))


# ---------------------------------------------------------------------------
# The button itself
# ---------------------------------------------------------------------------

def test_panic_restore_view_custom_id_roundtrip():
    view = runtime.PanicRestoreBackupView(GID)
    assert len(view.children) == 1  # ≤9 buttons/view, exactly one here
    button = view.children[0]
    assert button.label == "Restore From Backup"
    assert button.custom_id == f"dank_panic:restore_backup:{GID}"
    assert view.timeout is None  # persistent


def test_staff_gate_refuses_non_staff(backup_data, panic_state):
    panic_state["pre_panic_backup_id"] = 5
    backup_data.append(backup_row(5, NOW - timedelta(hours=2)))
    view = runtime.PanicRestoreBackupView(GID)
    interaction = FakeInteraction(staff=False, user_id=4242)
    _press(view, interaction)
    assert interaction.response.messages, "every press answers"
    args, kwargs = interaction.response.messages[0]
    content = kwargs.get("content") or (args[0] if args else "")
    assert "Only staff" in content
    assert interaction.original_edits == []  # the restore flow never opened


def test_no_pre_panic_snapshot_answers_plainly(backup_data, panic_state):
    # Only a backup taken AFTER the panic started exists — never offered.
    backup_data.append(backup_row(9, NOW + timedelta(minutes=5)))
    view = runtime.PanicRestoreBackupView(GID)
    interaction = FakeInteraction()
    _press(view, interaction)
    assert interaction.response.messages, "every press answers"
    args, kwargs = interaction.response.messages[0]
    content = kwargs.get("content") or (args[0] if args else "")
    assert "No backup from before this panic was found" in content
    assert "Nothing was changed" in content
    assert interaction.original_edits == []


def test_no_backups_at_all_answers_plainly(backup_data, panic_state):
    view = runtime.PanicRestoreBackupView(GID)
    interaction = FakeInteraction()
    _press(view, interaction)
    args, kwargs = interaction.response.messages[0]
    content = kwargs.get("content") or (args[0] if args else "")
    assert "No backup from before this panic was found" in content
    assert interaction.original_edits == []


# ---------------------------------------------------------------------------
# Press → the real restore flow opens for the pre-panic snapshot
# ---------------------------------------------------------------------------

def test_press_opens_restore_flow_for_recorded_pre_panic_snapshot(backup_data, panic_state):
    panic_state["pre_panic_backup_id"] = 5
    backup_data.append(backup_row(5, NOW - timedelta(hours=2), label="Before the raid"))
    backup_data.append(backup_row(6, NOW - timedelta(hours=1), label="Also before"))
    view = runtime.PanicRestoreBackupView(GID)
    interaction = FakeInteraction()
    _press(view, interaction)
    # The real opener edited the response with the mode screen for #5 —
    # the recorded pre-panic snapshot, not the newest backup overall.
    assert interaction.original_edits, "restore flow opener produced no edit"
    payload = interaction.original_edits[-1]
    mode_view = payload.get("view")
    assert isinstance(mode_view, ui.RestoreModeView)
    assert mode_view.backup["backup_id"] == 5
    assert "Before the raid" in str(payload["embed"].title)


def test_press_falls_back_to_newest_backup_before_panic_start(backup_data, panic_state):
    # Panic engaged before the recording existed: resolve at press time.
    panic_state["pre_panic_backup_id"] = 0
    backup_data.append(backup_row(9, NOW + timedelta(minutes=5), label="During attack"))
    backup_data.append(backup_row(5, NOW - timedelta(hours=2), label="Safe one"))
    backup_data.append(backup_row(4, NOW - timedelta(hours=3), label="Older"))
    view = runtime.PanicRestoreBackupView(GID)
    interaction = FakeInteraction()
    _press(view, interaction)
    payload = interaction.original_edits[-1]
    mode_view = payload.get("view")
    assert isinstance(mode_view, ui.RestoreModeView)
    assert mode_view.backup["backup_id"] == 5


def test_mode_view_preview_step_builds_plan_for_pre_panic_snapshot(backup_data, panic_state, monkeypatch):
    """Continue the real chain one step: Restore Plan on the opened mode
    view builds the plan preview for the same backup (engine plan
    builder stubbed at the data layer, as in test_server_backup_ui)."""
    panic_state["pre_panic_backup_id"] = 5
    backup_data.append(backup_row(5, NOW - timedelta(hours=2)))
    view = runtime.PanicRestoreBackupView(GID)
    interaction = FakeInteraction()
    _press(view, interaction)
    mode_view = interaction.original_edits[-1]["view"]
    assert isinstance(mode_view, ui.RestoreModeView)

    edits: list = []

    async def fake_require(_interaction):
        return True

    async def fake_defer(_interaction):
        return None

    async def fake_edit(_interaction, *, embed, view):
        edits.append((embed, view))

    monkeypatch.setattr(ui, "_require_setup_permission", fake_require)
    monkeypatch.setattr(ui, "_safe_defer_update", fake_defer)
    monkeypatch.setattr(ui, "_edit", fake_edit)
    plan_calls: list = []

    def fake_plan(guild, snapshot, *, mode):
        plan_calls.append(mode)
        return [{
            "kind": "channel", "key": "chan:2", "action": "create",
            "status": "changed", "target_id": None, "before": {}, "after": {},
            "blockers": [],
        }]

    monkeypatch.setattr(ui.restore_engine, "build_restore_plan", fake_plan)
    preview = next(
        c for c in mode_view.children
        if str(getattr(c, "label", "")) == "Restore Plan"
    )
    run(preview.callback(FakeInteraction()))
    assert plan_calls == ["all"]
    embed, plan_view = edits[-1]
    assert isinstance(plan_view, ui.RestorePlanView)
    assert plan_view.backup["backup_id"] == 5
    assert "Restore Plan" in str(embed.title)
    # The press chain so far restored nothing: the plan view is a
    # preview, and its next step is a safety check, not an apply.
    assert plan_view.plan[0]["action"] == "create"


# ---------------------------------------------------------------------------
# Engage time: recording + the post carries the button
# ---------------------------------------------------------------------------

def test_engage_records_pre_panic_backup_and_post_message(backup_data, monkeypatch):
    backup_data.append(backup_row(6, NOW + timedelta(days=30), label="Future"))
    backup_data.append(backup_row(5, datetime.now(timezone.utc) - timedelta(hours=2)))
    backup_data.append(backup_row(4, datetime.now(timezone.utc) - timedelta(hours=3)))
    config: dict[str, Any] = {}
    upserts: list[dict[str, Any]] = []

    async def fake_config(guild_id, refresh=False):
        return dict(config)

    async def fake_upsert(guild_id, patch):
        config.update(patch)
        upserts.append(dict(patch))
        return dict(config)

    posts: list = []

    async def fake_post(guild, embed, view=None, **kwargs):
        posts.append((embed, view))
        return SimpleNamespace(id=999)

    monkeypatch.setattr(panic, "get_guild_config", fake_config)
    monkeypatch.setattr(panic, "upsert_guild_config", fake_upsert)
    monkeypatch.setattr(panic, "_post_modlog", fake_post)
    guild = SimpleNamespace(
        id=GID, channels=[], default_role=SimpleNamespace(id=GID),
        edit=AsyncMock(),
    )
    result = run(panic.engage_panic_mode(guild, actor=SimpleNamespace(id=77)))
    assert result["status"] == "engaged"
    first = upserts[0]
    assert first[panic.PANIC_PRE_PANIC_BACKUP_ID_KEY] == 5  # newest before engage, future row excluded
    assert first[panic.PANIC_MESSAGE_ID_KEY] == 0
    assert upserts[-1][panic.PANIC_MESSAGE_ID_KEY] == 999
    # The panic post itself carries the button.
    assert posts, "panic post was not posted"
    _embed, view = posts[0]
    assert isinstance(view, runtime.PanicRestoreBackupView)
    assert view.children[0].custom_id == f"dank_panic:restore_backup:{GID}"


def test_resolve_pre_panic_backup_id_requires_parseable_panic_start(backup_data):
    backup_data.append(backup_row(5, NOW - timedelta(hours=1)))
    assert run(panic.resolve_pre_panic_backup_id(GID, "not-a-date")) == 0
    assert run(panic.resolve_pre_panic_backup_id(GID, NOW.isoformat())) == 5
    assert run(panic.resolve_pre_panic_backup_id(GID, (NOW - timedelta(hours=2)).isoformat())) == 0


# ---------------------------------------------------------------------------
# Restart re-registration (worker reconcile)
# ---------------------------------------------------------------------------

def test_worker_tick_reregisters_panic_restore_view(monkeypatch, panic_state):
    runtime._registered_panic_views.clear()
    panic_state["message_id"] = 999

    async def fake_config(guild_id):
        return {}

    async def fake_pending():
        return []

    monkeypatch.setattr(runtime, "get_guild_config", fake_config)
    monkeypatch.setattr(runtime.svc, "pending_quarantine", fake_pending)
    added: list = []
    bot = SimpleNamespace(
        guilds=[SimpleNamespace(id=GID)],
        add_view=lambda view, message_id=None: added.append((view, message_id)),
    )
    run(runtime._tick(bot))
    assert len(added) == 1
    view, message_id = added[0]
    assert isinstance(view, runtime.PanicRestoreBackupView)
    assert message_id == 999
    # Second tick in the same process does not double-register.
    run(runtime._tick(bot))
    assert len(added) == 1
    runtime._registered_panic_views.clear()
