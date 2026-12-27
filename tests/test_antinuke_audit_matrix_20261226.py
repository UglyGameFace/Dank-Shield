from __future__ import annotations

"""Anti-nuke scenario audit matrix (2026-12-26 owner-ordered audit).

Every row is an automated scenario against the production composition
(self-action proof runtime + zero-damage gate), with mocked Discord
objects only. The central question per row: can any legitimate or
ambiguous path still end in the bot kicking itself out of a server?

Rows A3c and A5b are CHARACTERIZATION tests: they assert the current
(ejecting) behaviour for audit entries that arrive after the 300s spent
ledger has forgotten a genuine marker, or after an in-process restart
has wiped _PENDING/_SPENT. They are labelled as residual risks in the
audit report, not as passing safety rows.
"""

import asyncio
import time
from types import SimpleNamespace

import discord
import pytest

from stoney_verify import anti_nuke
from stoney_verify import anti_nuke_external_provenance as external
from stoney_verify import anti_nuke_guardian_runtime as guardian
from stoney_verify import anti_nuke_self_action_runtime as runtime
from stoney_verify import anti_nuke_zero_damage_runtime as hardening

BOT_ID = 55
OWNER_ID = 999

_MISSING = object()


@pytest.fixture(autouse=True)
def _restore_global_patches():
    """The production installers mutate module/class globals permanently
    (that is their design for a long-lived bot process). Snapshot and
    restore every global this file's installs touch so the matrix cannot
    leak state into the rest of the suite."""
    watched = [
        (runtime, "_unmatched_self_action"),
        (runtime, "_request_spec"),
        (runtime, "_PROTECTED_ACTIONS"),
        (runtime, "_LOCAL_PROVENANCE_ACTIONS"),
        (runtime, "_EXTERNAL_ONLY_PROTECTED_ACTIONS"),
        (runtime, hardening._SELF_FLAG),  # noqa: SLF001
        (guardian, "_ACTIONS"),
        (guardian, "_PANIC_WEIGHTS"),
        (guardian, "_PANIC_ACTIONS"),
        (guardian, "_PANIC_SEVERE_ACTIONS"),
        (guardian, "_GUILD_UPDATE_SECURITY_FIELDS"),
        (guardian, hardening._GUARDIAN_FLAG),  # noqa: SLF001
        (anti_nuke, "antinuke_permission_health"),
        (anti_nuke, hardening._HEALTH_FLAG),  # noqa: SLF001
        (discord.Webhook, "delete"),
        (discord.Webhook, "edit"),
        (discord.Webhook, runtime._WEBHOOK_PATCH_FLAG),  # noqa: SLF001
    ]
    snapshot = []
    for obj, name in watched:
        value = getattr(obj, name, _MISSING)
        if isinstance(value, (set, dict, frozenset)):
            value = type(value)(value)
        snapshot.append((obj, name, value))
    yield
    for obj, name, value in snapshot:
        if value is _MISSING:
            try:
                delattr(obj, name)
            except AttributeError:
                pass
        else:
            setattr(obj, name, value)
    _reset_state()


# ---------------------------------------------------------------------------
# Fakes / harness
# ---------------------------------------------------------------------------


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
        self.owner_id = OWNER_ID
        self.leave_calls = 0

    async def leave(self) -> None:
        self.leave_calls += 1


class FakeBot:
    def __init__(self, user_id: int = BOT_ID) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.http = FakeHTTP()
        self.guilds: list = []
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


def _entry(guild, *, action, target_id, reason, actor_id=BOT_ID, entry_id=1234):
    extra = None
    target = None
    if action in {"message_delete", "message_bulk_delete"}:
        extra = SimpleNamespace(channel=SimpleNamespace(id=target_id))
        target = SimpleNamespace(id=target_id)
    elif target_id is not None:
        target = SimpleNamespace(id=target_id)
    return SimpleNamespace(
        id=entry_id,
        guild=guild,
        action=SimpleNamespace(name=action),
        user=SimpleNamespace(id=actor_id),
        user_id=actor_id,
        target=target,
        reason=reason,
        extra=extra,
    )


