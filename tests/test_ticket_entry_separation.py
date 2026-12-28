from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from stoney_verify.setup_ui import ticket_entry_points as entry
from stoney_verify.setup_ui import public_setup_fixlist as fixlist
from stoney_verify.ui.resource_browser import build_resource_candidates


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _channel(cid: int, name: str) -> Any:
    return SimpleNamespace(
        id=cid,
        name=name,
        type=discord.ChannelType.text,
        mention=f"<#{cid}>",
        category=None,
    )


def _guild() -> Any:
    channels = [
        _channel(11, "general"),
        _channel(12, "support"),
        _channel(13, "verify"),
        _channel(14, "random"),
    ]
    return SimpleNamespace(
        id=99,
        roles=[],
        channels=channels,
        get_channel=lambda cid: next((c for c in channels if c.id == int(cid)), None),
        get_role=lambda rid: None,
    )


_CFG = {
    "ticket_panel_channel_id": "12",
    "ticket_panel_message_id": "555",
    "verify_channel_id": "13",
    "basic_verify_panel_message_id": "777",
}


# ---------------------------------------------------------------------------
# Detection signals: panel locations drive picker order + badges
# ---------------------------------------------------------------------------


def test_panel_locations_read_the_two_distinct_slots() -> None:
    assert entry.panel_locations(_CFG) == (12, 13)
    assert entry.panel_locations({}) == (0, 0)
    # Legacy alias keys still resolve to the same two slots.
    assert entry.panel_locations(
        {"support_channel_id": 21, "verification_channel_id": 22}
    ) == (21, 22)


def test_support_slot_signals_promote_support_and_demote_verify() -> None:
    signals = entry.slot_signals(_CFG, "support")
    assert signals.current_ids == (12,)
    assert signals.demote_ids == (13,)
    assert "Support panel already here" in signals.annotations[12]
    assert "not support" in signals.annotations[13]


def test_verify_slot_signals_promote_verify_and_demote_support() -> None:
    signals = entry.slot_signals(_CFG, "verify")
    assert signals.current_ids == (13,)
    assert signals.demote_ids == (12,)
    assert "Verification panel already here" in signals.annotations[13]
    assert "not verification" in signals.annotations[12]


def test_browser_candidates_carry_annotations_and_demote_last() -> None:
    signals = entry.slot_signals(_CFG, "support")
    candidates = build_resource_candidates(
        _guild(),
        resource_kinds=("text",),
        current_ids=signals.current_ids,
        relevance_terms=signals.relevance_terms,
        annotations=signals.annotations,
        demote_ids=signals.demote_ids,
    )
    ids = [candidate.resource_id for candidate in candidates]
    assert ids[0] == 12
    assert ids[-1] == 13
    by_id = {candidate.resource_id: candidate for candidate in candidates}
    assert "Support panel already here" in by_id[12].description
    assert "not support" in by_id[13].description
    # Nothing is filtered out — demotion is ordering + labelling only.
    assert sorted(ids) == [11, 12, 13, 14]


# ---------------------------------------------------------------------------
# Fix-list pick: ack BEFORE the slow save; same-channel pick needs confirm
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, thinking: bool = False) -> None:
        _ = thinking
        self._events.append("defer")
        self._done = True

    async def edit_message(self, **kwargs: Any) -> None:
        _ = kwargs
        self._events.append("edit_message")


class _FakeInteraction:
    def __init__(self, guild: Any, events: list[str]) -> None:
        self.guild = guild
        self.user = SimpleNamespace(id=7)
        self.response = _FakeResponse(events)
        self.message = SimpleNamespace(embeds=[])


def _capture_fixlist_pick(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    cfg: dict[str, Any],
) -> Any:
    """Drive SetupFixListView._choose with a fake browser; return on_pick."""

    captured: dict[str, Any] = {}

    class FakeBrowser:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def embed(self) -> discord.Embed:
            return discord.Embed(title="browser")

    async def fake_cfg(guild_id: int, *, refresh: bool = False) -> dict[str, Any]:
        _ = guild_id, refresh
        return dict(cfg)

    async def require_ok(interaction: Any) -> bool:
        _ = interaction
        return True

    monkeypatch.setattr(fixlist, "DankGuildResourceBrowserView", FakeBrowser)
    monkeypatch.setattr(fixlist, "get_guild_config", fake_cfg)
    monkeypatch.setattr(fixlist.solid, "_require_setup_permission", require_ok)

    item = fixlist.SetupLeftover(
        key="ticket_panel_channel",
        label="🎫 Support Ticket Panel channel",
        detail="d",
        kind=fixlist.KIND_CREATE_PICK,
        spec_key="ticket_panel_channel",
    )
    view = fixlist.SetupFixListView(guild_id=99, leftovers=[item])
    guild = _guild()
    interaction = _FakeInteraction(guild, events)
    run(view._choose(interaction))  # type: ignore[arg-type]
    return captured["on_pick"]


