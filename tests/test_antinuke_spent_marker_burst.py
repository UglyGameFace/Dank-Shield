from __future__ import annotations

"""Repro: burst ticket deletions whose genuine DSA marker outlives its
pending authorization must not be treated as an unknown actor.

Incident (2026-12-25 21:24 ET, The 420 Lobby): four DSA-marked staff
ticket-channel deletions in 20 seconds; the anti-nuke found no matching
record for one of them, self-ejected, and quarantined the guild. The
authorization ledger drops a nonce the moment it is consumed, cancelled
(e.g. an ``asyncio.wait_for`` timeout cancelling the ticket delete flow
after Discord already received the request), or pruned after completion —
and a later/replayed audit entry carrying that genuine marker is then
indistinguishable from a forged marker ("unknown" -> ejection).
"""

import asyncio
from types import SimpleNamespace

from stoney_verify import anti_nuke
from stoney_verify import anti_nuke_self_action_runtime as runtime
from stoney_verify import anti_nuke_zero_damage_runtime as hardening


class FakeHTTP:
    def __init__(self) -> None:
        self.calls: list[tuple[object, dict]] = []

    async def request(self, route, *args, **kwargs):
        _ = args
        self.calls.append((route, dict(kwargs)))
        return {"ok": True}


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
        self.http = FakeHTTP()
        self.guilds = []
        self.listeners: list[tuple[object, str]] = []

    def add_listener(self, listener, event_name: str) -> None:
        self.listeners.append((listener, event_name))

    def get_channel(self, _channel_id: int):
        return None

    def get_user(self, _user_id: int):
        return None


class FakeRoute:
    def __init__(self, method: str, path: str) -> None:
        self.method = method
        self.path = path
        self.url = f"https://discord.com/api/v10{path}"


def _entry(guild, *, action, target_id, reason, actor_id=55):
    return SimpleNamespace(
        id=1234,
        guild=guild,
        action=SimpleNamespace(name=action),
        user=SimpleNamespace(id=actor_id),
        user_id=actor_id,
        target=SimpleNamespace(id=target_id) if target_id is not None else None,
        reason=reason,
        extra=None,
    )


def _reset() -> None:
    runtime._PENDING.clear()  # noqa: SLF001
    runtime._EXPECTED_SIDE_EFFECTS.clear()  # noqa: SLF001
    runtime._COMPROMISE_GUILDS.clear()  # noqa: SLF001
    spent = getattr(runtime, "_SPENT", None)
    if spent is not None:
        spent.clear()


def _contain_settings(monkeypatch) -> None:
    async def settings(_guild_id: int):
        return {"antinuke_enabled": True, "antinuke_mode": "contain"}

    async def no_warning(*_args, **_kwargs):
        return None

    monkeypatch.setattr(anti_nuke, "get_antinuke_settings", settings)
    monkeypatch.setattr(runtime, "_warn_owner", no_warning)


def _ticket_delete_reason(target_id: int = 88) -> str:
    spec = runtime._spec(("channel_delete", "thread_delete"), 7, f"id:{target_id}")  # noqa: SLF001
    _nonce, reason = runtime._authorize(spec, "Deleted by staff")  # noqa: SLF001
    runtime._complete(_nonce)  # noqa: SLF001
    return reason


def test_burst_of_four_ticket_deletes_with_replayed_delivery_does_not_eject(
    monkeypatch,
) -> None:
    """The incident shape: 4 rapid deletes, one audit entry delivered twice."""
    _reset()
    _contain_settings(monkeypatch)
    bot = FakeBot()
    guild = FakeGuild(7)

    reasons = {tid: _ticket_delete_reason(tid) for tid in (91, 94, 93, 88)}
    for tid in (91, 94, 93, 88):
        event = _entry(guild, action="channel_delete", target_id=tid, reason=reasons[tid])
        asyncio.run(runtime._audit_guard(bot, event))  # noqa: SLF001
    assert guild.leave_calls == 0

    # Gateway replay / redelivery of the last entry (same entry, same marker).
    replay = _entry(guild, action="channel_delete", target_id=88, reason=reasons[88])
    asyncio.run(runtime._audit_guard(bot, replay))  # noqa: SLF001

    assert guild.leave_calls == 0
    assert guild.id not in runtime._COMPROMISE_GUILDS  # noqa: SLF001


