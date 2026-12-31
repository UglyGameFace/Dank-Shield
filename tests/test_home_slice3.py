"""Slice 3 (menu production spec §4.1): the new single home panel.

Evidence for the approved home design:

- ONE home, same for everyone, max 10 controls; the only audience
  difference is the two staff-only controls (Safety, Members) — same
  layout, same order otherwise.
- Attention is TEXT pointing at Check; it never adds, removes, or moves
  a control.
- Every home button is driven to a real answered panel: routed centres
  record their canonical feature key (each key is a registered feature
  with a real dispatch branch — see the registry tests), and Check /
  Help / All Features / Close run their real code paths here.
- Check is a real minimal panel reading the shipped status surfaces
  (Slice 2 boot self-test + Slice 1 press counters).
- Old posted home panels: the routed-task custom_ids are unchanged, so
  old staff-home task presses land on the new home's buttons; the old
  member home's picker/find ids live on in All Features (Directory).
- 2026-12-31 (home Voice entry): the owner reported "voice isn't on
  the home page" — the Voice & Accessibility section was only behind
  All Features -> Choose a Section. Home now carries a Voice button
  opening that section in one press; to hold the 10-control cap the
  Roles task button moved into its section (All Features -> Choose a
  Section -> Members, Roles & Profiles). The layouts below pin the
  restructured home.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord

from stoney_verify import interaction_guard as guard
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.commands_ext import public_home_status as home_status


def _status(**overrides) -> home_status.HomeStatus:
    from stoney_verify.setup_service_state import setup_phase

    values = dict(
        guild_name="The Smoke Room",
        protection="safe",
        open_tickets=0,
        pending_verification=0,
    )
    setup_done = overrides.pop("setup_done", True)
    values.update(overrides)
    if setup_done is None:
        phase = None
    elif setup_done:
        phase = setup_phase(started=True, done=10, total=10, completed=True)
    else:
        # Genuinely incomplete configuration. (An all-items-done phase
        # is complete since 2026-12-31, finished flag or not.)
        phase = setup_phase(
            started=True,
            done=4,
            total=10,
            completed=False,
            next_step="Pick the staff role.",
        )
    return home_status.HomeStatus(setup=phase, **values)


def _labels(view) -> list[str]:
    return [str(getattr(item, "label", "") or "") for item in view.children]


def _ids(view) -> list[str]:
    return [str(getattr(item, "custom_id", "") or "") for item in view.children]


def _rows(view) -> dict[int, list]:
    rows: dict[int, list] = {}
    for item in view.children:
        rows.setdefault(int(item.row or 0), []).append(item)
    return rows


def _button(view, custom_id: str):
    for item in view.children:
        if str(getattr(item, "custom_id", "") or "") == custom_id:
            return item
    raise AssertionError(f"button not found: {custom_id}")


# --- layout -------------------------------------------------------------------


def test_member_home_layout_is_the_spec_panel() -> None:
    view = surface.CompactDankHomeView(1)

    assert _labels(view) == [
        "Tickets", "Verify", "Setup", "Check", "Help", "Voice",
        "All Features", "Close",
    ]
    assert len(view.children) <= 10
    rows = _rows(view)
    assert [i.label for i in rows[0]] == ["Tickets", "Verify", "Setup", "Check"]
    assert [i.label for i in rows[2]] == ["All Features", "Close"]
    assert len(_ids(view)) == len(set(_ids(view)))
    assert all(len(label) <= 20 for label in _labels(view))


def test_staff_home_adds_only_safety_and_members_in_the_same_order() -> None:
    view = surface.CompactDankHomeView(1, status=_status(), is_staff=True)

    assert _labels(view) == [
        "Tickets", "Verify", "Safety", "Members", "Setup",
        "Check", "Help", "Voice", "All Features", "Close",
    ]
    assert len(view.children) == 10
    rows = _rows(view)
    assert [i.label for i in rows[0]] == ["Tickets", "Verify", "Safety", "Members"]
    assert [i.label for i in rows[1]] == ["Setup", "Check", "Help", "Voice"]
    assert [i.label for i in rows[2]] == ["All Features", "Close"]


def test_member_and_staff_home_differ_only_by_the_two_staff_controls() -> None:
    member = surface.CompactDankHomeView(1)
    staff = surface.CompactDankHomeView(1, status=_status(), is_staff=True)

    staff_only = [label for label in _labels(staff) if label not in _labels(member)]
    assert staff_only == ["Safety", "Members"]
    # Removing the staff controls leaves the identical sequence.
    assert [label for label in _labels(staff) if label not in staff_only] == _labels(member)


def test_attention_is_text_and_never_changes_the_controls() -> None:
    calm = surface.CompactDankHomeView(1, status=_status(), is_staff=True)
    busy = surface.CompactDankHomeView(
        1,
        status=_status(setup_done=False, protection="off", open_tickets=3, pending_verification=2),
        is_staff=True,
    )

    assert _ids(busy) == _ids(calm)
    assert _labels(busy) == _labels(calm)
    assert not any(cid.startswith("dank:home:attention:") for cid in _ids(busy))

    embed = surface._home_embed(
        _status(setup_done=False, protection="off", open_tickets=3, pending_verification=2)
    )
    needs = next(f for f in embed.fields if f.name == "Needs attention")
    assert "press 🩺 Check" in needs.value
    # One shared setup vocabulary: a genuinely incomplete setup names
    # its remaining count on every surface, in the phase's own words.
    assert "6 required items left" in needs.value


def test_every_home_route_key_is_a_registered_feature() -> None:
    for _label, _emoji, key, _staff in surface.HOME_BUTTONS:
        assert key in surface._FEATURE_ROUTE_KEYS


# --- press paths ----------------------------------------------------------------


class _Response:
    def __init__(self) -> None:
        self.done = False
        self.edits: list[dict] = []
        self.sent: list[dict] = []

    def is_done(self) -> bool:
        return self.done

    async def edit_message(self, **payload) -> None:
        self.done = True
        self.edits.append(payload)

    async def send_message(self, **payload) -> None:
        self.done = True
        self.sent.append(payload)


class _Followup:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, **payload) -> None:
        self.sent.append(payload)


def _interaction(*, user_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        id=123456789,
        user=SimpleNamespace(id=user_id),
        guild=SimpleNamespace(id=1, name="The Smoke Room", member_count=42),
        channel=SimpleNamespace(id=2),
        message=SimpleNamespace(id=3),
        type=discord.InteractionType.component,
        client=SimpleNamespace(guilds=[object(), object(), object()]),
        response=_Response(),
        followup=_Followup(),
    )


def _routed(monkeypatch) -> list[str]:
    seen: list[str] = []

    async def fake_route(interaction, feature_key):
        seen.append(feature_key)
        await surface._private(interaction, f"opened {feature_key}")

    monkeypatch.setattr(surface, "_route_feature", fake_route)
    return seen


def test_every_routed_home_button_answers_with_its_feature(monkeypatch) -> None:
    seen = _routed(monkeypatch)

    async def run() -> None:
        view = surface.CompactDankHomeView(7, status=_status(), is_staff=True)
        for _label, _emoji, key, _staff in surface.HOME_BUTTONS:
            interaction = _interaction()
            button = _button(view, f"dank:home:task:{key}:v1")
            await button.callback(interaction)
            assert interaction.response.done, f"{key} press went unanswered"

    asyncio.run(run())
    assert seen == [key for _l, _e, key, _s in surface.HOME_BUTTONS]


def test_check_button_opens_the_real_check_panel(monkeypatch) -> None:
    monkeypatch.setattr(
        guard,
        "_CONSTRUCTION_GATE_STATUS",
        {"ok": True, "persistent_view_count": 27, "duplicate_custom_ids": [], "blockers": []},
    )

    async def run() -> None:
        view = surface.CompactDankHomeView(7, status=_status(), is_staff=True)
        interaction = _interaction()
        await _button(view, "dank:home:check:v1").callback(interaction)

        assert interaction.response.done
        payload = interaction.response.edits[-1]
        check_view = payload["view"]
        assert isinstance(check_view, surface.DankCheckView)
        embed = payload["embed"]
        assert "Everything checked is working" in embed.description
        assert "27 panels" in embed.description
        assert "Button presses since the bot started" in embed.description
        # Check itself always offers a way back and a way out.
        assert {"Home", "Close"} <= set(_labels(check_view))

    asyncio.run(run())


def test_check_panel_reports_blockers_and_attention_with_fix_routes(monkeypatch) -> None:
    monkeypatch.setattr(
        guard,
        "_CONSTRUCTION_GATE_STATUS",
        {
            "ok": False,
            "persistent_view_count": 27,
            "duplicate_custom_ids": [{"custom_id": "dank:x"}],
            "blockers": ["duplicate custom_id 'dank:x' claimed by A, B"],
        },
    )
    seen = _routed(monkeypatch)

    async def run() -> None:
        status = _status(setup_done=False)
        view = surface.CompactDankHomeView(7, status=status, is_staff=True)
        interaction = _interaction()
        await _button(view, "dank:home:check:v1").callback(interaction)

        payload = interaction.response.edits[-1]
        embed = payload["embed"]
        assert "Some things need attention" in embed.description
        assert "duplicate custom_id" in embed.description
        assert "6 required items left" in embed.description

        check_view = payload["view"]
        fix = _button(check_view, "dank:home:check:fix:setup_center:v1")
        # The route button names the Setup home's real primary control
        # for this phase — the action the user will actually find.
        assert fix.label == "Continue Setup"
        press = _interaction()
        await fix.callback(press)
        assert press.response.done

    asyncio.run(run())
    assert seen == ["setup_center"]


def test_help_button_opens_guides_home_not_a_settings_tree() -> None:
    async def run() -> None:
        view = surface.CompactDankHomeView(7)
        interaction = _interaction()
        await _button(view, "dank:navigation:help:v1").callback(interaction)

        assert interaction.response.done
        payload = interaction.response.edits[-1]
        assert isinstance(payload["view"], surface.CompactHelpView)
        assert payload["embed"].title == "❓ Learn Dank Shield"

    asyncio.run(run())


def test_all_features_button_opens_the_existing_catalogue() -> None:
    async def run() -> None:
        view = surface.CompactDankHomeView(7)
        interaction = _interaction()
        await _button(view, "dank:navigation:all:v1").callback(interaction)

        assert interaction.response.done
        payload = interaction.response.edits[-1]
        assert isinstance(payload["view"], surface.FeatureDirectoryView)
        assert payload["embed"].title == "📚 All Dank Shield Features"

    asyncio.run(run())


def test_close_button_answers_and_clears_the_panel() -> None:
    async def run() -> None:
        view = surface.CompactDankHomeView(7)
        interaction = _interaction()
        await _button(view, "dank:navigation:close:2:v1").callback(interaction)

        assert interaction.response.done
        payload = interaction.response.edits[-1]
        assert payload["view"] is None
        assert "closed" in str(payload["content"])

    asyncio.run(run())


# --- old posted home panels -------------------------------------------------------


def test_old_staff_home_task_ids_are_the_new_home_ids() -> None:
    """Old staff-home task presses dispatch to the new home's own buttons."""

    view = surface.CompactDankHomeView(1, status=_status(), is_staff=True)
    for key in ("tickets", "protection", "setup_center", "members_moderation"):
        assert f"dank:home:task:{key}:v1" in _ids(view)


def test_old_member_home_controls_live_on_in_all_features() -> None:
    """The old member home's picker/find controls survive inside Directory."""

    directory = surface.FeatureDirectoryView(1)
    ids = _ids(directory)
    assert "dank:home:sections:open:v1" in ids
    assert "dank:navigation:find:v1" in ids
    assert "dank:navigation:help:v1" in ids
    # And the new home itself keeps the shared navigation ids it had.
    home = surface.CompactDankHomeView(1)
    for cid in ("dank:navigation:all:v1", "dank:navigation:help:v1", "dank:navigation:close:2:v1"):
        assert cid in _ids(home)
