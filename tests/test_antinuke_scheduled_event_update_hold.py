from __future__ import annotations

"""Repro: Dec 28, 2026 false self-ejection on ``scheduled_event_update``.

An owner-directed out-of-process script (NYE lineup post) PATCHed a guild
scheduled event's description with the bot token via raw REST, without
pre-registering in the external provenance store. The audit entry attributed
the update to the bot identity with no provenance at all, and the
zero-damage runtime treated it exactly like a destructive compromise
action: durable quarantine + self-ejection from The 420 Lobby.

Expected after the fix:
- a ``scheduled_event_update`` that does not cancel the event is a
  non-destructive, fully reversible mutation -> safety hold + owner alert,
  never quarantine/self-ejection;
- a ``scheduled_event_update`` whose change set cancels the event keeps
  the unchanged fail-closed quarantine + self-ejection path;
- destructive actions (``channel_delete``) are unchanged;
- the PR #991 external registration store DOES cover
  ``scheduled_event_update`` (exact registration is trusted upstream), so
  tooling that pre-registers is unaffected.
"""

import asyncio
from types import SimpleNamespace

from stoney_verify import anti_nuke
from stoney_verify import anti_nuke_external_provenance as external
from stoney_verify import anti_nuke_self_action_runtime as self_action
from stoney_verify import anti_nuke_zero_damage_runtime as runtime


class FakeGuild:
    def __init__(self, guild_id: int = 7) -> None:
        self.id = guild_id
        self.owner_id = 999
        self.leave_calls = 0

    async def leave(self) -> None:
        self.leave_calls += 1


class FakeBot:
    def __init__(self, user_id: int = 55) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.http = SimpleNamespace()
        self.guilds = []
        self.listeners: list[tuple[object, str]] = []

    def add_listener(self, listener, event_name: str) -> None:
        self.listeners.append((listener, event_name))

    def get_user(self, _user_id: int):
        return None

    async def fetch_user(self, _user_id: int):
        return None

    def get_channel(self, _channel_id: int):
        return None


def _healthy_bot() -> FakeBot:
    bot = FakeBot()
    setattr(bot, self_action._INSTALL_FLAG, True)  # noqa: SLF001
    setattr(bot.http, self_action._HTTP_PATCH_FLAG, True)  # noqa: SLF001
    return bot


def _reset() -> None:
    runtime._EJECTION_IN_PROGRESS.clear()  # noqa: SLF001
    runtime._WARNED.clear()  # noqa: SLF001
    self_action._COMPROMISE_GUILDS.clear()  # noqa: SLF001
    self_action._PENDING.clear()  # noqa: SLF001
    self_action._EXPECTED_SIDE_EFFECTS.clear()  # noqa: SLF001


def _entry(guild, action, *, target_id=None, reason="", after=None):
    return SimpleNamespace(
        guild=guild,
        action=SimpleNamespace(name=action),
        user=SimpleNamespace(id=55),
        user_id=55,
        target=(SimpleNamespace(id=target_id) if target_id is not None else None),
        reason=reason,
        extra=None,
        before=SimpleNamespace(),
        after=SimpleNamespace(**(after or {})),
    )


def _run_unmatched(monkeypatch, bot, guild, entry, action):
    persisted: list[tuple[int, str]] = []
    incidents: list[dict] = []

    async def settings(_guild_id: int):
        return {"antinuke_enabled": True, "antinuke_mode": "contain"}

    async def persist(guild_id: int, action_name: str):
        persisted.append((guild_id, action_name))
        return 0

    async def no_warning(*_args, **_kwargs):
        return None

    async def post(_guild, **kwargs):
        incidents.append(kwargs)

    monkeypatch.setattr(anti_nuke, "get_antinuke_settings", settings)
    monkeypatch.setattr(runtime, "_persist_quarantine", persist)
    monkeypatch.setattr(runtime, "_warn_owner", no_warning)
    monkeypatch.setattr(anti_nuke, "_post_incident", post)

    asyncio.run(runtime._unmatched_self_action(bot, guild, entry, action))  # noqa: SLF001
    return persisted, incidents


def test_description_only_scheduled_event_update_holds_not_ejects(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    entry = _entry(
        guild,
        "scheduled_event_update",
        target_id=1583590393214144514,
        after={"description": "Die Hard, the members' vote winner"},
    )
    persisted, incidents = _run_unmatched(
        monkeypatch, bot, guild, entry, "scheduled_event_update"
    )
    assert persisted == []
    assert guild.leave_calls == 0
    assert guild.id not in self_action._COMPROMISE_GUILDS  # noqa: SLF001
    assert incidents, "a safety-hold incident must be posted for the owner"
    assert "non-destructive-scheduled-event-update" in str(
        incidents[0].get("details") or ""
    )


def test_scheduled_event_update_without_diff_still_holds(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    entry = _entry(guild, "scheduled_event_update", target_id=4242)
    persisted, _incidents = _run_unmatched(
        monkeypatch, bot, guild, entry, "scheduled_event_update"
    )
    assert persisted == []
    assert guild.leave_calls == 0


def test_scheduled_event_cancellation_still_ejects(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    cancelled = SimpleNamespace(name="cancelled", value=4)
    entry = _entry(
        guild,
        "scheduled_event_update",
        target_id=4242,
        after={"status": cancelled},
    )
    persisted, _incidents = _run_unmatched(
        monkeypatch, bot, guild, entry, "scheduled_event_update"
    )
    assert persisted == [(guild.id, "scheduled_event_update")]
    assert guild.leave_calls == 1


def test_external_registration_covers_scheduled_event_update(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(
        "DANK_ANTINUKE_EXTERNAL_PROVENANCE_FILE",
        str(tmp_path / "external_provenance.json"),
    )
    nonce = external.register_external_action(
        7,
        "scheduled_event_update",
        target_key="id:4242",
        actor_id=1234,
        source="nye-lineup",
    )
    assert nonce
    state, record = external.find_registration(7, "scheduled_event_update", "id:4242")
    assert state == "exact"
    assert record is not None and record["actor_id"] == 1234
