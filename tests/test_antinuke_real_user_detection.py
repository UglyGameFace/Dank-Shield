from __future__ import annotations

"""Real-user detection for AntiNuke self-attributed audit actions.

Covers the Dec 25 failure shape: a protected action performed with the bot
identity from outside the running bot process (out-of-process tooling) was
indistinguishable from token compromise, so the bot quarantined and
self-ejected. These tests pin the designed behavior:

(a) an out-of-process action pre-registered with its initiating user is
    trusted, produces no ejection, and names the actor;
(b) a registration that is close but not exact produces a safety hold plus
    an owner alert naming the actor, and no ejection;
(c) a completely unknown actor still takes the unchanged fail-closed
    quarantine + self-ejection path;
(d) in-process actions behave exactly as before, with the initiating user
    recorded on the authorization when one is set.
"""

import asyncio
import time
from types import SimpleNamespace

from stoney_verify import anti_nuke_external_provenance as external
from stoney_verify import anti_nuke_self_action_runtime as self_action
from stoney_verify import anti_nuke_zero_damage_runtime as runtime

GUILD_ID = 7
CHANNEL_ID = 42
ACTOR_ID = 1234


class FakeGuild:
    def __init__(self, guild_id: int = GUILD_ID) -> None:
        self.id = guild_id
        self.owner_id = 999
        self.leave_calls = 0

    async def leave(self) -> None:
        self.leave_calls += 1


class FakeOwner:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(str(message))


class FakeBot:
    def __init__(self, user_id: int = 55) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.http = SimpleNamespace()
        self.guilds = []
        self.listeners: list[tuple[object, str]] = []
        self.owner = FakeOwner()

    def add_listener(self, listener, event_name: str) -> None:
        self.listeners.append((listener, event_name))

    def get_user(self, user_id: int):
        return self.owner if user_id == 999 else None

    async def fetch_user(self, user_id: int):
        return self.owner if user_id == 999 else None

    def get_channel(self, _channel_id: int):
        return None


def _healthy_bot() -> FakeBot:
    bot = FakeBot()
    setattr(bot, self_action._INSTALL_FLAG, True)  # noqa: SLF001
    setattr(bot.http, self_action._HTTP_PATCH_FLAG, True)  # noqa: SLF001
    setattr(discord_webhook_class(), self_action._WEBHOOK_PATCH_FLAG, True)  # noqa: SLF001
    return bot


def discord_webhook_class():
    import discord

    return discord.Webhook


def _entry(guild, action: str, *, target_id: int | None = None, reason: str = ""):
    return SimpleNamespace(
        guild=guild,
        action=SimpleNamespace(name=action),
        user=SimpleNamespace(id=55),
        user_id=55,
        target=(SimpleNamespace(id=target_id) if target_id is not None else None),
        reason=reason,
        extra=None,
    )