def _reset_state() -> None:
    runtime._PENDING.clear()  # noqa: SLF001
    runtime._SPENT.clear()  # noqa: SLF001
    runtime._EXPECTED_SIDE_EFFECTS.clear()  # noqa: SLF001
    runtime._COMPROMISE_GUILDS.clear()  # noqa: SLF001
    hardening._EJECTION_IN_PROGRESS.clear()  # noqa: SLF001
    hardening._WARNED.clear()  # noqa: SLF001
    anti_nuke._SEEN_AUDIT_ENTRY_IDS.clear()  # noqa: SLF001
    anti_nuke._ACTION_WINDOWS.clear()  # noqa: SLF001
    anti_nuke._TRIGGER_COOLDOWNS.clear()  # noqa: SLF001


@pytest.fixture()
def rig(monkeypatch, tmp_path):
    """Production composition: self-action runtime + zero-damage gate."""
    _reset_state()
    incidents: list[dict] = []
    quarantines: list[int] = []

    async def settings(_guild_id: int):
        return {"antinuke_enabled": True, "antinuke_mode": "contain"}

    async def post_incident(_guild, **kwargs):
        incidents.append(kwargs)

    async def no_warn(*_args, **_kwargs):
        return None

    async def persist_quarantine(guild_id: int, _action: str):
        quarantines.append(int(guild_id))
        return int(time.time()) + 1800

    monkeypatch.setattr(anti_nuke, "get_antinuke_settings", settings)
    monkeypatch.setattr(anti_nuke, "_post_incident", post_incident)
    monkeypatch.setattr(runtime, "_warn_owner", no_warn)
    monkeypatch.setattr(hardening, "_warn_owner", no_warn)
    monkeypatch.setattr(hardening, "_persist_quarantine", persist_quarantine)
    monkeypatch.setenv(
        "DANK_ANTINUKE_EXTERNAL_PROVENANCE_FILE",
        str(tmp_path / "external_provenance.json"),
    )
    bot = FakeBot()
    runtime.install_anti_nuke_self_action_runtime(bot)
    hardening.install_anti_nuke_zero_damage_runtime(bot)
    rig_info = SimpleNamespace(
        bot=bot, incidents=incidents, quarantines=quarantines, tmp_path=tmp_path
    )
    return rig_info


def _authorize_complete(action, guild_id=7, target_id=4242, reason="staff action"):
    spec = runtime._spec((action,), guild_id, f"id:{target_id}")  # noqa: SLF001
    nonce, stamped = runtime._authorize(spec, reason)  # noqa: SLF001
    runtime._complete(nonce)  # noqa: SLF001
    return stamped


def _guard(bot, entry) -> None:
    asyncio.run(runtime._audit_guard(bot, entry))  # noqa: SLF001


# ---------------------------------------------------------------------------
# A1 — every protected action, valid nonce, normal timing
# ---------------------------------------------------------------------------


def test_a1_every_protected_action_with_valid_nonce_does_not_eject(rig):
    bot, guild = rig.bot, FakeGuild(7)
    actions = sorted(runtime._PROTECTED_ACTIONS)  # noqa: SLF001
    assert len(actions) >= 50  # enumerated from code, incl. zero-damage expansion
    for action in actions:
        _reset_state()
        stamped = _authorize_complete(action)
        entry = _entry(guild, action=action, target_id=4242, reason=stamped)
        _guard(bot, entry)
        assert guild.leave_calls == 0, f"{action} self-ejected on valid nonce"
        assert guild.id not in runtime._COMPROMISE_GUILDS  # noqa: SLF001


# ---------------------------------------------------------------------------
# A2 — rapid bursts, above and below thresholds, out-of-order delivery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action",
    [
        "channel_delete",
        "role_delete",
        "ban",
        "kick",
        "webhook_delete",
        "guild_update",
        "emoji_delete",
        "member_prune",
    ],
)
def test_a2_burst_of_six_out_of_order_does_not_eject(rig, action):
    bot, guild = rig.bot, FakeGuild(7)
    targets = [9100 + i for i in range(6)]
    reasons = {t: _authorize_complete(action, target_id=t) for t in targets}
    for t in reversed(targets):  # audit delivery out of order
        _guard(bot, _entry(guild, action=action, target_id=t, reason=reasons[t]))
    assert guild.leave_calls == 0


