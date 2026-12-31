"""Deepening Slice 8 (2026-12-31): security depth.

Covers the settings model (panic automation, acting raid mode,
honeypot), the pure decision helpers, the quarantine role-save
store against a fake DB, the runtime actions (honeypot spring, raid
activation + join enforcement, panic auto-trigger), the quarantine
restore button flow, and the real Protection Center view building
its Raid section with the five Slice 8 controls.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from stoney_verify import security_depth_runtime as runtime
from stoney_verify.services import security_depth_service as svc

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
GID = 1514374173517152418


# ---------------------------------------------------------------------------
# Settings model + pure helpers
# ---------------------------------------------------------------------------

def test_settings_defaults_are_todays_behaviour():
    s = svc.SecurityDepthSettings()
    assert s.panic_auto_trigger is False
    assert s.panic_auto_lift_minutes == 15
    assert s.raid_mode_enabled is False
    assert s.honeypot_channel_id == 0
    assert svc.settings_from_config({}) == s
    assert svc.settings_from_config(None) == s


def test_settings_parse_clamps_and_roundtrips():
    raw = {
        "panic_auto_trigger": True,
        "panic_auto_lift_minutes": 999,
        "raid_mode_enabled": True,
        "raid_min_account_age_days": 0,
        "raid_duration_minutes": 9999,
        "honeypot_channel_id": 42,
        "honeypot_action": "bogus",
        "honeypot_timeout_minutes": -5,
    }
    s = svc.parse_settings(raw)
    assert s.panic_auto_lift_minutes == svc.PANIC_AUTO_LIFT_MAX
    assert s.raid_min_account_age_days == 1
    assert s.raid_duration_minutes == 240
    assert s.honeypot_action == "timeout"
    assert s.honeypot_timeout_minutes == 1
    assert svc.parse_settings(svc.settings_payload(s)) == s


def test_panic_auto_lift_zero_means_never():
    s = svc.parse_settings({"panic_auto_lift_minutes": 0})
    assert s.panic_auto_lift_minutes == 0
    assert svc.panic_lift_due(engaged_at=NOW - timedelta(days=30), settings=s, now=NOW) is False
    s2 = svc.parse_settings({"panic_auto_lift_minutes": -3})
    assert s2.panic_auto_lift_minutes == 0


def test_panic_lift_due_maths():
    s = svc.SecurityDepthSettings(panic_auto_lift_minutes=15)
    assert svc.panic_lift_due(engaged_at=NOW - timedelta(minutes=14), settings=s, now=NOW) is False
    assert svc.panic_lift_due(engaged_at=NOW - timedelta(minutes=15), settings=s, now=NOW) is True
    assert svc.panic_lift_due(engaged_at=(NOW - timedelta(minutes=20)).isoformat(), settings=s, now=NOW) is True
    assert svc.panic_lift_due(engaged_at="not-a-date", settings=s, now=NOW) is False
    assert svc.panic_lift_due(engaged_at=None, settings=s, now=NOW) is False


def test_raid_active_and_account_age():
    until = (NOW + timedelta(minutes=5)).isoformat()
    assert svc.raid_active({svc.RAID_UNTIL_KEY: until}, now=NOW) is True
    assert svc.raid_active({svc.RAID_UNTIL_KEY: (NOW - timedelta(minutes=1)).isoformat()}, now=NOW) is False
    assert svc.raid_active({svc.RAID_UNTIL_KEY: ""}, now=NOW) is False
    assert svc.raid_active({}, now=NOW) is False
    assert svc.account_age_days(NOW - timedelta(days=3, hours=2), now=NOW) == 3
    assert svc.account_age_days(None, now=NOW) == 0


# ---------------------------------------------------------------------------
# Quarantine store (fake DB)
# ---------------------------------------------------------------------------

class _FakeCursor:
    def __init__(self, store):
        self.store = store
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        text = " ".join(str(sql).split()).lower()
        if text.startswith("insert into"):
            gid, uid, roles, reason = params
            self.store[(gid, uid)] = {
                "role_ids": list(roles), "reason": reason,
                "modlog_message_id": 0, "restored_at": None,
            }
        elif text.startswith("select role_ids"):
            row = self.store.get((params[0], params[1]))
            self._rows = [] if row is None else [(
                row["role_ids"], row["reason"], row["modlog_message_id"], row["restored_at"],
            )]
        elif "set modlog_message_id" in text:
            self.store[(params[1], params[2])]["modlog_message_id"] = params[0]
        elif "set restored_at" in text:
            self.store[(params[0], params[1])]["restored_at"] = NOW
        elif text.startswith("select guild_id, user_id, modlog_message_id"):
            self._rows = [
                (gid, uid, row["modlog_message_id"])
                for (gid, uid), row in self.store.items()
                if row["restored_at"] is None and row["modlog_message_id"] > 0
            ]
        elif text.startswith("select guild_id, user_id, role_ids"):
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConnection:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self.store)


@pytest.fixture()
def quarantine_store(monkeypatch):
    store: dict = {}
    monkeypatch.setattr(svc, "_connect", lambda: _FakeConnection(store))
    return store


def test_quarantine_save_fetch_restore_cycle(quarantine_store):
    svc.save_quarantine_sync(GID, 42, [GID, 7, 7, 9, -1], reason="mass channel delete")
    save = svc.fetch_quarantine_sync(GID, 42)
    assert save["role_ids"] == [7, 9]  # @everyone + dupes + junk dropped
    assert save["reason"] == "mass channel delete"
    assert save["restored_at"] is None
    svc.set_quarantine_message_sync(GID, 42, 555)
    assert svc.fetch_quarantine_sync(GID, 42)["modlog_message_id"] == 555
    pending = svc.pending_quarantine_sync()
    assert pending == [{"guild_id": GID, "user_id": 42, "modlog_message_id": 555}]
    svc.mark_quarantine_restored_sync(GID, 42)
    assert svc.fetch_quarantine_sync(GID, 42)["restored_at"] is not None
    assert svc.pending_quarantine_sync() == []
    assert svc.fetch_quarantine_sync(GID, 999) is None
    assert svc.quarantine_ready_sync() is True


# ---------------------------------------------------------------------------
# Runtime: honeypot
# ---------------------------------------------------------------------------

def _member(*, bot=False, staff=False, user_id=42):
    perms = SimpleNamespace(
        administrator=staff, manage_messages=False, manage_guild=False,
    )
    member = SimpleNamespace(
        id=user_id, bot=bot, guild_permissions=perms,
        timeout=AsyncMock(), __str__=lambda self: f"user{user_id}",
    )
    return member


def _message(*, channel_id=777, author=None, guild=None):
    return SimpleNamespace(
        guild=guild, author=author,
        channel=SimpleNamespace(id=channel_id),
        content="free nitro here", delete=AsyncMock(),
    )


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


@pytest.fixture()
def honeypot_env(monkeypatch):
    posts: list = []

    async def fake_config(guild_id):
        return {svc.SETTINGS_KEY: {"honeypot_channel_id": 777, "honeypot_action": "timeout", "honeypot_timeout_minutes": 30}}

    async def fake_post(guild, embed, view=None):
        posts.append(embed)
        return SimpleNamespace(id=1)

    monkeypatch.setattr(runtime, "get_guild_config", fake_config)
    monkeypatch.setattr(runtime, "_post_modlog", fake_post)
    guild = SimpleNamespace(id=GID, kick=AsyncMock())
    return guild, posts


def test_honeypot_times_out_trap_poster(honeypot_env):
    guild, posts = honeypot_env
    member = _member()
    message = _message(author=member, guild=guild)
    _run(runtime.on_message(message))
    message.delete.assert_awaited_once()
    member.timeout.assert_awaited_once()
    args, kwargs = member.timeout.await_args
    assert kwargs.get("reason", "").startswith("Honeypot")
    assert posts and "Honeypot sprung" in posts[0].title


def test_honeypot_kick_action(honeypot_env, monkeypatch):
    guild, posts = honeypot_env

    async def kick_config(guild_id):
        return {svc.SETTINGS_KEY: {"honeypot_channel_id": 777, "honeypot_action": "kick"}}

    monkeypatch.setattr(runtime, "get_guild_config", kick_config)
    member = _member()
    message = _message(author=member, guild=guild)
    _run(runtime.on_message(message))
    guild.kick.assert_awaited_once()
    member.timeout.assert_not_called()
    assert posts


def test_honeypot_ignores_staff_bots_and_other_channels(honeypot_env):
    guild, posts = honeypot_env
    staff_msg = _message(author=_member(staff=True), guild=guild)
    _run(runtime.on_message(staff_msg))
    staff_msg.delete.assert_not_called()
    bot_msg = _message(author=_member(bot=True), guild=guild)
    _run(runtime.on_message(bot_msg))
    bot_msg.delete.assert_not_called()
    wrong = _message(channel_id=123, author=_member(), guild=guild)
    _run(runtime.on_message(wrong))
    wrong.delete.assert_not_called()
    assert posts == []


# ---------------------------------------------------------------------------
# Runtime: raid mode + panic auto-trigger
# ---------------------------------------------------------------------------

@pytest.fixture()
def raid_env(monkeypatch):
    state: dict = {}

    async def fake_config(guild_id):
        return dict(state)

    async def fake_upsert(guild_id, patch):
        state.update(patch)
        return dict(state)

    pauses: list = []

    async def fake_pause(guild, paused):
        pauses.append(paused)

    posts: list = []

    async def fake_post(guild, embed, view=None):
        posts.append(embed)
        return SimpleNamespace(id=1)

    monkeypatch.setattr(runtime, "get_guild_config", fake_config)
    monkeypatch.setattr(runtime, "upsert_guild_config", fake_upsert)
    monkeypatch.setattr(runtime.panic_mode_runtime, "_set_invites_paused", fake_pause)
    monkeypatch.setattr(runtime, "_post_modlog", fake_post)
    return state, pauses, posts


def test_raid_mode_activates_only_when_enabled(raid_env):
    state, pauses, posts = raid_env
    guild = SimpleNamespace(id=GID)
    assert _run(runtime.maybe_activate_raid_mode(guild)) is False
    state[svc.SETTINGS_KEY] = {"raid_mode_enabled": True, "raid_duration_minutes": 30}
    assert _run(runtime.maybe_activate_raid_mode(guild)) is True
    assert pauses == [True]
    assert svc.raid_active(state, now=datetime.now(timezone.utc)) is True
    assert posts and "Raid mode ON" in posts[0].title
    # already active: no double activation
    assert _run(runtime.maybe_activate_raid_mode(guild)) is False


def test_enforce_raid_join_kicks_only_too_new_accounts(raid_env, monkeypatch):
    state, _, _ = raid_env
    state[svc.SETTINGS_KEY] = {"raid_min_account_age_days": 7}
    state[svc.RAID_UNTIL_KEY] = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    guild = SimpleNamespace(id=GID, kick=AsyncMock())
    young = SimpleNamespace(
        id=1, bot=False, guild=guild,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    old = SimpleNamespace(
        id=2, bot=False, guild=guild,
        created_at=datetime.now(timezone.utc) - timedelta(days=90),
    )
    note = _run(runtime.enforce_raid_join(young))
    assert "Raid mode kick" in note
    guild.kick.assert_awaited_once()
    assert _run(runtime.enforce_raid_join(old)) == ""
    state[svc.RAID_UNTIL_KEY] = ""
    assert _run(runtime.enforce_raid_join(young)) == ""


def test_maybe_auto_panic_respects_toggle(monkeypatch):
    guild = SimpleNamespace(id=GID)
    engaged: list = []

    async def fake_config(guild_id):
        return {svc.SETTINGS_KEY: {"panic_auto_trigger": True}}

    async def fake_state(guild_id):
        return {"active": False}

    async def fake_engage(g, actor=None):
        engaged.append(g.id)
        return {"status": "engaged"}

    monkeypatch.setattr(runtime, "get_guild_config", fake_config)
    monkeypatch.setattr(runtime.panic_mode_runtime, "get_panic_state", fake_state)
    monkeypatch.setattr(runtime.panic_mode_runtime, "engage_panic_mode", fake_engage)
    assert _run(runtime.maybe_auto_panic(guild)) is True
    assert engaged == [GID]

    async def fake_config_off(guild_id):
        return {svc.SETTINGS_KEY: {"panic_auto_trigger": False}}

    monkeypatch.setattr(runtime, "get_guild_config", fake_config_off)
    assert _run(runtime.maybe_auto_panic(guild)) is False


# ---------------------------------------------------------------------------
# Quarantine restore view
# ---------------------------------------------------------------------------

def test_quarantine_view_custom_id_roundtrip():
    view = runtime.QuarantineRestoreView(GID, 42)
    button = view.children[0]
    assert button.custom_id == f"dank_quarantine:restore:{GID}:42"
    assert view.timeout is None


# ---------------------------------------------------------------------------
# Protection Center: the Raid section really builds (PR #1019 pattern —
# the real view class, real section registry, real decoration)
# ---------------------------------------------------------------------------

def test_protection_center_raid_section_builds():
    from stoney_verify.commands_ext import public_protection_center as pc

    assert "raid" in pc._PROTECTION_SECTION_BUTTONS
    cfg = {svc.SETTINGS_KEY: {
        "panic_auto_trigger": True, "raid_mode_enabled": True,
        "honeypot_channel_id": 777,
    }}
    view = pc.ProtectionCenterView(author_id=1, cfg=cfg, spam={}, section="raid")
    ids = [str(getattr(c, "custom_id", "") or "") for c in view.children]
    for name in ("panic_auto", "panic_auto_lift", "raid_mode", "raid_settings", "honeypot"):
        assert f"dank_protection:{name}" in ids
    # R3 added the two join-gate controls to this section: 10 children.
    assert len(view.children) <= 10
    labels = {str(getattr(c, "custom_id", "")): str(getattr(c, "label", "")) for c in view.children}
    assert labels["dank_protection:panic_auto"].endswith("ON")
    assert labels["dank_protection:raid_mode"].endswith("ON")
    assert labels["dank_protection:honeypot"] == "Honeypot: Set"
    embed = pc._protection_embed(
        SimpleNamespace(id=GID), cfg, {}, "test", section="raid",
    )
    field_names = [f.name for f in embed.fields]
    assert "Panic automation & raid mode" in field_names
    assert "Honeypot & quarantine" in field_names
    # R3 added the join-gate status as this section's third field.
    assert "Join gate — acting on the risk score" in field_names
    assert len(embed.fields) <= 3
