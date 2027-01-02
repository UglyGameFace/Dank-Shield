# tests/test_automations_20270102.py
"""Second-wave Slice 4 — automations (trigger → condition → action).

Covers: rule parsing (bad rows dropped, caps), save-time validation
with plain reasons, message/reaction matching with conditions,
schedule due + stamp behaviour, the runtime's loop safety (bot
authors never fire), cooldowns, join + schedule passes, coin/XP/role
actions through the real service entry points (faked at the module
boundary), the dashboard queue handlers (write → re-read → verify),
worker dispatch, and the audit log's mutating classification.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from stoney_verify import automations_dashboard as dash
from stoney_verify import automations_runtime as rt
from stoney_verify import automations_service as svc
from stoney_verify import dashboard_activity as da
from stoney_verify.workers import bot_command_worker as worker

GID = 123456789012345678
UID = 555000111222333
CHAN = 777000111222333
ROLE = 888000111222333


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _rule_payload(**overrides):
    payload = {
        "name": "Keyword hello",
        "trigger": {"type": "message_keyword", "keyword": "hello"},
        "conditions": {"cooldown_seconds": 60},
        "actions": [{"type": "send_message", "text": "Hi {user}!"}],
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Service: parsing + validation
# ---------------------------------------------------------------------------


def test_parse_drops_bad_rows_and_keeps_good():
    settings = svc.parse_settings(
        {
            "enabled": True,
            "rules": [
                _rule_payload(),
                {"id": "broken", "name": "Broken", "trigger": {"type": "nope"}, "actions": [{"type": "send_message", "text": "x"}]},
                {"id": "noact", "name": "No actions", "trigger": {"type": "member_join"}, "actions": []},
                "garbage",
            ],
        }
    )
    # _rule_payload has no id — rule_from_payload assigns ids; parse
    # requires one, so give the good row an id first.
    assert settings.rules == ()
    good = _rule_payload()
    good["id"] = "keyword-hello"
    settings = svc.parse_settings({"rules": [good, {"id": "broken"}]})
    assert [r.id for r in settings.rules] == ["keyword-hello"]
    assert settings.rules[0].trigger.keyword == "hello"


def test_rule_from_payload_assigns_unique_ids():
    first, err = svc.rule_from_payload(_rule_payload(), [])
    assert err == "" and first is not None and first.id == "keyword-hello"
    second, err = svc.rule_from_payload(_rule_payload(), [first.id])
    assert err == "" and second is not None and second.id != first.id


def test_rule_from_payload_plain_errors():
    rule, err = svc.rule_from_payload(_rule_payload(trigger={"type": "message_keyword"}), [])
    assert rule is None and "word or phrase" in err
    rule, err = svc.rule_from_payload(
        _rule_payload(actions=[{"type": "send_message", "text": "hey {nickname}"}]), []
    )
    assert rule is None and "{nickname}" in err
    rule, err = svc.rule_from_payload(
        _rule_payload(actions=[{"type": "give_coins", "amount": 0}]), []
    )
    assert rule is None and "between 1 and" in err
    rule, err = svc.rule_from_payload(
        _rule_payload(
            trigger={"type": "schedule", "interval_minutes": 60},
            actions=[{"type": "send_message", "text": "tick"}],
        ),
        [],
    )
    assert rule is None and "where to post" in err
    rule, err = svc.rule_from_payload(
        _rule_payload(
            trigger={"type": "schedule", "interval_minutes": 60},
            actions=[{"type": "send_message", "text": "tick", "channel_id": CHAN}],
        ),
        [],
    )
    assert err == "" and rule is not None and rule.trigger.type == "schedule"


def test_add_rule_cap():
    settings = svc.AutomationsSettings()
    for index in range(svc.MAX_RULES_PER_GUILD):
        rule, err = svc.rule_from_payload(_rule_payload(name=f"Rule {index}"), [r.id for r in settings.rules])
        assert err == ""
        settings, err = svc.add_rule(settings, rule)
        assert err == ""
    rule, _ = svc.rule_from_payload(_rule_payload(name="One too many"), [r.id for r in settings.rules])
    _, err = svc.add_rule(settings, rule)
    assert err == "cap"


# ---------------------------------------------------------------------------
# Service: matching, conditions, schedule
# ---------------------------------------------------------------------------


def _settings_with(payload):
    rule, err = svc.rule_from_payload(payload, [])
    assert err == ""
    return svc.AutomationsSettings(enabled=True, rules=(rule,))


def test_match_message_rule_conditions():
    settings = _settings_with(
        _rule_payload(conditions={"channel_id": CHAN, "require_role_id": ROLE, "cooldown_seconds": 5})
    )
    assert svc.match_message_rule(settings, "well hello there", channel_id=CHAN, role_ids=[ROLE]) is not None
    assert svc.match_message_rule(settings, "well hello there", channel_id=1, role_ids=[ROLE]) is None
    assert svc.match_message_rule(settings, "well hello there", channel_id=CHAN, role_ids=[]) is None
    assert svc.match_message_rule(settings, "goodbye", channel_id=CHAN, role_ids=[ROLE]) is None
    off = svc.AutomationsSettings(enabled=False, rules=settings.rules)
    assert svc.match_message_rule(off, "hello", channel_id=CHAN, role_ids=[ROLE]) is None


def test_match_reaction_rule_emoji_forms():
    settings = _settings_with(
        _rule_payload(
            name="Star fan",
            trigger={"type": "reaction_add", "emoji": "⭐"},
            actions=[{"type": "add_role", "role_id": ROLE}],
        )
    )
    assert svc.match_reaction_rule(settings, "⭐") is not None
    assert svc.match_reaction_rule(settings, "🔥") is None
    custom = _settings_with(
        _rule_payload(
            name="Custom fan",
            trigger={"type": "reaction_add", "emoji": "pepe"},
            actions=[{"type": "add_role", "role_id": ROLE}],
        )
    )
    assert svc.match_reaction_rule(custom, "<:pepe:12345>") is not None


def test_schedule_due_and_stamp():
    settings = _settings_with(
        _rule_payload(
            name="Hourly post",
            trigger={"type": "schedule", "interval_minutes": 60},
            actions=[{"type": "send_message", "text": "tick", "channel_id": CHAN}],
        )
    )
    rule = settings.rules[0]
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    assert svc.schedule_due(rule, now) is True  # never ran -> due
    stamped = svc.stamp_run(rule, now)
    assert stamped.count == 1 and stamped.last_run_at.startswith("2027-01-02T12:00")
    assert svc.schedule_due(stamped, now + timedelta(minutes=59)) is False
    assert svc.schedule_due(stamped, now + timedelta(minutes=60)) is True


# ---------------------------------------------------------------------------
# Runtime fakes
# ---------------------------------------------------------------------------


class FakeChannel:
    def __init__(self, channel_id=CHAN):
        self.id = channel_id
        self.sent = []

    async def send(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return SimpleNamespace(id=1)


class FakeRole:
    def __init__(self, role_id=ROLE, position=1, managed=False):
        self.id = role_id
        self.position = position
        self.managed = managed


class FakeMember:
    def __init__(self, user_id=UID, *, bot=False, roles=()):
        self.id = user_id
        self.bot = bot
        self.display_name = "Tester"
        self.name = "tester"
        self.roles = list(roles)
        self.added = []
        self.removed = []

    async def add_roles(self, role, reason=None):
        self.added.append(role.id)
        self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        self.removed.append(role.id)
        self.roles = [r for r in self.roles if r.id != role.id]


class FakeGuild:
    def __init__(self, channel=None, role=None):
        self.id = GID
        self.name = "Test Server"
        self._channel = channel or FakeChannel()
        self._role = role or FakeRole()
        self.me = SimpleNamespace(top_role=SimpleNamespace(position=10, id=999))
        self.system_channel = self._channel

    def get_channel(self, channel_id):
        return self._channel if int(channel_id) == int(self._channel.id) else None

    def get_role(self, role_id):
        return self._role if int(role_id) == int(self._role.id) else None

    def get_member(self, user_id):
        return None


def _install_config(monkeypatch, settings):
    store = {"config": {svc.SETTINGS_KEY: svc.settings_payload(settings)}}

    async def fake_get(guild_id, **kwargs):
        return store["config"]

    async def fake_upsert(guild_id, patch):
        store["config"].update(patch)
        return store["config"]

    monkeypatch.setattr(rt, "get_guild_config", fake_get)
    monkeypatch.setattr(rt, "upsert_guild_config", fake_upsert)
    monkeypatch.setattr(dash, "get_guild_config", fake_get)
    monkeypatch.setattr(dash, "upsert_guild_config", fake_upsert)
    rt._member_last.clear()
    rt._channel_last.clear()
    return store


def _message(guild, author, channel, content):
    return SimpleNamespace(guild=guild, author=author, channel=channel, content=content)


# ---------------------------------------------------------------------------
# Runtime: firing, loop safety, cooldowns, actions
# ---------------------------------------------------------------------------


def test_runtime_message_rule_fires_once_and_respects_cooldown(monkeypatch):
    settings = _settings_with(_rule_payload())
    store = _install_config(monkeypatch, settings)
    guild = FakeGuild()
    channel = guild._channel
    author = FakeMember()
    bot = SimpleNamespace(user=SimpleNamespace(id=999999), guilds=[guild])
    message = _message(guild, author, channel, "well HELLO there")
    assert run(rt.handle_message(bot, message, now=1000.0)) == "fired"
    assert len(channel.sent) == 1
    assert "Hi Tester!" in channel.sent[0][0]
    # Same member inside the 60s cooldown: no second post.
    assert run(rt.handle_message(bot, message, now=1030.0)) == "skip:cooldown"
    assert len(channel.sent) == 1
    # After the cooldown it fires again, and the count was saved.
    assert run(rt.handle_message(bot, message, now=2000.0)) == "fired"
    saved = svc.settings_from_config(store["config"])
    assert saved.rules[0].count == 2


def test_runtime_never_fires_for_bots(monkeypatch):
    settings = _settings_with(_rule_payload())
    _install_config(monkeypatch, settings)
    guild = FakeGuild()
    bot = SimpleNamespace(user=SimpleNamespace(id=999999), guilds=[guild])
    bot_author = FakeMember(user_id=999999, bot=True)
    message = _message(guild, bot_author, guild._channel, "hello")
    assert run(rt.handle_message(bot, message, now=1000.0)) == "skip:bot"
    assert guild._channel.sent == []


def test_runtime_role_and_grant_actions(monkeypatch):
    settings = _settings_with(
        _rule_payload(
            name="Join boost",
            trigger={"type": "member_join"},
            conditions={"cooldown_seconds": 0},
            actions=[
                {"type": "add_role", "role_id": ROLE},
                {"type": "give_coins", "amount": 250},
                {"type": "give_xp", "amount": 40},
            ],
        )
    )
    _install_config(monkeypatch, settings)
    grants = {}

    async def fake_credit(guild_id, user_id, amount):
        grants["coins"] = (guild_id, user_id, amount)
        return 250

    async def fake_xp(guild_id, user_id, *, amount):
        grants["xp"] = (guild_id, user_id, amount)
        return SimpleNamespace(awarded=True)

    import stoney_verify.economy_service as economy
    import stoney_verify.leveling_service as leveling

    monkeypatch.setattr(economy, "credit_balance", fake_credit)
    monkeypatch.setattr(leveling, "award_voice_xp", fake_xp)
    guild = FakeGuild()
    member = FakeMember()
    member.guild = guild
    bot = SimpleNamespace(user=SimpleNamespace(id=999999), guilds=[guild])
    assert run(rt.handle_member_event(bot, member, kind="member_join", now=1000.0)) == "fired"
    assert member.added == [ROLE]
    assert grants["coins"] == (GID, UID, 250)
    assert grants["xp"] == (GID, UID, 40)


def test_runtime_schedule_tick_posts_and_stamps(monkeypatch):
    settings = _settings_with(
        _rule_payload(
            name="Hourly post",
            trigger={"type": "schedule", "interval_minutes": 60},
            conditions={"cooldown_seconds": 0},
            actions=[{"type": "send_message", "text": "tick", "channel_id": CHAN}],
        )
    )
    store = _install_config(monkeypatch, settings)
    guild = FakeGuild()
    bot = SimpleNamespace(user=SimpleNamespace(id=999999), guilds=[guild])
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    assert run(rt.run_schedule_tick(bot, now=now)) == 1
    assert [text for text, _ in guild._channel.sent] == ["tick"]
    # Stamped before posting: an immediate second tick is not due.
    assert run(rt.run_schedule_tick(bot, now=now + timedelta(minutes=5))) == 0
    saved = svc.settings_from_config(store["config"])
    assert saved.rules[0].count == 1


def test_runtime_level_up_hook(monkeypatch):
    settings = _settings_with(
        _rule_payload(
            name="Level cheers",
            trigger={"type": "level_up"},
            conditions={"cooldown_seconds": 0},
            actions=[{"type": "send_message", "text": "{user} leveled up!"}],
        )
    )
    _install_config(monkeypatch, settings)
    guild = FakeGuild()
    member = FakeMember()
    assert run(rt.handle_level_up(guild, member, channel=guild._channel, new_level=5)) == "fired"
    assert "Tester leveled up!" in guild._channel.sent[0][0]


# ---------------------------------------------------------------------------
# Dashboard queue handlers + worker dispatch + audit classification
# ---------------------------------------------------------------------------


def test_dashboard_add_remove_and_switch(monkeypatch):
    _install_config(monkeypatch, svc.AutomationsSettings())
    guild = FakeGuild()
    result = run(dash.add_automation_rule(guild, _rule_payload()))
    assert result["status"] == "ok" and result["added_rule_id"] == "keyword-hello"
    snapshot = run(dash.build_automations_snapshot(guild))
    assert snapshot["rules"][0]["summary"].startswith("when a message contains")
    bad = run(dash.add_automation_rule(guild, _rule_payload(actions=[{"type": "give_xp", "amount": 99999}])))
    assert bad["status"] == "error"
    removed = run(dash.remove_automation_rule(guild, "keyword-hello"))
    assert removed["status"] == "ok" and removed["rules"] == []
    switched = run(dash.set_automations_enabled(guild, False))
    assert switched["status"] == "ok" and switched["settings"]["enabled"] is False


def test_worker_dispatch_reaches_snapshot(monkeypatch):
    guild = SimpleNamespace(id=GID)
    monkeypatch.setattr(
        worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None)
    )
    seen = {}

    async def fake_build(g):
        seen["guild"] = g.id
        return {"status": "ok", "rules": []}

    monkeypatch.setattr(dash, "build_automations_snapshot", fake_build)
    cmd = {
        "id": "cmd-1",
        "guild_id": str(GID),
        "action": "automations_snapshot",
        "payload": {},
        "requested_by": "424242",
    }
    result = run(worker.execute_command(cmd))
    assert result["status"] == "ok" and seen["guild"] == GID


def test_audit_log_classifies_automation_mutations():
    for action in ("automations_add_rule", "automations_remove_rule", "automations_set_enabled"):
        assert da.is_mutating_action(action)
    assert not da.is_mutating_action("automations_snapshot")