# ---------------------------------------------------------------------------
# A3 — late / replayed / pruned receipts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["role_delete", "ban", "guild_update"])
def test_a3a_replayed_entry_after_consume_does_not_eject(rig, action):
    bot, guild = rig.bot, FakeGuild(7)
    stamped = _authorize_complete(action)
    entry = _entry(guild, action=action, target_id=4242, reason=stamped)
    _guard(bot, entry)
    _guard(bot, _entry(guild, action=action, target_id=4242, reason=stamped))
    assert guild.leave_calls == 0


def test_a3b_late_entry_after_pending_prune_does_not_eject(rig):
    bot, guild = rig.bot, FakeGuild(7)
    spec = runtime._spec(("role_delete",), 7, "id:4242")  # noqa: SLF001
    nonce, stamped = runtime._authorize(spec, "staff action")  # noqa: SLF001
    created = runtime._PENDING[nonce].created_at  # noqa: SLF001
    runtime._complete(nonce, created)  # noqa: SLF001
    runtime._prune_pending(created + runtime._AUTH_TTL_SECONDS + 30.0)  # noqa: SLF001
    assert nonce not in runtime._PENDING  # noqa: SLF001
    _guard(bot, _entry(guild, action="role_delete", target_id=4242, reason=stamped))
    assert guild.leave_calls == 0


def test_a3c_characterization_entry_after_spent_expiry_ejects(rig):
    """RESIDUAL RISK (characterization): a genuine marker first delivered
    after the 300s spent TTL is indistinguishable from a forged one."""
    bot, guild = rig.bot, FakeGuild(7)
    stamped = _authorize_complete("channel_delete")
    nonce = stamped.split("[DSA:")[1].split("]")[0].lower()
    first = _entry(guild, action="channel_delete", target_id=4242, reason=stamped)
    assert runtime._consume(guild, first, "channel_delete") is True  # noqa: SLF001
    auth = runtime._SPENT[nonce]  # noqa: SLF001
    runtime._prune_spent(float(auth.spent_at) + runtime._SPENT_TTL_SECONDS + 1.0)  # noqa: SLF001
    assert nonce not in runtime._SPENT  # noqa: SLF001
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=stamped))
    assert guild.leave_calls == 1  # current behaviour; see audit report


# ---------------------------------------------------------------------------
# A4 — cancel-after-send across protected route families
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path,action,target_id",
    [
        ("DELETE", "/channels/8801", "channel_delete", 8801),
        ("DELETE", "/guilds/7/roles/8802", "role_delete", 8802),
        ("PUT", "/guilds/7/bans/8803", "ban", 8803),
        ("DELETE", "/guilds/7/members/8804", "kick", 8804),
        ("PATCH", "/guilds/7", "guild_update", 7),
        ("DELETE", "/guilds/7/emojis/8805", "emoji_delete", 8805),
        ("DELETE", "/guilds/7/stickers/8806", "sticker_delete", 8806),
        ("DELETE", "/guilds/7/integrations/8807", "integration_delete", 8807),
    ],
)
def test_a4_cancel_after_send_via_http_does_not_eject(
    rig, method, path, action, target_id
):
    bot, guild = rig.bot, FakeGuild(7)
    captured: dict = {}

    class CancelledAfterSendHTTP:
        async def request(self, route, *args, **kwargs):
            _ = route, args
            captured.update(kwargs)
            raise asyncio.CancelledError()

    # The rig bot's http is already patched; wrap the patched request so the
    # underlying transport cancels after the nonce was minted and stamped.
    patched = bot.http.request

    async def cancelling(route, *args, **kwargs):
        try:
            return await patched(route, *args, **kwargs)
        except Exception:
            raise

    bot.http = SimpleNamespace(request=None)
    # Rebuild a fresh bot whose transport cancels inside the guarded request.
    bot2 = FakeBot()
    bot2.http = CancelledAfterSendHTTP()
    assert runtime._patch_http(bot2) is True  # noqa: SLF001

    async def run_cancelled() -> None:
        with pytest.raises(asyncio.CancelledError):
            await bot2.http.request(
                FakeRoute(method, path), reason="staff action"
            )

    asyncio.run(run_cancelled())
    assert runtime._PENDING == {}  # noqa: SLF001
    entry = _entry(
        guild, action=action, target_id=target_id, reason=str(captured["reason"])
    )
    _guard(bot, entry)
    assert guild.leave_calls == 0


