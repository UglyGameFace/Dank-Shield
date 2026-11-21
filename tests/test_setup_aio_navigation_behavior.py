from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord

from stoney_verify import setup_020_entitled_id_guard
from stoney_verify.commands_ext import public_setup_compact as compact
from stoney_verify.commands_ext import public_setup_fresh_choice as fresh
from stoney_verify.setup_new.templates import build_setup_template_embed
from stoney_verify.navigation_registry import CATEGORIES


assert setup_020_entitled_id_guard.install() is True


def labels(view: discord.ui.View) -> list[str]:
    return [
        str(getattr(child, "label", "") or "")
        for child in view.children
        if isinstance(child, discord.ui.Button)
    ]


def select_labels(view: discord.ui.View) -> list[str]:
    result: list[str] = []
    for child in view.children:
        if isinstance(child, discord.ui.Select):
            result.extend(str(option.label) for option in child.options)
    return result


def open_picker(view: discord.ui.View, custom_id: str) -> Any:
    """Drive a house-picker opener button and return the picker view."""
    opener = next(
        child
        for child in view.children
        if str(getattr(child, "custom_id", "") or "") == custom_id
    )
    captured: dict[str, Any] = {}

    async def edit_message(**kwargs: Any) -> None:
        captured.update(kwargs)

    interaction = SimpleNamespace(
        message=SimpleNamespace(embeds=[]),
        response=SimpleNamespace(edit_message=edit_message),
    )
    asyncio.run(opener.callback(interaction))
    return captured["view"]


def picker_labels(view: discord.ui.View, custom_id: str) -> list[str]:
    picker = open_picker(view, custom_id)
    return [str(choice.label) for choice in picker._all_choices]


def field_names(embed: discord.Embed) -> list[str]:
    return [str(field.name) for field in embed.fields]


def test_new_server_home_has_one_quick_path_and_close() -> None:
    view = compact.CompactSetupHomeView(
        ready=False,
        started=False,
        completed=False,
    )
    assert labels(view) == [
        "Start Setup",
        "Welcome & Cards",
        "Close",
    ]
    assert select_labels(view) == []


def test_started_home_exposes_direct_area_picker_without_manage_hop() -> None:
    view = compact.CompactSetupHomeView(
        ready=False,
        started=True,
        completed=False,
    )
    assert labels(view) == [
        "Choose a Section",
        "Continue Setup",
        "Change Plan",
        "Check Configuration",
        "Advanced",
        "Welcome & Cards",
        "Close",
    ]
    assert "Manage Setup" not in labels(view)
    assert select_labels(view) == []
    assert len(picker_labels(view, "dank_setup_compact:area:open:v1")) == len(CATEGORIES)


def test_home_welcome_button_opens_welcome_setup(monkeypatch: Any) -> None:
    from stoney_verify import welcome_setup_ui

    events: list[str] = []

    async def fake_open(interaction: Any) -> None:
        events.append("welcome")

    monkeypatch.setattr(welcome_setup_ui, "open_welcome_setup", fake_open)

    view = compact.CompactSetupHomeView(
        ready=False,
        started=True,
        completed=False,
    )
    button = next(
        child
        for child in view.children
        if str(getattr(child, "custom_id", "") or "") == "dank_setup_home:welcome"
    )
    assert button.label == "Welcome & Cards"
    asyncio.run(button.callback(SimpleNamespace()))
    assert events == ["welcome"]


def test_ready_home_calls_final_guided_feature_testing_by_name() -> None:
    view = compact.CompactSetupHomeView(
        ready=True,
        started=True,
        completed=False,
    )
    primary = next(
        child
        for child in view.children
        if str(getattr(child, "custom_id", "") or "") == "dank_setup_home:continue"
    )
    assert primary.label == "Start Guided Test"
    assert "Test Features" not in labels(view)
    assert "Check Configuration" in labels(view)


def test_manage_screen_is_one_compact_feature_picker() -> None:
    view = compact.CompactManagerView()
    assert labels(view) == [
        "Choose a Section",
        "Change Plan",
        "Check Configuration",
        "Advanced",
        "Setup Home",
        "Close",
    ]
    assert select_labels(view) == []
    picker = open_picker(view, "dank_setup_compact:area:open:v1")
    assert [str(choice.label) for choice in picker._all_choices] == [
        category.label for category in CATEGORIES
    ]
    selector = next(
        child for child in picker.children if isinstance(child, discord.ui.Select)
    )
    assert str(selector.placeholder) == "Choose a section…"


def test_feature_picker_does_not_repeat_areas_as_buttons() -> None:
    view = compact.CompactManagerView()
    assert not set(
        picker_labels(view, "dank_setup_compact:area:open:v1")
    ).intersection(labels(view))
    assert len(
        [child for child in view.children if isinstance(child, discord.ui.Select)]
    ) == 0
    assert len(
        [
            child
            for child in view.children
            if str(getattr(child, "custom_id", "") or "")
            == "dank_setup_compact:area:open:v1"
        ]
    ) == 1


