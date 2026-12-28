"""Slice 1 (menu production spec §4.6 B6/B7): press-answer guarantee.

Repro target: a component press that reaches the running bot but whose
callback never answers (silent handler, dead view, swallowed exception)
used to stay unanswered forever — the user only saw Discord's
"This interaction failed" or nothing at all, and the only trace was a
rate-limited observer log line. These tests drive a press through the
installed component runtime listener and require:
- a press -> answer log pair for every press, and
- a plain-words fallback answer when nobody else answered.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from stoney_verify import interaction_guard as guard


class Obj:
    def __init__(self, **values) -> None:
        self.__dict__.update(values)


class FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.sent: list[dict] = []
        self.edits: list[dict] = []

    def is_done(self) -> bool:
        return self.done

    async def defer(self, *, ephemeral: bool = True, thinking: bool = False) -> None:
        self.done = True

    async def send_message(self, **payload) -> None:
        self.done = True
        self.sent.append(payload)

    async def edit_message(self, **payload) -> None:
        self.done = True
        self.edits.append(payload)


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, **payload) -> None:
        self.sent.append(payload)


class FakeInteraction:
    def __init__(self, *, custom_id: str = "dank:test:silent", ephemeral: bool = False) -> None:
        self.id = 223456789012345678
        self.guild = Obj(id=111)
        self.channel = Obj(id=222)
        self.user = Obj(id=333)
        self.message = Obj(id=444, author=Obj(id=999), flags=Obj(ephemeral=ephemeral))
        self.data = {"custom_id": custom_id, "component_type": 2}
        self.type = guard.discord.InteractionType.component
        self.application_id = 999
        self.created_at = datetime.now(timezone.utc)
        self.response = FakeResponse()
        self.followup = FakeFollowup()


class FakeBot:
    def __init__(self) -> None:
        self.listeners: dict[str, object] = {}
        self.persistent_views: list = []
        self.user = Obj(id=999)
        self.application_id = 999
        self._connection = Obj(_view_store=Obj(_views={444: {(2, "dank:test:silent"): object()}}, _dynamic_items={}))

    def add_listener(self, callback, name: str) -> None:
        self.listeners[name] = callback


def _install(bot: FakeBot, monkeypatch) -> object:
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_INSTALLED", False)
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_READY_LOGGED", False)
    monkeypatch.setattr(guard, "_COMPONENT_OBSERVER_GRACE_SECONDS", 0.0)
    try:
        from stoney_verify import press_answer

        monkeypatch.setattr(press_answer, "PRESS_ANSWER_GRACE_SECONDS", 0.05)
        press_answer.clear_press_answer_records()
    except Exception:
        pass
    assert guard.install_component_interaction_runtime(bot) is True
    return bot.listeners["on_interaction"]


def test_silent_press_gets_plain_words_fallback_and_log_pair(monkeypatch):
    async def run() -> None:
        bot = FakeBot()
        listener = _install(bot, monkeypatch)
        interaction = FakeInteraction()

        await listener(interaction)
        await asyncio.sleep(0.3)

        # The press was answered visibly with plain words, exactly once.
        assert interaction.response.done is True
        assert len(interaction.response.sent) == 1
        content = interaction.response.sent[0]["content"]
        # Truthful wording: a merely-late handler may still complete, so
        # the fallback must not claim "Nothing was changed" (2026-12-28:
        # two setup picks saved seconds after this exact fallback fired).
        assert "Nothing was changed" not in content
        assert "may still be finishing" in content
        assert "/dank home" in content
        assert interaction.response.sent[0]["ephemeral"] is True

        # And the press -> answer pair is recorded for soak measurement.
        from stoney_verify import press_answer

        status = press_answer.press_answer_status()
        assert status["received"] >= 1
        assert status["fallback_sent"] >= 1
        records = press_answer.recent_press_answers()
        assert any(
            r.custom_id == "dank:test:silent" and r.outcome == "fallback_sent"
            for r in records
        )

    asyncio.run(run())


def test_answered_press_is_logged_and_never_double_answered(monkeypatch):
    async def run() -> None:
        bot = FakeBot()
        listener = _install(bot, monkeypatch)
        interaction = FakeInteraction(custom_id="dank:test:healthy")
        # Simulate the owning view answering before the listener runs.
        await interaction.response.send_message(content="real answer", ephemeral=True)
        sent_before = len(interaction.response.sent)

        await listener(interaction)
        await asyncio.sleep(0.3)

        assert len(interaction.response.sent) == sent_before

        from stoney_verify import press_answer

        records = press_answer.recent_press_answers()
        assert any(
            r.custom_id == "dank:test:healthy" and r.outcome == "answered"
            for r in records
        )

    asyncio.run(run())


def test_error_table_is_central_plain_words():
    from stoney_verify.press_answer import PRESS_ERROR_TABLE, press_error

    assert len(PRESS_ERROR_TABLE) >= 10
    for key, text in PRESS_ERROR_TABLE.items():
        assert text.strip(), key
        assert "temporarily unavailable" not in text, key
    assert press_error("unanswered") == PRESS_ERROR_TABLE["unanswered"]
    # Unknown keys fall back to the generic plain-words entry, never a KeyError.
    assert press_error("no-such-key") == PRESS_ERROR_TABLE["generic"]


def test_guarded_wrapper_defaults_come_from_error_table():
    from stoney_verify.press_answer import PRESS_ERROR_TABLE

    async def run() -> None:
        guard.clear_recent_interaction_failures()
        interaction = FakeInteraction(custom_id="dank:test:guarded")

        async def action() -> None:
            raise ValueError("kaput")

        result = await guard.run_guarded_interaction(
            interaction, action, defer=True, ephemeral=True, action_name="table check"
        )
        assert result.ok is False
        payload = interaction.followup.sent[0]
        assert PRESS_ERROR_TABLE["command_failed"] in payload["embed"].description

    asyncio.run(run())