def test_a4b_webhook_delete_cancel_after_send_does_not_eject(rig):
    bot, guild = rig.bot, FakeGuild(7)
    spec = runtime._spec(("webhook_delete",), 7, "id:8808")  # noqa: SLF001
    nonce, stamped = runtime._authorize(spec, "staff action")  # noqa: SLF001
    runtime._cancel(nonce)  # noqa: SLF001
    _guard(bot, _entry(guild, action="webhook_delete", target_id=8808, reason=stamped))
    assert guild.leave_calls == 0


# ---------------------------------------------------------------------------
# A3d — reasonless message-delete receipts (sparse audit reasons)
# ---------------------------------------------------------------------------


def _message_delete_setup(rig, *, age_seconds: float):
    """A local message_delete whose audit entry carries no reason.

    Trust falls back to the expected-side-effect receipt (15s TTL) and,
    while the pending authorization is 'recent' (<=30s), to the
    zero-damage safety hold. Age both records to simulate late delivery.
    """
    bot = rig.bot
    guild = FakeGuild(7)
    spec = runtime._spec(("message_delete",), 7, "id:4242")  # noqa: SLF001
    nonce, _stamped = runtime._authorize(spec, "mod cleanup")  # noqa: SLF001
    runtime._complete(nonce)  # noqa: SLF001
    token = runtime._expect_side_effect(  # noqa: SLF001
        7, "message_delete", target_key="id:4242",
        source_action="local_message_delete",
    )
    runtime._complete_expected_side_effect(token)  # noqa: SLF001
    now = time.monotonic()
    runtime._PENDING[nonce].completed_at = now - age_seconds  # noqa: SLF001
    runtime._EXPECTED_SIDE_EFFECTS[token].completed_at = now - age_seconds  # noqa: SLF001
    entry = _entry(guild, action="message_delete", target_id=4242, reason="")
    return bot, guild, entry


def test_a3d_reasonless_message_delete_at_20s_holds_not_ejects(rig):
    bot, guild, entry = _message_delete_setup(rig, age_seconds=20.0)
    _guard(bot, entry)
    assert guild.leave_calls == 0
    assert any(
        "Safety Hold" in str(inc.get("title", "")) for inc in rig.incidents
    )


def test_a3d2_characterization_reasonless_message_delete_at_40s_ejects(rig):
    """RESIDUAL RISK (characterization): a reasonless message-delete
    audit entry first delivered >30s after completion has no live proof
    left (side-effect pruned at 15s, recent-window closed at 30s) and
    ejects. Same theoretical class as A3c/A5b: gateway audit delivery
    is near-real-time and no code path re-feeds old entries."""
    bot, guild, entry = _message_delete_setup(rig, age_seconds=40.0)
    _guard(bot, entry)
    assert guild.leave_calls == 1  # current behaviour; see audit report


# ---------------------------------------------------------------------------
# A5 — restart / state loss
# ---------------------------------------------------------------------------


def test_a5a_external_registration_survives_restart_state_loss(rig):
    """External registrations live in a file store: clearing every
    in-memory ledger (a restart) does not lose them."""
    bot, guild = rig.bot, FakeGuild(7)
    external.register_external_action(
        7, "channel_delete", target_key="id:4242", actor_id=777,
        source="external-tool",
    )
    _reset_state()  # in-memory state wiped; file store untouched
    rig.bot = bot
    entry = _entry(guild, action="channel_delete", target_id=4242, reason="")
    _guard(bot, entry)
    assert guild.leave_calls == 0


