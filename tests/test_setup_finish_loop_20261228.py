"""Setup-completion dead loop (2026-12-28) — see REPRO-PACK-SETUP-FINISH-LOOP.md.

Owner state, measured live in The 420 Lobby: config/access pass,
setup_completed=False, enabled flows = Tickets, ID / Web Verify,
SpamGuard, Logs (4 guided-test flows). He marked all 4 on one panel
message, pressed Setup Home, and no surface ever offered him Finish
Setup again — the marks lived only in a per-message in-memory session.

Contracts pinned here:
- Guided-test confirmations persist in guild config and survive panel
  message changes (the session cache may stay per-message; the record
  may not).
- Finish completes from persisted marks alone (fresh panel, empty
  session) and persists setup_completed.
- The Guided Test panel states progress in plain words and names the
  flows still unconfirmed.
- Home Check's setup item names the remaining flows and its button
  opens the guided test; once every flow is confirmed the same item
  offers Finish Setup.
- After finishing, home Check and the phase derivation agree: complete.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from stoney_verify.commands_ext import public_home_status as home_status
from stoney_verify.setup_service_state import setup_phase
from stoney_verify.setup_ui import public_setup_compact as compact
from stoney_verify.setup_ui import public_setup_guided_test as guided

LOBBY_STATE = {
    "tickets": True,
    "verification": True,
    "basic_verify": False,
    "voice_verify": False,
    "id_verify": True,
    "spam_guard": True,
    "logs": True,
    "completed": False,
}
ALL_KEYS = {"tickets", "id_verify", "spam_guard", "logs"}


def _interaction(*, guild_id: int = 55, user_id: int = 99, message_id: int = 100) -> Any:
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(id=message_id),
    )


def _stub_config_store(monkeypatch: pytest.MonkeyPatch, store: dict) -> None:
    async def fake_get(guild_id: int, **_kwargs: Any) -> dict:
        _ = guild_id
        return dict(store)

    async def fake_write(guild_id: int, values: Any) -> None:
        _ = guild_id
        store[compact.GUIDED_TEST_CONFIRMED_KEY] = list(values)

    monkeypatch.setattr(compact, "get_guild_config", fake_get)
    monkeypatch.setattr(compact, "_write_guided_test_confirmed", fake_write)


# --- persistence: marks survive leaving the panel message --------------------


def test_guided_marks_persist_across_panel_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict = {}
    _stub_config_store(monkeypatch, store)
    compact._TEST_SESSIONS.clear()

    async def run() -> Any:
        first = _interaction(message_id=100)
        compact._save_test_session(first, LOBBY_STATE, {"tickets", "id_verify"})
        await compact._persist_confirmed(
            first, LOBBY_STATE, {"tickets", "id_verify"}
        )
        # A completely different panel message (e.g. /dank home Check):
        # the volatile session is empty there, the record must not be.
        other = _interaction(message_id=200)
        return await compact._load_all_confirmed(other, LOBBY_STATE)

    loaded = asyncio.run(run())
    assert loaded == frozenset({"tickets", "id_verify"})
    assert set(store[compact.GUIDED_TEST_CONFIRMED_KEY]) == {"tickets", "id_verify"}


# --- finish from persisted marks alone ---------------------------------------


def test_finish_completes_from_persisted_marks_without_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store: dict = {compact.GUIDED_TEST_CONFIRMED_KEY: sorted(ALL_KEYS)}
    _stub_config_store(monkeypatch, store)
    compact._TEST_SESSIONS.clear()
    events: list[str] = []
    interaction = _interaction(message_id=999)

    async def allowed(_value: Any) -> bool:
        return True

    async def defer(_value: Any) -> None:
        return None

    async def ready(_value: Any) -> tuple[str, str, str, str]:
        return "ready", "Ready", "Ready", ""

    async def state(_value: Any) -> dict[str, Any]:
        return dict(LOBBY_STATE)

    async def render(*_args: Any) -> None:
        events.append("render")

    async def completed(guild_id: int, actor: Any) -> Any:
        _ = guild_id, actor
        events.append("complete")
        return SimpleNamespace(enabled_labels=lambda: ["Tickets", "Logs"])

    async def edit(*_args: Any, **_kwargs: Any) -> None:
        events.append("edit")

    monkeypatch.setattr(compact.setup.solid, "_require_setup_permission", allowed)
    monkeypatch.setattr(compact.setup.solid, "_safe_defer_update", defer)
    monkeypatch.setattr(compact.setup, "_guided_setup_target", ready)
    monkeypatch.setattr(compact, "_launch_state", state)
    monkeypatch.setattr(compact, "_render_tests", render)
    monkeypatch.setattr(compact, "mark_setup_completed", completed)
    monkeypatch.setattr(compact.setup.solid, "_edit_or_followup", edit)

    asyncio.run(compact._finish(interaction, None))

    assert "complete" in events, events
    assert "render" not in events, events


# --- guided panel: plain progress + remaining flows named --------------------


def test_guided_panel_progress_is_plain_and_names_remaining(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def edit(_interaction: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(guided.setup.solid, "_edit_or_followup", edit)
    interaction = _interaction()

    asyncio.run(
        guided.render_guided_tests(interaction, dict(LOBBY_STATE), {"tickets"})
    )

    embed = captured["embed"]
    text = embed.title + "\n" + "\n".join(
        f"{field.name}\n{field.value}" for field in embed.fields
    )
    assert "1 of 4 flows confirmed" in text, text
    assert "Still to confirm" in text, text
    for label in ("ID / Web Verify", "SpamGuard", "Logs"):
        assert label in text, text


# --- home Check: setup item names remaining flows, routes to the resolver ----


def _ready_phase() -> Any:
    return setup_phase(started=True, done=10, total=10, completed=False)


def _setup_item(status: Any) -> Any:
    items = [
        item for item in status.attention if str(item.text).startswith("Setup —")
    ]
    assert items, [i.text for i in status.attention]
    return items[0]


def test_home_check_names_remaining_flows_and_routes_to_guided_test() -> None:
    status = home_status.HomeStatus(
        guild_name="The 420 Lobby",
        setup=_ready_phase(),
        setup_flows_total=4,
        setup_flows_confirmed_count=1,
        setup_remaining_flow_labels=("ID / Web Verify", "SpamGuard", "Logs"),
    )
    item = _setup_item(status)
    assert item.feature_key == "setup_guided_test", item
    assert item.button_label == "Start Guided Test", item
    assert "1 of 4" in item.text, item.text
    assert "Still to confirm" in item.text, item.text
    assert "Logs" in item.text, item.text


def test_home_check_offers_finish_setup_when_all_flows_confirmed() -> None:
    status = home_status.HomeStatus(
        guild_name="The 420 Lobby",
        setup=_ready_phase(),
        setup_flows_total=4,
        setup_flows_confirmed_count=4,
        setup_remaining_flow_labels=(),
    )
    item = _setup_item(status)
    assert item.feature_key == "setup_finish", item
    assert item.button_label == "Finish Setup", item
    assert "Finish Setup" in item.text, item.text


def test_after_finish_both_check_surfaces_agree() -> None:
    complete = setup_phase(started=True, done=10, total=10, completed=True)
    status = home_status.HomeStatus(
        guild_name="The 420 Lobby",
        setup=complete,
        setup_flows_total=4,
        setup_flows_confirmed_count=4,
        setup_remaining_flow_labels=(),
    )
    assert complete.is_complete is True
    assert status.setup_done is True
    assert [
        item
        for item in status.attention
        if str(item.text).startswith("Setup —")
    ] == []
