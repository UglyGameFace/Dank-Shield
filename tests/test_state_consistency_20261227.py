"""State-consistency contracts (2026-12-27): one fact, one wording, everywhere.

Repro for the owner's screenshot from The 420 Lobby (2026-12-27 ~01:44 ET):
the Check panel said "Setup isn't finished yet" with a "Finish setup"
route button, while the Setup panel it opened said "Ready for real
testing · 10/10 required" and offered "Start Guided Test" — and Check's
press counters read 0 on the panel the owner reached by pressing a
button. See REPRO-PACK-CONSISTENCY.md.

Contracts pinned here:
- A: home/Check setup wording == Setup panel status + next step, both
  derived from the one setup-phase source of truth.
- B: every Check route button for setup names the primary control that
  actually exists on the Setup home for that phase.
- C: Check's press counters include the press that opened Check,
  exactly once, regardless of listener/callback ordering.
- Audit pairs that already agree stay pinned (protection state labels,
  anti-nuke overview vs section).
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import discord

from stoney_verify import guild_config, press_answer
from stoney_verify import interaction_guard as guard
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.commands_ext import public_home_status as home_status
from stoney_verify.commands_ext import public_protection_center as protection
from stoney_verify.commands_ext import public_setup_recommend as recommend
from stoney_verify.setup_ui import public_setup_compact as compact_setup
from stoney_verify.setup_ui import public_setup_guided_test as guided
from stoney_verify.tickets_new import repository as tickets_repo

LOBBY_CFG = {
    "setup_choice": "id_check",
    "setup_choice_label": "Your features",
    "setup_completed": False,
    "tickets_enabled": True,
    "id_verify_enabled": True,
    "spam_guard_enabled": True,
    "logs_enabled": True,
    "unverified_role_id": "0",
}


def _guild() -> SimpleNamespace:
    return SimpleNamespace(
        id=1514374173517152418,
        name="The 420 Lobby",
        member_count=215,
        get_role=lambda _role_id: None,
    )


def _stub_home_sources(monkeypatch, cfg, progress) -> None:
    async def fake_config(_guild_id, **_kwargs):
        return dict(cfg)

    async def fake_spam(_guild_id):
        return {"enabled": True}, "loaded"

    async def fake_tickets(*, guild_id, **_kwargs):
        return []

    async def fake_progress(_guild):
        return progress

    monkeypatch.setattr(guild_config, "get_guild_config", fake_config)
    monkeypatch.setattr(protection, "_load_spam_settings", fake_spam)
    monkeypatch.setattr(protection, "_protection_state", lambda cfg, spam: "safe")
    monkeypatch.setattr(tickets_repo, "list_open_tickets_for_guild", fake_tickets)
    monkeypatch.setattr(recommend, "_setup_progress", fake_progress)


def _setup_attention(status) -> home_status.AttentionItem:
    # The setup item's route key follows the phase's resolver since
    # 2026-12-28 (setup_center / setup_guided_test / setup_finish);
    # match the item by its text, not one historical key.
    items = [
        item for item in status.attention if str(item.text).startswith("Setup —")
    ]
    assert items, f"no setup attention item in {[i.text for i in status.attention]}"
    return items[0]


async def _setup_panel_status_and_next(monkeypatch, cfg, progress):
    async def fake_config(_guild_id, **_kwargs):
        return dict(cfg)

    async def fake_progress(_guild):
        return progress

    monkeypatch.setattr(compact_setup, "get_guild_config", fake_config)
    monkeypatch.setattr(compact_setup, "_ORIGINAL_PROGRESS", fake_progress)
    embed, _view = await compact_setup._main_payload(_guild())
    status_label = re.search(r"\*\*(.+?)\*\*", embed.description).group(1)
    next_text = next(field.value for field in embed.fields if field.name == "Next")
    return status_label, next_text


# --- A: one setup state, named identically on both panels ---------------------


def test_home_check_and_setup_panel_agree_for_lobby_state(monkeypatch) -> None:
    progress = ("✅ all required", 10, 10, "unused")
    _stub_home_sources(monkeypatch, LOBBY_CFG, progress)

    async def run():
        status = await home_status.load_home_status(_guild())
        setup_status, setup_next = await _setup_panel_status_and_next(
            monkeypatch, LOBBY_CFG, progress
        )
        return status, setup_status, setup_next

    status, setup_status, setup_next = asyncio.run(run())

    # The Setup panel's own words for the Lobby's real state: every
    # required item is configured, so the setup IS complete — the
    # never-marked guided-test checklist (setup_completed=False in
    # LOBBY_CFG) no longer demotes it (owner order 2026-12-31).
    assert setup_status == "Setup complete"
    assert setup_next == "Choose a section below whenever you need to change something."
    # Home agrees by having nothing to nag about: no setup attention
    # item at all, and the staff home's Setup field uses the same
    # status label as the Setup panel.
    assert [
        i for i in status.attention if str(i.text).startswith("Setup —")
    ] == []
    assert status.setup_label == setup_status
    assert status.setup_done is True


# --- B: the route button names a control that exists on the destination ------


_PHASE_SCENARIOS = {
    "not_started": (
        {},
        ("", 0, 10, "Choose what this server should use."),
        dict(ready=False, started=False, completed=False),
    ),
    "in_progress": (
        {"setup_choice": "id_check", "setup_completed": False},
        ("", 4, 10, "Pick the staff role."),
        dict(ready=False, started=True, completed=False),
    ),
    # The fully configured state (formerly "ready_for_testing") is no
    # longer a nagging phase, so it has no route button to check; it is
    # covered by test_fully_configured_setup_needs_no_attention_item.
}


def test_check_route_label_names_a_real_setup_home_control(monkeypatch) -> None:
    for name, (cfg, progress, view_kwargs) in _PHASE_SCENARIOS.items():
        _stub_home_sources(monkeypatch, cfg, progress)
        status = asyncio.run(home_status.load_home_status(_guild()))
        item = _setup_attention(status)

        view = guided.GuidedSetupHomeView(**view_kwargs)
        labels = [str(getattr(child, "label", "") or "") for child in view.children]
        primary = next(
            str(getattr(child, "label", "") or "")
            for child in view.children
            if str(getattr(child, "custom_id", "") or "") == "dank_setup_home:continue"
        )
        assert item.button_label in labels, f"{name}: route {item.button_label!r} not on Setup home {labels}"
        assert item.button_label == primary, f"{name}: route {item.button_label!r} != primary {primary!r}"


def test_completed_setup_needs_no_attention_item(monkeypatch) -> None:
    cfg = dict(LOBBY_CFG, setup_completed=True)
    _stub_home_sources(monkeypatch, cfg, ("", 10, 10, "unused"))

    status = asyncio.run(home_status.load_home_status(_guild()))

    assert [
        i for i in status.attention if str(i.text).startswith("Setup —")
    ] == []
    assert status.setup_label == "Setup complete"
    assert status.setup_done is True


def test_fully_configured_setup_needs_no_attention_item(monkeypatch) -> None:
    # LOBBY_CFG itself: every required item configured, the guided
    # test never finished (setup_completed=False). Since 2026-12-31
    # that is simply a completed setup — home must not nag about it.
    _stub_home_sources(monkeypatch, LOBBY_CFG, ("", 10, 10, "unused"))

    status = asyncio.run(home_status.load_home_status(_guild()))

    assert [
        i for i in status.attention if str(i.text).startswith("Setup —")
    ] == []
    assert status.setup_label == "Setup complete"
    assert status.setup_done is True


# --- C: Check counts the press that opened it ---------------------------------


class _Response:
    def __init__(self) -> None:
        self.done = False
        self.edits: list[dict] = []

    def is_done(self) -> bool:
        return self.done

    async def edit_message(self, **payload) -> None:
        self.done = True
        self.edits.append(payload)

    async def send_message(self, **payload) -> None:
        self.done = True


def _press_interaction(interaction_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=interaction_id,
        type=discord.InteractionType.component,
        data={"custom_id": "dank:home:check:v1", "component_type": 2},
        user=SimpleNamespace(id=7),
        guild=SimpleNamespace(id=1, name="The 420 Lobby", member_count=215),
        channel=SimpleNamespace(id=2),
        message=SimpleNamespace(id=3),
        client=SimpleNamespace(guilds=[object()] * 10),
        response=_Response(),
        followup=SimpleNamespace(),
    )


def _counts(embed) -> tuple[int, int]:
    match = re.search(r"(\d+) received • (\d+) answered", embed.description)
    assert match, embed.description
    return int(match.group(1)), int(match.group(2))


def test_check_panel_counts_the_press_that_opened_it(monkeypatch) -> None:
    monkeypatch.setattr(
        guard,
        "_CONSTRUCTION_GATE_STATUS",
        {"ok": True, "persistent_view_count": 27, "duplicate_custom_ids": [], "blockers": []},
    )

    async def run() -> tuple[tuple[int, int], tuple[int, int]]:
        # Order 1 — the live race: the view callback renders BEFORE the
        # on_interaction listener records the press.
        press_answer.clear_press_answer_records()
        first = _press_interaction(9_000_000_001)
        home = surface.CompactDankHomeView(7, is_staff=True)
        check_button = next(
            child for child in home.children
            if str(getattr(child, "custom_id", "")) == "dank:home:check:v1"
        )
        await check_button.callback(first)
        callback_first = _counts(first.response.edits[-1]["embed"])

        # Order 2 — listener first (track_press), callback second: the
        # press must still be counted exactly once, not twice.
        press_answer.clear_press_answer_records()
        second = _press_interaction(9_000_000_002)
        assert press_answer.track_press(second) is True
        await check_button.callback(second)
        listener_first = _counts(second.response.edits[-1]["embed"])
        return callback_first, listener_first

    callback_first, listener_first = asyncio.run(run())
    assert callback_first == (1, 1), callback_first
    assert listener_first == (1, 1), listener_first


# --- the source of truth itself ------------------------------------------------


def test_setup_phase_vocabulary_is_single_and_complete() -> None:
    from stoney_verify.setup_service_state import setup_phase

    not_started = setup_phase(started=False, done=0, total=10, completed=False)
    in_progress = setup_phase(started=True, done=4, total=10, completed=False, next_step="Pick the staff role.")
    ready = setup_phase(started=True, done=10, total=10, completed=False)
    complete = setup_phase(started=True, done=10, total=10, completed=True)

    assert not_started.status_label == "Not started"
    assert not_started.primary_action_label == "Start Setup"
    assert in_progress.status_label == "6 required items left"
    assert in_progress.primary_action_label == "Continue Setup"
    assert in_progress.next_step == "Pick the staff role."
    # All required items verified present = complete, with or without
    # the guided-test finish record (2026-12-31 configuration truth).
    assert ready.phase == complete.phase
    assert ready.status_label == "Setup complete"
    assert ready.next_step == "Choose a section below whenever you need to change something."
    assert ready.primary_action_label == "View Setup Summary"
    assert ready.is_complete is True
    assert complete.status_label == "Setup complete"
    assert complete.primary_action_label == "View Setup Summary"


# --- audit pairs that already agree (pinned so they stay that way) ------------


def test_protection_labels_cover_every_protection_state() -> None:
    for state in ("off", "safe", "strict", "custom"):
        status = home_status.HomeStatus(guild_name="X", protection=state)
        assert status.protection_label != "Unknown", state


def test_antinuke_overview_and_section_read_the_same_state() -> None:
    guild = SimpleNamespace(id=1, name="X")
    for cfg, expected in (
        ({"antinuke_enabled": True}, "On"),
        ({"antinuke_enabled": False}, "Off"),
    ):
        overview = protection._protection_embed(guild, cfg, {}, "test", section="overview")
        section = protection._protection_embed(guild, cfg, {}, "test", section="antinuke")
        assert f"AntiNuke: **{expected}**" in overview.description
        field = next(f.value for f in section.fields if "AntiNuke" in f.name)
        assert f"Enabled: **{'Yes' if expected == 'On' else 'No'}**" in field