def test_a5b_characterization_restart_wipes_pending_and_spent(rig):
    """RESIDUAL RISK (characterization): _PENDING/_SPENT are in-memory
    only. A genuine entry first delivered after a restart ejects. No
    delivery mechanism for pre-restart entries exists in the codebase
    (the self-action guard is gateway-live only; no fetch re-feeds it) —
    see audit report."""
    bot, guild = rig.bot, FakeGuild(7)
    stamped = _authorize_complete("channel_delete")
    runtime._PENDING.clear()  # noqa: SLF001
    runtime._SPENT.clear()  # noqa: SLF001
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=stamped))
    assert guild.leave_calls == 1  # current behaviour; see audit report


# ---------------------------------------------------------------------------
# A6 — dashboard provenance (real user stamped)
# ---------------------------------------------------------------------------


def test_a6_dashboard_actor_is_stamped_and_trusted(rig):
    bot, guild = rig.bot, FakeGuild(7)
    with runtime.action_actor(777, source="dashboard", job_id="job-1"):
        spec = runtime._spec(("channel_delete",), 7, "id:4242")  # noqa: SLF001
        nonce, stamped = runtime._authorize(spec, "Deleted by staff")  # noqa: SLF001
        runtime._complete(nonce)  # noqa: SLF001
    auth = runtime._PENDING[nonce]  # noqa: SLF001
    assert auth.actor_id == 777 and auth.source == "dashboard"
    assert "actor=777" in stamped
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=stamped))
    assert guild.leave_calls == 0


# ---------------------------------------------------------------------------
# A7 — external pre-registration variants
# ---------------------------------------------------------------------------


def test_a7a_external_exact_nonce_stamped_is_trusted(rig):
    bot, guild = rig.bot, FakeGuild(7)
    nonce = external.register_external_action(
        7, "role_delete", target_key="id:4242", actor_id=888, source="tool"
    )
    entry = _entry(
        guild, action="role_delete", target_id=4242,
        reason=f"maintenance [DSA:{nonce}]",
    )
    _guard(bot, entry)
    assert guild.leave_calls == 0
    assert external.lookup_by_nonce(nonce) is None  # one-time consumption


def test_a7b_external_expired_registration_holds_not_ejects(rig):
    bot, guild = rig.bot, FakeGuild(7)
    nonce = external.register_external_action(
        7, "channel_delete", target_key="id:4242", actor_id=888,
        source="tool", ttl_seconds=30,
    )
    # Expire it 10s ago (inside the 300s grace): partial evidence.
    records = external._load_records()  # noqa: SLF001
    for record in records:
        if record["nonce"] == nonce:
            record["expires_at"] = time.time() - 10
    external._write_records(records)  # noqa: SLF001
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=""))
    assert guild.leave_calls == 0
    assert any(
        "Safety Hold" in str(inc.get("title", "")) for inc in rig.incidents
    )


def test_a7c_external_target_mismatch_holds_not_ejects(rig):
    bot, guild = rig.bot, FakeGuild(7)
    external.register_external_action(
        7, "channel_delete", target_key="id:1111", actor_id=888, source="tool"
    )
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=""))
    assert guild.leave_calls == 0
    assert any(
        "Safety Hold" in str(inc.get("title", "")) for inc in rig.incidents
    )


def test_a7d_external_guild_mismatch_registration_does_not_protect(rig):
    """By design: a registration for another guild is no evidence here;
    a reasonless self-attributed action remains ejection-grade."""
    bot, guild = rig.bot, FakeGuild(7)
    external.register_external_action(
        8, "channel_delete", target_key="id:4242", actor_id=888, source="tool"
    )
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=""))
    assert guild.leave_calls == 1


# ---------------------------------------------------------------------------
# A8 — actor context propagation
# ---------------------------------------------------------------------------


def test_a8a_no_actor_context_still_trusted(rig):
    bot, guild = rig.bot, FakeGuild(7)
    stamped = _authorize_complete("channel_delete")
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=stamped))
    assert guild.leave_calls == 0