def test_guided_test_screen_hides_disabled_features_and_starts_next_test() -> None:
    view = compact.CompactTestView(
        {
            "tickets": False,
            "verification": True,
            "basic_verify": True,
            "voice_verify": False,
            "id_verify": False,
            "spam_guard": False,
            "logs": False,
            "completed": False,
        }
    )
    assert labels(view) == [
        "Jump to a Specific Test",
        "Start Next Test",
        "Setup Home",
        "Close",
    ]
    assert select_labels(view) == []
    assert picker_labels(view, "dank_setup_guided_test:jump:open:v1") == ["Simple Verify"]
    assert "Finish Setup" not in labels(view)


def test_feature_test_pages_expose_only_relevant_guided_actions() -> None:
    tickets = compact.FeatureTestView(
        {"tickets": True},
        frozenset(),
        "tickets",
    )
    verify = compact.FeatureTestView(
        {"basic_verify": True},
        frozenset(),
        "simple_verify",
    )
    logs = compact.FeatureTestView(
        {"logs": True},
        frozenset(),
        "logs",
    )

    assert labels(tickets) == [
        "Post / Refresh Ticket Panel",
        "Create Test Ticket",
        "Mark Passed & Continue",
        "Back to Test List",
        "Close",
    ]
    assert labels(verify) == [
        "Post / Refresh Verify Panel",
        "Mark Passed & Continue",
        "Back to Test List",
        "Close",
    ]
    assert labels(logs) == [
        "Mark Passed & Continue",
        "Back to Test List",
        "Close",
    ]


def test_custom_core_picker_has_predictable_navigation() -> None:
    state = type(
        "State",
        (),
        {
            "tickets": True,
            "verification": False,
            "voice": False,
            "id_verify": False,
            "spamguard": True,
            "moderation": True,
            "as_payload": lambda self: {
                "tickets_enabled": True,
                "verification_enabled": False,
                "voice_verification_enabled": False,
                "id_verify_enabled": False,
                "spam_guard_enabled": True,
                "moderation_enabled": True,
            },
        },
    )()
    view = fresh.CustomServiceModeView(state)
    view_labels = labels(view)
    assert "Continue Setup" in view_labels
    assert "Back" in view_labels
    assert "Setup Home" in view_labels
    assert "Close" in view_labels


def test_custom_picker_explains_core_modules_and_aio_tools() -> None:
    state = type(
        "State",
        (),
        {
            "tickets": True,
            "verification": False,
            "voice": False,
            "id_verify": False,
            "spamguard": True,
            "moderation": True,
            "as_payload": lambda self: {
                "tickets_enabled": True,
                "verification_enabled": False,
                "voice_verification_enabled": False,
                "id_verify_enabled": False,
                "spam_guard_enabled": True,
                "moderation_enabled": True,
            },
        },
    )()
    guild = type("Guild", (), {"id": 123})()
    embed = fresh._custom_services_embed(guild, state)
    assert embed.title == "🧩 Choose Core Features"
    assert "Manage Setup" in str(embed.description)
    assert "Core Modules" in field_names(embed)


def test_custom_voice_toggle_applies_and_explains_dependencies() -> None:
    payload, effective, changed, note = fresh._apply_custom_service_toggle(
        {
            "tickets_enabled": False,
            "verification_enabled": False,
            "voice_verification_enabled": False,
            "id_verify_enabled": False,
            "spam_guard_enabled": False,
            "moderation_enabled": False,
        },
        "voice_verification_enabled",
    )

    assert changed is True
    assert effective is True
    assert payload["voice_verification_enabled"] is True
    assert payload["verification_enabled"] is False
    assert payload["tickets_enabled"] is True
    assert payload["moderation_enabled"] is True
    assert "needs Tickets and Essential Logs" in note
    assert "turned on" in note


def test_custom_dependency_cannot_be_silently_disabled() -> None:
    payload, effective, changed, note = fresh._apply_custom_service_toggle(
        {
            "tickets_enabled": True,
            "verification_enabled": False,
            "voice_verification_enabled": True,
            "id_verify_enabled": False,
            "spam_guard_enabled": False,
            "moderation_enabled": True,
        },
        "tickets_enabled",
    )

    assert changed is False
    assert effective is True
    assert payload["tickets_enabled"] is True
    assert payload["voice_verification_enabled"] is True
    assert "Voice Verify" in note
    assert "needs" in note


def test_custom_spamguard_toggle_explains_log_dependency() -> None:
    payload, effective, changed, note = fresh._apply_custom_service_toggle(
        {
            "tickets_enabled": False,
            "verification_enabled": False,
            "voice_verification_enabled": False,
            "id_verify_enabled": False,
            "spam_guard_enabled": False,
            "moderation_enabled": False,
        },
        "spam_guard_enabled",
    )

    assert changed is True
    assert effective is True
    assert payload["spam_guard_enabled"] is True
    assert payload["moderation_enabled"] is True
    assert "SpamGuard needs Essential Logs" in note


def test_template_preview_uses_current_quick_setup_language() -> None:
    embed = build_setup_template_embed(
        selected_key="custom_setup",
        guild_name="Example Server",
    )
    rendered = "\n".join(
        [
            str(embed.title or ""),
            str(embed.description or ""),
            *[str(field.value) for field in embed.fields],
        ]
    )
    assert "Use This Plan" in rendered
    assert "Manage Setup" in rendered
    assert "Use My Existing Server" not in rendered