def test_cancelled_after_send_delete_marker_does_not_eject(monkeypatch) -> None:
    """wait_for cancellation drops the nonce, but Discord still deleted."""
    _reset()
    _contain_settings(monkeypatch)
    bot = FakeBot()
    guild = FakeGuild(7)
    captured: dict = {}

    class CancelledAfterSendHTTP:
        async def request(self, route, *args, **kwargs):
            _ = route, args
            captured.update(kwargs)
            raise asyncio.CancelledError()

    bot.http = CancelledAfterSendHTTP()
    assert runtime._patch_http(bot) is True  # noqa: SLF001

    async def run_cancelled() -> None:
        try:
            await bot.http.request(FakeRoute("DELETE", "/channels/88"), reason="Deleted by staff")
        except asyncio.CancelledError:
            return
        raise AssertionError("cancelled request must propagate cancellation")

    asyncio.run(run_cancelled())
    assert runtime._PENDING == {}  # noqa: SLF001

    event = _entry(
        guild, action="channel_delete", target_id=88, reason=str(captured["reason"])
    )
    asyncio.run(runtime._audit_guard(bot, event))  # noqa: SLF001

    assert guild.leave_calls == 0
    assert guild.id not in runtime._COMPROMISE_GUILDS  # noqa: SLF001


def test_late_audit_entry_after_pending_prune_does_not_eject(monkeypatch) -> None:
    """Audit receipt arriving after the 120s pending TTL is still ours."""
    _reset()
    _contain_settings(monkeypatch)
    bot = FakeBot()
    guild = FakeGuild(7)

    spec = runtime._spec(("channel_delete", "thread_delete"), 7, "id:88")  # noqa: SLF001
    nonce, reason = runtime._authorize(spec, "Deleted by staff")  # noqa: SLF001
    created = runtime._PENDING[nonce].created_at  # noqa: SLF001
    runtime._complete(nonce, created)  # noqa: SLF001
    # Pending proof expires at +120s; the audit entry only arrives at +150s.
    runtime._prune_pending(created + runtime._AUTH_TTL_SECONDS + 30.0)  # noqa: SLF001
    assert nonce not in runtime._PENDING  # noqa: SLF001

    event = _entry(guild, action="channel_delete", target_id=88, reason=reason)
    asyncio.run(runtime._audit_guard(bot, event))  # noqa: SLF001

    assert guild.leave_calls == 0
    assert guild.id not in runtime._COMPROMISE_GUILDS  # noqa: SLF001


def test_forged_never_minted_marker_still_ejects(monkeypatch) -> None:
    """Gate stays closed: a marker this process never issued still ejects."""
    _reset()
    _contain_settings(monkeypatch)
    bot = FakeBot()
    guild = FakeGuild(7)

    forged = _entry(
        guild,
        action="channel_delete",
        target_id=88,
        reason="Deleted by staff [DSA:0123456789abcdef01234567]",
    )
    asyncio.run(runtime._audit_guard(bot, forged))  # noqa: SLF001

    assert guild.leave_calls == 1
    assert guild.id in runtime._COMPROMISE_GUILDS  # noqa: SLF001


def test_spent_marker_reused_on_other_target_is_not_trusted() -> None:
    """A spent marker copied onto a different target must not consume."""
    _reset()
    bot = FakeBot()
    guild = FakeGuild(7)
    reason = _ticket_delete_reason(88)

    good = _entry(guild, action="channel_delete", target_id=88, reason=reason)
    assert runtime._consume(guild, good, "channel_delete") is True  # noqa: SLF001

    reuse = _entry(guild, action="channel_delete", target_id=89, reason=reason)
    assert runtime._consume_spent(guild, reuse, "channel_delete") is False  # noqa: SLF001

    diagnostics = runtime._provenance_diagnostics(guild, reuse, "channel_delete")  # noqa: SLF001
    assert diagnostics["marker_state"] == "spent_unmatched"


def test_spent_marker_scope_mismatch_is_safety_hold_not_ejection() -> None:
    """Zero-damage gate: spent-marker scope mismatch holds, never ejects."""
    _reset()
    guild = FakeGuild(7)
    bot = FakeBot()
    setattr(bot, runtime._INSTALL_FLAG, True)  # noqa: SLF001
    setattr(bot.http, runtime._HTTP_PATCH_FLAG, True)  # noqa: SLF001

    reason = _ticket_delete_reason(88)
    good = _entry(guild, action="channel_delete", target_id=88, reason=reason)
    assert runtime._consume(guild, good, "channel_delete") is True  # noqa: SLF001

    reuse = _entry(guild, action="channel_delete", target_id=89, reason=reason)
    blockers, diagnostics = hardening._self_ejection_safety(  # noqa: SLF001
        bot, guild, reuse, "channel_delete"
    )
    assert diagnostics["marker_state"] == "spent_unmatched"
    assert "spent-self-action-marker-scope-mismatch" in blockers
    assert guild.leave_calls == 0