def test_a8b_actor_context_copied_into_task_created_after_set(rig):
    guild = FakeGuild(7)
    captured: dict = {}

    async def scenario() -> None:
        token = runtime.set_action_actor(777, source="panel")
        try:
            async def mint() -> None:
                spec = runtime._spec(("channel_delete",), 7, "id:4242")  # noqa: SLF001
                nonce, _stamped = runtime._authorize(spec, "x")  # noqa: SLF001
                captured["actor"] = runtime._PENDING[nonce].actor_id  # noqa: SLF001

            await asyncio.create_task(mint())
        finally:
            runtime.reset_action_actor(token)

    asyncio.run(scenario())
    assert captured["actor"] == 777
    assert guild.leave_calls == 0


def test_a8c_actor_context_set_after_task_creation_is_lost_but_safe(rig):
    """Contextvar semantics: a task spawned before the actor was set does
    not see it. The nonce is still minted, so trust is unaffected — only
    actor naming is lost. No ejection."""
    bot, guild = rig.bot, FakeGuild(7)
    captured: dict = {}

    async def scenario() -> None:
        async def mint() -> None:
            spec = runtime._spec(("channel_delete",), 7, "id:4242")  # noqa: SLF001
            nonce, stamped = runtime._authorize(spec, "x")  # noqa: SLF001
            runtime._complete(nonce)  # noqa: SLF001
            captured["actor"] = runtime._PENDING[nonce].actor_id  # noqa: SLF001
            captured["stamped"] = stamped

        task = asyncio.create_task(mint())
        token = runtime.set_action_actor(777, source="panel")
        try:
            await task
        finally:
            runtime.reset_action_actor(token)

    asyncio.run(scenario())
    assert captured["actor"] == 0  # naming lost
    _guard(
        bot,
        _entry(guild, action="channel_delete", target_id=4242,
               reason=captured["stamped"]),
    )
    assert guild.leave_calls == 0  # trust intact


# ---------------------------------------------------------------------------
# B9–B11 — adversarial paths keep working
# ---------------------------------------------------------------------------


def test_b9_forged_marker_ejects_through_full_gate(rig):
    bot, guild = rig.bot, FakeGuild(7)
    entry = _entry(
        guild, action="channel_delete", target_id=4242,
        reason="Deleted by staff [DSA:0123456789abcdef01234567]",
    )
    _guard(bot, entry)
    assert guild.leave_calls == 1
    assert rig.quarantines == [7]


def test_b10_no_marker_no_registration_ejects(rig):
    bot, guild = rig.bot, FakeGuild(7)
    _guard(bot, _entry(guild, action="role_delete", target_id=4242, reason=""))
    assert guild.leave_calls == 1


@pytest.mark.parametrize(
    "entry_kwargs",
    [
        {"action": "channel_delete", "target_id": 9999},  # other target
        {"action": "role_delete", "target_id": 4242},     # other action
    ],
)
def test_b11_spent_marker_reuse_holds_never_trusts_never_ejects(rig, entry_kwargs):
    bot, guild = rig.bot, FakeGuild(7)
    stamped = _authorize_complete("channel_delete")
    _guard(bot, _entry(guild, action="channel_delete", target_id=4242, reason=stamped))
    assert guild.leave_calls == 0
    _guard(bot, _entry(guild, reason=stamped, **entry_kwargs))
    assert guild.leave_calls == 0
    assert any(
        "Safety Hold" in str(inc.get("title", "")) for inc in rig.incidents
    )


def test_b11b_spent_marker_in_other_guild_holds(rig):
    bot = rig.bot
    guild7, guild8 = FakeGuild(7), FakeGuild(8)
    stamped = _authorize_complete("channel_delete", guild_id=7)
    _guard(bot, _entry(guild7, action="channel_delete", target_id=4242, reason=stamped))
    _guard(bot, _entry(guild8, action="channel_delete", target_id=4242, reason=stamped))
    assert guild7.leave_calls == 0 and guild8.leave_calls == 0


# ---------------------------------------------------------------------------
# B12 — non-bot actors: thresholds, trust, modes (core engine)
# ---------------------------------------------------------------------------


