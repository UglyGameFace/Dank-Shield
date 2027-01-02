from __future__ import annotations

"""Repro: Jan 2, 2027 false self-ejection on ``member_update``.

An owner-ordered seasonal rename pass for The 420 Lobby was run by
out-of-process tooling using the bot identity (raw REST from the bot's own
server) without pre-registering in the external provenance store. Exactly
two nickname-only edits landed (``710`` and ``Quinn3``), the audit entries
attributed them to the bot identity with no provenance at all, and the
zero-damage runtime treated them exactly like a destructive compromise
action: durable quarantine + self-ejection from The 420 Lobby.

Expected after the fix:
- a ``member_update`` whose diff is nickname-only is a low-damage, fully
  reversible mutation -> safety hold + owner alert, never
  quarantine/self-ejection;
- a ``member_update`` carrying any other field (timeout, roles, voice
  mute/deafen, ...) keeps the unchanged fail-closed quarantine +
  self-ejection path;
- a ``member_update`` with no readable diff is NOT proven nickname-only
  and also keeps the fail-closed path;
- destructive actions are unchanged;
- the PR #991 external registration store covers ``member_update``, so
  outside tooling that pre-registers is trusted upstream and unaffected;
- the bot's own in-process renames (seasonal_nicknames uses
  ``member.edit(nick=...)``) mint a self-action marker for
  ``member_update`` on the member PATCH route, so they never reach this
  gate at all.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from stoney_verify import anti_nuke
from stoney_verify import anti_nuke_external_provenance as external
from stoney_verify import anti_nuke_self_action_runtime as self_action
from stoney_verify import anti_nuke_zero_damage_runtime as runtime


class FakeGuild:
    def __init__(self, guild_id: int = 1514374173517152418) -> None:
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


def _entry(guild, *, target_id=None, before=None, after=None, changes=None):
    entry = SimpleNamespace(
        guild=guild,
        action=SimpleNamespace(name="member_update"),
        user=SimpleNamespace(id=55),
        user_id=55,
        target=(SimpleNamespace(id=target_id) if target_id is not None else None),
        reason="",
        extra=None,
        before=SimpleNamespace(**(before or {})),
        after=SimpleNamespace(**(after or {})),
    )
    if changes is not None:
        entry.changes = changes
    return entry


def _run_unmatched(monkeypatch, bot, guild, entry):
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

    asyncio.run(runtime._unmatched_self_action(bot, guild, entry, "member_update"))  # noqa: SLF001
    return persisted, incidents


def test_nickname_only_member_update_holds_not_ejects(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    entry = _entry(
        guild,
        target_id=710001,
        before={"nick": "710"},
        after={"nick": "✨ 710 ❄️"},
    )
    persisted, incidents = _run_unmatched(monkeypatch, bot, guild, entry)
    assert persisted == []
    assert guild.leave_calls == 0
    assert guild.id not in self_action._COMPROMISE_GUILDS  # noqa: SLF001
    assert incidents, "a safety-hold incident must be posted for the owner"
    assert "nickname-only-member-update" in str(incidents[0].get("details") or "")


def test_nickname_only_member_update_via_changes_diff_holds(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    changes = SimpleNamespace(
        before=SimpleNamespace(nick="Quinn3"),
        after=SimpleNamespace(nick="✨ Quinn3 ❄️"),
    )
    entry = _entry(guild, target_id=4242, changes=changes)
    # before/after on the entry itself carry no fields in this shape.
    persisted, _incidents = _run_unmatched(monkeypatch, bot, guild, entry)
    assert persisted == []
    assert guild.leave_calls == 0


def test_member_update_with_timeout_still_ejects(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    entry = _entry(
        guild,
        target_id=4242,
        before={"timed_out_until": None},
        after={"timed_out_until": future},
    )
    persisted, _incidents = _run_unmatched(monkeypatch, bot, guild, entry)
    assert persisted == [(guild.id, "member_update")]
    assert guild.leave_calls == 1


def test_member_update_nick_plus_timeout_still_ejects(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    entry = _entry(
        guild,
        target_id=4242,
        before={"nick": "710", "timed_out_until": None},
        after={"nick": "✨ 710 ❄️", "timed_out_until": future},
    )
    persisted, _incidents = _run_unmatched(monkeypatch, bot, guild, entry)
    assert persisted == [(guild.id, "member_update")]
    assert guild.leave_calls == 1


def test_member_update_with_roles_still_ejects(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    entry = _entry(
        guild,
        target_id=4242,
        before={"roles": []},
        after={"roles": [SimpleNamespace(id=123)]},
    )
    persisted, _incidents = _run_unmatched(monkeypatch, bot, guild, entry)
    assert persisted == [(guild.id, "member_update")]
    assert guild.leave_calls == 1


def test_member_update_without_readable_diff_still_ejects(monkeypatch) -> None:
    _reset()
    bot = _healthy_bot()
    guild = FakeGuild()
    entry = _entry(guild, target_id=4242)
    persisted, _incidents = _run_unmatched(monkeypatch, bot, guild, entry)
    assert persisted == [(guild.id, "member_update")]
    assert guild.leave_calls == 1


def test_classifier_shapes() -> None:
    guild = FakeGuild()
    nick_only = _entry(
        guild, before={"nick": "a"}, after={"nick": "b"}
    )
    assert runtime._member_update_is_nickname_only(nick_only) is True  # noqa: SLF001
    nick_and_mute = _entry(
        guild,
        before={"nick": "a", "mute": False},
        after={"nick": "b", "mute": True},
    )
    assert runtime._member_update_is_nickname_only(nick_and_mute) is False  # noqa: SLF001
    empty = _entry(guild)
    assert runtime._member_update_is_nickname_only(empty) is False  # noqa: SLF001


def test_external_registration_covers_member_update(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(
        "DANK_ANTINUKE_EXTERNAL_PROVENANCE_FILE",
        str(tmp_path / "external_provenance.json"),
    )
    nonce = external.register_external_action(
        1514374173517152418,
        "member_update",
        target_key="id:710001",
        actor_id=1234,
        source="seasonal-rename-pass",
    )
    assert nonce
    state, record = external.find_registration(
        1514374173517152418, "member_update", "id:710001"
    )
    assert state == "exact"
    assert record is not None and record["actor_id"] == 1234


def test_internal_member_nick_patch_carries_self_provenance() -> None:
    """The bot's own member.edit(nick=...) route mints a consumable marker."""

    class FakeRoute:
        def __init__(self, method: str, path: str) -> None:
            self.method = method
            self.path = path
            self.url = f"https://discord.com/api/v10{path}"

    _reset()
    bot = _healthy_bot()
    guild = SimpleNamespace(id=7)
    spec = self_action._request_spec(  # noqa: SLF001
        bot,
        FakeRoute("PATCH", "/guilds/7/members/88"),
        {"json": {"nick": "✨ test ❄️"}},
    )
    assert spec is not None
    assert spec.actions == frozenset({"member_update"})
    assert spec.target_key == "id:88"
    _nonce, reason = self_action._authorize(spec, "Seasonal server names")  # noqa: SLF001
    event = SimpleNamespace(target=SimpleNamespace(id=88), reason=reason)
    assert self_action._consume(guild, event, "member_update") is True  # noqa: SLF001
    assert self_action._PENDING == {}  # noqa: SLF001
