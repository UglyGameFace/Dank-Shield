from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord

from stoney_verify.ui.picker import (
    DankMultiPickerView,
    DankPagedPickerView,
    DankPickerView,
    make_choice,
    order_choices,
)
from stoney_verify.ui.resource_browser import build_resource_candidates


def _values(choices: Any) -> list[str]:
    return [str(choice.value) for choice in choices]


def test_order_choices_puts_current_value_first() -> None:
    choices = [
        make_choice("Zebra", "z"),
        make_choice("Apple", "a"),
        make_choice("Mango", "m"),
    ]
    ordered = order_choices(choices, current_values=("m",))
    assert _values(ordered) == ["m", "a", "z"]


def test_order_choices_relevance_beats_alphabetical() -> None:
    choices = [
        make_choice("Apple", "a"),
        make_choice("Transcript Archive", "t"),
        make_choice("Banana", "b"),
    ]
    ordered = order_choices(choices, relevance_terms=("transcript channel",))
    assert _values(ordered)[0] == "t"
    assert _values(ordered)[1:] == ["a", "b"]


def test_order_choices_explicit_scores_and_last_used() -> None:
    choices = [
        make_choice("Apple", "a", last_used=5.0),
        make_choice("Banana", "b", last_used=50.0),
        make_choice("Cherry", "c"),
    ]
    ordered = order_choices(choices, relevance_scores={"c": 10.0})
    assert _values(ordered) == ["c", "b", "a"]


def test_order_choices_without_signal_preserves_caller_order() -> None:
    choices = [
        make_choice("Staff Tools", "staff", default=True),
        make_choice("My Actions", "my"),
    ]
    assert _values(order_choices(choices)) == ["staff", "my"]


def test_order_choices_never_changes_values() -> None:
    choices = [make_choice("B", "2"), make_choice("A", "1")]
    ordered = order_choices(choices, current_values=("2",))
    assert sorted(_values(ordered)) == ["1", "2"]
    assert ordered[0] is choices[0]


async def _noop(interaction: Any, value: Any) -> None:
    _ = interaction, value


def test_picker_view_applies_relevance_order() -> None:
    view = DankPickerView(
        author_id=1,
        choices=[make_choice("Zebra", "z"), make_choice("Apple", "a")],
        on_pick=_noop,
        custom_id="test:picker",
        current_values=("z",),
    )
    assert _values(view.choices) == ["z", "a"]
    assert [option.value for option in view.options] == ["z", "a"]


def test_multi_picker_view_applies_relevance_order() -> None:
    view = DankMultiPickerView(
        author_id=1,
        choices=[make_choice("Zebra", "z"), make_choice("Apple", "a")],
        on_pick=_noop,
        custom_id="test:multi",
        relevance_terms=("apple",),
    )
    assert _values(view.choices) == ["a", "z"]


def test_paged_picker_opens_on_page_with_current_value() -> None:
    choices = [make_choice(f"Item {index:02d}", str(index)) for index in range(60)]
    view = DankPagedPickerView(
        author_id=1,
        choices=choices,
        on_pick=_noop,
        custom_id="test:paged",
        current_values=("59",),
    )
    assert view.page == 0
    assert view.pages == 3
    assert _values(view.choices)[0] == "59"
    assert [option.value for option in view.options][0] == "59"
    # Paging still reaches every choice exactly once.
    seen: list[str] = []
    for page in range(view.pages):
        seen.extend(_values(view._for_page(page).choices))
    assert sorted(seen, key=int) == [str(index) for index in range(60)]


def _fake_guild() -> Any:
    def channel(cid: int, name: str) -> Any:
        return SimpleNamespace(
            id=cid,
            name=name,
            type=discord.ChannelType.text,
            mention=f"<#{cid}>",
            category=None,
        )

    channels = [
        channel(11, "general"),
        channel(12, "transcripts"),
        channel(13, "announcements"),
        channel(14, "ticket-transcripts"),
    ]
    return SimpleNamespace(id=99, roles=[], channels=channels)


def test_resource_browser_orders_current_then_relevance_then_alpha() -> None:
    guild = _fake_guild()
    candidates = build_resource_candidates(
        guild,
        resource_kinds=("text",),
        current_ids=(13,),
        relevance_terms=("transcript channel",),
    )
    assert [candidate.resource_id for candidate in candidates] == [13, 12, 14, 11]


def test_resource_browser_without_signal_keeps_guild_order() -> None:
    guild = _fake_guild()
    candidates = build_resource_candidates(guild, resource_kinds=("text",))
    assert [candidate.resource_id for candidate in candidates] == [11, 12, 13, 14]


def test_resource_browser_relevance_never_filters() -> None:
    guild = _fake_guild()
    candidates = build_resource_candidates(
        guild,
        resource_kinds=("text",),
        relevance_terms=("transcript",),
    )
    assert len(candidates) == 4


def test_setup_wizard_picker_orders_current_first() -> None:
    from stoney_verify.commands_ext.public_setup_picker import _WizardPickerView

    host = SimpleNamespace(owner_id=1, state={"transcripts_channel_id": "14"})
    choices = [
        make_choice("#general", "11"),
        make_choice("#announcements", "13"),
        make_choice("#ticket-transcripts", "14"),
    ]
    picker = _WizardPickerView(
        host,
        scope="tickets",
        key="transcripts_channel_id",
        label="Transcript text channel",
        choices=choices,
        required=False,
    )
    first_page_values = [option.value for option in picker.options]
    assert first_page_values[0] == "__clear__"
    assert first_page_values[1] == "14"