def _core_settings(**overrides):
    base = {
        "antinuke_enabled": True,
        "antinuke_mode": "contain",
        "antinuke_window_seconds": 15,
        "antinuke_ban_threshold": 5,
        "antinuke_kick_threshold": 5,
        "antinuke_channel_delete_threshold": 3,
        "antinuke_role_delete_threshold": 3,
        "antinuke_webhook_create_threshold": 3,
        "antinuke_trusted_user_ids": [],
        "antinuke_trusted_role_ids": [],
        "antinuke_trusted_bot_ids": [],
        "antinuke_protect_role_escalation": True,
        "antinuke_strict_lockdown": False,
    }
    base.update(overrides)
    return base


@pytest.fixture()
def core_rig(monkeypatch):
    _reset_state()
    contained: list[int] = []
    incidents: list[dict] = []

    async def contain(_guild, actor, *, reason):
        contained.append(int(getattr(actor, "id", 0)))
        return ["removed member from server"], []

    async def post_incident(_guild, **kwargs):
        incidents.append(kwargs)

    monkeypatch.setattr(anti_nuke, "_contain_actor", contain)
    monkeypatch.setattr(anti_nuke, "_post_incident", post_incident)
    return SimpleNamespace(contained=contained, incidents=incidents)


def _core_event(settings, *, actor_id=31337, guild_id=7):
    guild = SimpleNamespace(id=guild_id, owner_id=OWNER_ID)
    entry = SimpleNamespace(user=SimpleNamespace(id=actor_id))
    return guild, entry


def _run_core(settings, *, actor_id=31337, guild_id=7, monkeypatch):
    async def get_settings(_gid):
        return settings

    monkeypatch.setattr(anti_nuke, "get_antinuke_settings", get_settings)
    guild, entry = _core_event(settings, actor_id=actor_id, guild_id=guild_id)
    return asyncio.run(
        anti_nuke._process_claimed_destructive_event(  # noqa: SLF001
            guild,
            entry=entry,
            action_key="channel_delete",
            action_label="Mass channel deletion",
            target_label="#x",
            threshold_key="antinuke_channel_delete_threshold",
        )
    )


def test_b12a_untrusted_actor_first_strike_contains(core_rig, monkeypatch):
    _run_core(_core_settings(), monkeypatch=monkeypatch)
    assert core_rig.contained == [31337]


def test_b12b_trusted_actor_below_threshold_not_contained(core_rig, monkeypatch):
    settings = _core_settings(antinuke_trusted_user_ids=[31337])
    _run_core(settings, monkeypatch=monkeypatch)
    _run_core(settings, monkeypatch=monkeypatch)
    assert core_rig.contained == []


def test_b12c_trusted_actor_at_threshold_contained(core_rig, monkeypatch):
    settings = _core_settings(antinuke_trusted_user_ids=[31337])
    for _ in range(3):
        _run_core(settings, monkeypatch=monkeypatch)
    assert core_rig.contained == [31337]


def test_b12d_alert_mode_never_contains(core_rig, monkeypatch):
    settings = _core_settings(antinuke_mode="alert")
    for _ in range(4):
        _run_core(settings, monkeypatch=monkeypatch)
    assert core_rig.contained == []
    assert core_rig.incidents  # but it does report


def test_b12e_disabled_never_processes(core_rig, monkeypatch):
    settings = _core_settings(antinuke_enabled=False)
    result = _run_core(settings, monkeypatch=monkeypatch)
    assert result is False
    assert core_rig.contained == []


# ---------------------------------------------------------------------------
# B13 — audit fetch failure / settings failure behaviour
# ---------------------------------------------------------------------------


def test_b13a_audit_fetch_failure_returns_none_not_actor():
    class ExplodingAuditGuild:
        id = 7
        owner_id = OWNER_ID

        def audit_logs(self, **_kwargs):
            raise RuntimeError("discord 500")

    result = asyncio.run(
        anti_nuke._find_recent_audit_entry(  # noqa: SLF001
            ExplodingAuditGuild(), "channel_delete", retries=2
        )
    )
    assert result is None  # no entry -> no attribution -> no action