def _reset(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(
        "DANK_ANTINUKE_EXTERNAL_PROVENANCE_FILE",
        str(tmp_path / "external_provenance.json"),
    )
    monkeypatch.setenv(
        "DANK_ANTINUKE_COMPROMISE_STATE_FILE",
        str(tmp_path / "quarantine.json"),
    )
    self_action._PENDING.clear()  # noqa: SLF001
    self_action._EXPECTED_SIDE_EFFECTS.clear()  # noqa: SLF001
    self_action._COMPROMISE_GUILDS.clear()  # noqa: SLF001
    runtime._EJECTION_IN_PROGRESS.clear()  # noqa: SLF001
    runtime._WARNED.clear()  # noqa: SLF001


def _contain_settings(monkeypatch) -> None:
    async def settings(_gid):
        return {"antinuke_enabled": True, "antinuke_mode": "contain"}

    monkeypatch.setattr(runtime, "_settings_fail_closed", settings)


# (a) Registered outside action with an initiating user: trusted, no ejection.


def test_registered_external_action_with_marker_is_trusted(monkeypatch, tmp_path, capsys) -> None:
    _reset(monkeypatch, tmp_path)
    bot = _healthy_bot()
    guild = FakeGuild()
    nonce = external.register_external_action(
        GUILD_ID,
        "channel_delete",
        target_key=f"id:{CHANNEL_ID}",
        actor_id=ACTOR_ID,
        source="external-tool",
    )
    entry = _entry(
        guild,
        "channel_delete",
        target_id=CHANNEL_ID,
        reason=f"scheduled cleanup [DSA:{nonce}]",
    )
    unmatched: list[str] = []

    async def record_unmatched(_bot, _guild, _entry, action_name):
        unmatched.append(action_name)

    monkeypatch.setattr(self_action, "_unmatched_self_action", record_unmatched)
    asyncio.run(self_action._audit_guard(bot, entry))  # noqa: SLF001

    assert unmatched == []
    assert guild.leave_calls == 0
    # One-time: the registration is consumed and cannot be replayed.
    assert external.lookup_by_nonce(nonce) is None
    out = capsys.readouterr().out
    assert f"actor={ACTOR_ID}" in out


def test_registered_external_action_reasonless_exact_is_trusted(monkeypatch, tmp_path) -> None:
    _reset(monkeypatch, tmp_path)
    bot = _healthy_bot()
    guild = FakeGuild()
    external.register_external_action(
        GUILD_ID,
        "channel_delete",
        target_key=f"id:{CHANNEL_ID}",
        actor_id=ACTOR_ID,
        source="external-tool",
    )
    entry = _entry(guild, "channel_delete", target_id=CHANNEL_ID, reason="")
    unmatched: list[str] = []

    async def record_unmatched(_bot, _guild, _entry, action_name):
        unmatched.append(action_name)

    monkeypatch.setattr(self_action, "_unmatched_self_action", record_unmatched)
    asyncio.run(self_action._audit_guard(bot, entry))  # noqa: SLF001

    assert unmatched == []
    assert guild.leave_calls == 0


# (b) Close-but-not-exact registration: safety hold + owner alert, no ejection.


def test_partial_registration_holds_and_alerts_owner(monkeypatch, tmp_path) -> None:
    _reset(monkeypatch, tmp_path)
    _contain_settings(monkeypatch)
    bot = _healthy_bot()
    guild = FakeGuild()
    # Registered for a different channel than the one actually deleted.
    external.register_external_action(
        GUILD_ID,
        "channel_delete",
        target_key="id:43",
        actor_id=ACTOR_ID,
        source="external-tool",
    )
    entry = _entry(guild, "channel_delete", target_id=CHANNEL_ID, reason="")

    incidents: list[dict] = []
    ejections: list[str] = []
    quarantines: list[str] = []

    async def record_incident(_guild, **kwargs):
        incidents.append(dict(kwargs))

    async def record_ejection(_bot, _guild, action_name):
        ejections.append(action_name)
        return True

    async def record_quarantine(_gid, action_name):
        quarantines.append(action_name)
        return int(time.time()) + 1800

    monkeypatch.setattr(runtime.anti_nuke, "_post_incident", record_incident)
    monkeypatch.setattr(runtime, "attempt_quarantine_ejection", record_ejection)
    monkeypatch.setattr(runtime, "_persist_quarantine", record_quarantine)

    asyncio.run(runtime._unmatched_self_action(bot, guild, entry, "channel_delete"))  # noqa: SLF001

    assert ejections == []
    assert quarantines == []
    assert guild.leave_calls == 0
    assert len(incidents) == 1
    assert "Safety Hold" in str(incidents[0].get("title") or "")
    assert "external-registration-partial-match" in str(incidents[0].get("details") or "")
    assert str(ACTOR_ID) in str(incidents[0].get("details") or "")
    # The owner alert names the actor behind the near-miss registration.
    assert any(str(ACTOR_ID) in message for message in bot.owner.sent)


# (c) Completely unknown actor: fail-closed path unchanged.


def test_unknown_actor_still_quarantines_and_ejects(monkeypatch, tmp_path) -> None:
    _reset(monkeypatch, tmp_path)
    _contain_settings(monkeypatch)
    bot = _healthy_bot()
    guild = FakeGuild()
    entry = _entry(guild, "channel_delete", target_id=CHANNEL_ID, reason="")

    holds: list[str] = []
    ejections: list[str] = []
    quarantines: list[str] = []

    async def record_hold(_bot, _guild, _entry, action_name, blockers, diagnostics):
        holds.append(action_name)

    async def record_ejection(_bot, _guild, action_name):
        ejections.append(action_name)
        return True

    async def record_quarantine(_gid, action_name):
        quarantines.append(action_name)
        return int(time.time()) + 1800

    monkeypatch.setattr(runtime, "_post_provenance_safety_hold", record_hold)
    monkeypatch.setattr(runtime, "attempt_quarantine_ejection", record_ejection)
    monkeypatch.setattr(runtime, "_persist_quarantine", record_quarantine)

    asyncio.run(runtime._unmatched_self_action(bot, guild, entry, "channel_delete"))  # noqa: SLF001

    assert holds == []
    assert quarantines == ["channel_delete"]
    assert ejections == ["channel_delete"]


# (d) In-process actions: unchanged, now carrying the initiating user.


def test_in_process_authorization_roundtrip_unchanged() -> None:
    self_action._PENDING.clear()  # noqa: SLF001
    spec = self_action._spec(("channel_delete",), GUILD_ID, f"id:{CHANNEL_ID}")  # noqa: SLF001
    nonce, stamped = self_action._authorize(spec, "routine cleanup")  # noqa: SLF001
    assert f"[DSA:{nonce}]" in stamped
    assert "actor=" not in stamped
    guild = FakeGuild()
    entry = _entry(guild, "channel_delete", target_id=CHANNEL_ID, reason=stamped)
    assert self_action._consume(guild, entry, "channel_delete") is True  # noqa: SLF001


def test_in_process_authorization_records_initiating_user() -> None:
    self_action._PENDING.clear()  # noqa: SLF001
    spec = self_action._spec(("channel_delete",), GUILD_ID, f"id:{CHANNEL_ID}")  # noqa: SLF001
    with self_action.action_actor(ACTOR_ID, source="dashboard", job_id="job-1"):
        nonce, stamped = self_action._authorize(spec, "dashboard cleanup")  # noqa: SLF001
    assert f"actor={ACTOR_ID}" in stamped
    assert f"[DSA:{nonce}]" in stamped
    record = self_action._PENDING[nonce]  # noqa: SLF001
    assert record.actor_id == ACTOR_ID
    assert record.source == "dashboard"
    assert record.job_id == "job-1"
    guild = FakeGuild()
    entry = _entry(guild, "channel_delete", target_id=CHANNEL_ID, reason=stamped)
    assert self_action._consume(guild, entry, "channel_delete") is True  # noqa: SLF001


def test_clear_quarantine_removes_local_record(monkeypatch, tmp_path) -> None:
    _reset(monkeypatch, tmp_path)
    runtime._write_local(GUILD_ID, "channel_delete", int(time.time()) + 1800)  # noqa: SLF001
    assert runtime._local_active(GUILD_ID) is True  # noqa: SLF001
    assert runtime.clear_quarantine(GUILD_ID) is True
    assert runtime._local_active(GUILD_ID) is False  # noqa: SLF001
    assert runtime.clear_quarantine(GUILD_ID) is False