def test_fixlist_support_pick_gets_slot_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    captured: dict[str, Any] = {}

    class FakeBrowser:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def embed(self) -> discord.Embed:
            return discord.Embed(title="browser")

    async def fake_cfg(guild_id: int, *, refresh: bool = False) -> dict[str, Any]:
        _ = guild_id, refresh
        return dict(_CFG)

    async def require_ok(interaction: Any) -> bool:
        _ = interaction
        return True

    monkeypatch.setattr(fixlist, "DankGuildResourceBrowserView", FakeBrowser)
    monkeypatch.setattr(fixlist, "get_guild_config", fake_cfg)
    monkeypatch.setattr(fixlist.solid, "_require_setup_permission", require_ok)

    item = fixlist.SetupLeftover(
        key="ticket_panel_channel",
        label="🎫 Support Ticket Panel channel",
        detail="d",
        kind=fixlist.KIND_CREATE_PICK,
        spec_key="ticket_panel_channel",
    )
    view = fixlist.SetupFixListView(guild_id=99, leftovers=[item])
    run(view._choose(_FakeInteraction(_guild(), events)))  # type: ignore[arg-type]
    assert events == ["edit_message"]
    # The browser is handed the detection signals for the support slot:
    # its own panel channel current, the verification channel annotated
    # and demoted, and the title names the Support door plainly.
    assert captured["current_ids"] == (12,)
    assert captured["demote_ids"] == (13,)
    assert "not support" in captured["annotations"][13]
    assert "Support Ticket Panel" in captured["title"]


def test_fixlist_pick_defers_before_slow_save(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    on_pick = _capture_fixlist_pick(monkeypatch, events, {})

    async def slow_save(interaction: Any, payload: dict[str, Any]) -> None:
        _ = interaction, payload
        await asyncio.sleep(0.05)
        events.append("save")

    async def no_leftovers(guild: Any) -> list[Any]:
        _ = guild
        return []

    async def fake_health(interaction: Any, **kwargs: Any) -> None:
        _ = interaction, kwargs
        events.append("health")

    monkeypatch.setattr(fixlist.solid, "_save_config", slow_save)
    monkeypatch.setattr(fixlist, "collect_setup_leftovers", no_leftovers)
    monkeypatch.setattr(fixlist.setup, "_open_health_check", fake_health)

    pick_interaction = _FakeInteraction(_guild(), events)
    start = len(events)  # _choose already rendered the browser into `events`
    run(on_pick(pick_interaction, _channel(14, "random")))
    assert events[start] == "defer", events
    assert events.index("defer") < events.index("save")


def test_fixlist_pick_of_verify_channel_needs_confirm_not_silent_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    on_pick = _capture_fixlist_pick(monkeypatch, events, _CFG)

    async def fake_save(interaction: Any, payload: dict[str, Any]) -> None:
        _ = interaction, payload
        events.append("save")

    rendered: dict[str, Any] = {}

    async def fake_edit(interaction: Any, *, embed: Any, view: Any = None) -> None:
        _ = interaction
        rendered["embed"] = embed
        rendered["view"] = view

    monkeypatch.setattr(fixlist.solid, "_save_config", fake_save)
    monkeypatch.setattr(fixlist.solid, "_edit_or_followup", fake_edit)

    pick_interaction = _FakeInteraction(_guild(), events)
    run(on_pick(pick_interaction, _channel(13, "verify")))
    assert "save" not in events
    assert isinstance(rendered.get("view"), entry.SharedChannelConfirmView)
    assert "Verification" in str(rendered["embed"].description)


# ---------------------------------------------------------------------------
# Press fallback wording must not assert "nothing changed" for a late press
# ---------------------------------------------------------------------------


def test_unanswered_fallback_does_not_claim_nothing_changed() -> None:
    from stoney_verify.press_answer import PRESS_ERROR_TABLE

    text = PRESS_ERROR_TABLE["unanswered"]
    assert "Nothing was changed" not in text
    assert "still be finishing" in text


# ---------------------------------------------------------------------------
# Access-attention correction: Next + completion message agree with blockers
# ---------------------------------------------------------------------------


def test_access_attention_correction_rewrites_next_and_completion() -> None:
    from stoney_verify.commands_ext import public_contextual_permission_repair as contextual_repair

    embed = discord.Embed(title="⚠️ Configuration Saved — Access Needs Attention")
    embed.add_field(name="Next", value="Press Start Guided Test and confirm each flow.", inline=False)
    embed.add_field(name="Access blockers", value="• Ticket panel channel: still missing manage_roles", inline=False)

    message = contextual_repair.correct_access_attention_embed(
        embed,
        saved_message="That was the last leftover. Nothing is left undone.",
        blockers=["Ticket panel channel: still missing manage_roles"],
    )
    fields = {str(field.name): str(field.value) for field in embed.fields}
    assert "Start Guided Test" not in fields["Next"]
    assert "Fix Issues" in fields["Next"]
    assert "Nothing is left undone" not in message
    assert "Access blockers remain" in message

    clean = contextual_repair.correct_access_attention_embed(
        discord.Embed(title="ok"),
        saved_message="That was the last leftover. Nothing is left undone.",
        blockers=[],
    )
    assert clean == "That was the last leftover. Nothing is left undone."