def test_b13b_settings_failure_fails_closed_only_for_unmatched(monkeypatch):
    """Characterization: if settings cannot be read and no durable
    snapshot exists, the zero-damage gate synthesises enabled+contain.
    This only affects entries that already failed every proof check
    (legitimate entries consume their marker before settings are read)."""

    async def boom(_gid):
        raise RuntimeError("db down")

    monkeypatch.setattr(anti_nuke, "get_antinuke_settings", boom)
    from stoney_verify import anti_nuke_incident_runtime as incident

    monkeypatch.setattr(incident, "_read_security_snapshot", lambda _gid: None)
    result = asyncio.run(hardening._settings_fail_closed(7))  # noqa: SLF001
    assert result == {"antinuke_enabled": True, "antinuke_mode": "contain"}


# ---------------------------------------------------------------------------
# B14 — concurrent guilds isolation
# ---------------------------------------------------------------------------


def test_b14_guild_isolation_under_interleaved_bursts(rig):
    bot = rig.bot
    guild7, guild8 = FakeGuild(7), FakeGuild(8)
    reasons7 = {
        t: _authorize_complete("channel_delete", guild_id=7, target_id=t)
        for t in (101, 102)
    }
    reasons8 = {
        t: _authorize_complete("channel_delete", guild_id=8, target_id=t)
        for t in (101, 102)
    }
    _guard(bot, _entry(guild7, action="channel_delete", target_id=101, reason=reasons7[101]))
    _guard(bot, _entry(guild8, action="channel_delete", target_id=101, reason=reasons8[101]))
    _guard(bot, _entry(guild7, action="channel_delete", target_id=102, reason=reasons7[102]))
    _guard(bot, _entry(guild8, action="channel_delete", target_id=102, reason=reasons8[102]))
    assert guild7.leave_calls == 0 and guild8.leave_calls == 0

    # A genuine compromise verdict in guild 7 must not leak into guild 8.
    forged = _entry(
        guild7, action="channel_delete", target_id=101,
        reason="x [DSA:aaaaaaaaaaaaaaaaaaaaaaaa]",
    )
    _guard(bot, forged)
    assert guild7.leave_calls == 1 and guild8.leave_calls == 0
    stamped8 = _authorize_complete("channel_delete", guild_id=8, target_id=103)
    _guard(bot, _entry(guild8, action="channel_delete", target_id=103, reason=stamped8))
    assert guild8.leave_calls == 0


# ---------------------------------------------------------------------------
# B15 — re-entry / quarantine state
# ---------------------------------------------------------------------------


@pytest.fixture()
def quarantine_rig(monkeypatch, tmp_path):
    state_file = tmp_path / "quarantine.json"
    monkeypatch.setenv(
        "DANK_ANTINUKE_COMPROMISE_STATE_FILE", str(state_file)
    )

    async def empty_config(_gid, refresh=False):
        return {}

    from stoney_verify import guild_config

    monkeypatch.setattr(guild_config, "get_guild_config", empty_config)

    async def no_warn(*_args, **_kwargs):
        return None

    monkeypatch.setattr(hardening, "_warn_owner", no_warn)
    hardening._WARNED.clear()  # noqa: SLF001
    hardening._EJECTION_IN_PROGRESS.clear()  # noqa: SLF001
    runtime._COMPROMISE_GUILDS.clear()  # noqa: SLF001
    return SimpleNamespace(state_file=state_file)


def test_b15a_expired_quarantine_does_not_block_or_eject(quarantine_rig):
    hardening._write_local(7, "channel_delete", int(time.time()) - 10)  # noqa: SLF001
    assert asyncio.run(hardening.quarantine_active(7)) is False
    guild = FakeGuild(7)
    bot = SimpleNamespace(guilds=[guild])
    asyncio.run(hardening._reconcile_quarantine(bot))  # noqa: SLF001
    assert guild.leave_calls == 0


def test_b15b_active_quarantine_rejoin_ejects_by_design(quarantine_rig):
    hardening._write_local(7, "channel_delete", int(time.time()) + 600)  # noqa: SLF001
    assert asyncio.run(hardening.quarantine_active(7)) is True
    guild = FakeGuild(7)
    bot = SimpleNamespace(guilds=[guild])
    asyncio.run(hardening._reconcile_quarantine(bot))  # noqa: SLF001
    assert guild.leave_calls == 1  # intended: active quarantine re-entry
