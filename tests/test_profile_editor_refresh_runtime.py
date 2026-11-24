"""Profile editor refresh: a pick must not leave a stale editor behind.

Felix's live report (2026-11-23, #profile-role-selector): the "Your
profile" editor said Schedule & Region "Not set"; he tapped Add, picked
NA-East, got "✅ Added: @Region: NA-East" — and the editor still said
"Not set", because the flow stacked three ephemerals (editor snapshot,
picker, confirmation) and nothing ever updated the first one.

The fix, proven here:

- ``open:`` sends the category picker as a components-v2 layout
  (:class:`ProfileCategoryPickerLayout`) hosting the same house picker
  on the same legacy select custom_id;
- a ``select:`` pick on that v2 ephemeral replaces the picker message
  itself with a freshly built editor (post-pick roles) carrying an
  "✅ Added/Removed" notice — no stacked confirmation, no stale editor;
- ``clear`` on the v2 editor replaces it the same way;
- presses on legacy surfaces (public posted panels, classic-embed
  ephemerals such as the Member Setup interests picker) keep the exact
  old ack + followup-reply behavior and are never edited in place.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from stoney_verify.commands_ext import public_profile_cards as cards_module
from stoney_verify.commands_ext import public_self_roles_group as profiles
from stoney_verify.ui import cards

GUILD_ID = 777

REGION = SimpleNamespace(id=3001, name="Region: NA-East", mention="<@&3001>")
GAME = SimpleNamespace(id=3002, name="Game: FPS", mention="<@&3002>")


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def make_member(user_id: int) -> Any:
    member = object.__new__(discord.Member)
    member._user = SimpleNamespace(
        id=user_id, name=f"user{user_id}", global_name=None,
        bot=False, discriminator="0", avatar=None,
    )
    member.nick = None
    member.joined_at = None
    member._roles = []
    return member


class FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.sent: list[tuple[tuple, dict]] = []
        self.edits: list[dict] = []
        self.defer_kwargs: list[dict] = []

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append((args, kwargs))
        self.done = True

    async def edit_message(self, *args: Any, **kwargs: Any) -> None:
        self.edits.append(kwargs)
        self.done = True

    async def defer(self, *args: Any, **kwargs: Any) -> None:
        self.defer_kwargs.append(kwargs)
        self.done = True


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[tuple[tuple, dict]] = []

    async def send(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append((args, kwargs))


def make_interaction(
    user: Any,
    custom_id: str,
    *,
    values: list[str] | None = None,
    ephemeral: bool = True,
    components_v2: bool = True,
) -> Any:
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD_ID),
        user=user,
        guild_id=GUILD_ID,
        data={"custom_id": custom_id, "values": values or []},
        response=FakeResponse(),
        followup=FakeFollowup(),
        message=SimpleNamespace(
            flags=SimpleNamespace(ephemeral=ephemeral, components_v2=components_v2),
            embeds=[],
        ),
        client=SimpleNamespace(),
        original_edits=[],
    )

    async def edit_original_response(*args: Any, **kwargs: Any) -> None:
        interaction.original_edits.append(kwargs)

    interaction.edit_original_response = edit_original_response
    return interaction


@pytest.fixture
def role_plumbing(monkeypatch):
    """Fake role storage where add/remove actually change held roles."""
    by_category: dict[str, list[Any]] = {
        "schedule_region": [REGION],
        "games": [GAME],
    }
    monkeypatch.setattr(
        profiles, "_category_roles",
        lambda guild, key: list(by_category.get(key, [])),
    )
    monkeypatch.setattr(profiles, "_can_manage", lambda role, guild: (True, ""))

    held: dict[int, list[Any]] = {}
    monkeypatch.setattr(
        discord.Member, "roles",
        property(lambda self: list(held.get(id(self), []))),
    )
    calls: dict[str, list[list[int]]] = {"add": [], "remove": []}

    async def fake_add(self: Any, *picked: Any, reason: Any = None) -> None:
        calls["add"].append([int(role.id) for role in picked])
        held.setdefault(id(self), []).extend(picked)

    async def fake_remove(self: Any, *picked: Any, reason: Any = None) -> None:
        calls["remove"].append([int(role.id) for role in picked])
        current = held.setdefault(id(self), [])
        for role in picked:
            if role in current:
                current.remove(role)

    monkeypatch.setattr(discord.Member, "add_roles", fake_add)
    monkeypatch.setattr(discord.Member, "remove_roles", fake_remove)

    async def fake_invalidate(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(cards_module, "invalidate_member_live_cards", fake_invalidate)

    async def no_review(member: Any) -> str:
        return ""

    monkeypatch.setattr(profiles, "_profile_setup_review_notice", no_review)
    return held, calls


def _editor_texts(view: Any) -> str:
    return "\n".join(
        item.content
        for item in view.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    )


def _button(view: Any, custom_id: str) -> discord.ui.Button:
    for item in view.walk_children():
        if isinstance(item, discord.ui.Button) and item.custom_id == custom_id:
            return item
    raise AssertionError(f"missing button {custom_id}")


def _followup_texts(interaction: Any) -> list[str]:
    return [str(args[0]) for args, _ in interaction.followup.sent if args]


# ---------------------------------------------------------------------------
# The Felix scenario: pick on the v2 picker refreshes the message in place
# ---------------------------------------------------------------------------


def test_pick_replaces_picker_message_with_refreshed_editor(role_plumbing) -> None:
    held, calls = role_plumbing
    member = make_member(629459300854661120)
    held[id(member)] = []

    interaction = make_interaction(
        member,
        "dank:profile:v1:select:schedule_region",
        values=[str(REGION.id)],
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True

    # The role application itself is unchanged.
    assert calls["add"] == [[REGION.id]]
    assert calls["remove"] == []

    # Acked as a deferred message update (no ephemeral "thinking"), so the
    # picker message itself could be replaced.
    assert interaction.response.defer_kwargs == [{}]

    # Exactly one in-place replacement, and it is a rebuilt editor whose
    # Schedule & Region section reflects the just-added role.
    assert len(interaction.original_edits) == 1
    view = interaction.original_edits[0]["view"]
    assert isinstance(view, profiles.ProfileEditorLayout)
    texts = _editor_texts(view)
    assert "NA-East" in texts
    assert "✅ Added: <@&3001>" in texts
    assert _button(view, "dank:profile:v1:open:schedule_region").label == "Change"

    # No stacked confirmation ephemeral anymore.
    assert interaction.followup.sent == []
    assert interaction.response.sent == []


def test_pick_removal_refreshes_editor_back_to_not_set(role_plumbing) -> None:
    held, calls = role_plumbing
    member = make_member(51)
    held[id(member)] = [REGION]

    interaction = make_interaction(
        member,
        "dank:profile:v1:select:schedule_region",
        values=[],
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert calls["remove"] == [[REGION.id]]

    assert len(interaction.original_edits) == 1
    view = interaction.original_edits[0]["view"]
    texts = _editor_texts(view)
    assert "✅ Removed: <@&3001>" in texts
    assert _button(view, "dank:profile:v1:open:schedule_region").label == "Add"
    assert interaction.followup.sent == []


def test_paged_pick_on_v2_picker_stays_page_scoped_and_refreshes(role_plumbing, monkeypatch) -> None:
    roles = [
        SimpleNamespace(id=2000 + i, name=f"Interest: thing{i}", mention=f"<@&{2000 + i}>")
        for i in range(30)
    ]
    monkeypatch.setattr(profiles, "_category_roles", lambda guild, key: roles)
    held, calls = role_plumbing
    member = make_member(52)
    held[id(member)] = [roles[0]]  # a page-0 role

    interaction = make_interaction(
        member,
        "dank:profile:v1:select:interests:p1",
        values=["2027"],
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert calls["add"] == [[2027]]
    assert calls["remove"] == []  # page-0 role survives a page-1 press
    assert len(interaction.original_edits) == 1
    assert isinstance(interaction.original_edits[0]["view"], profiles.ProfileEditorLayout)


def test_pick_failure_keeps_reply_and_never_replaces(role_plumbing, monkeypatch) -> None:
    held, calls = role_plumbing
    member = make_member(53)
    held[id(member)] = []

    async def broken_add(self: Any, *picked: Any, reason: Any = None) -> None:
        raise RuntimeError("discord down")

    monkeypatch.setattr(discord.Member, "add_roles", broken_add)

    interaction = make_interaction(
        member,
        "dank:profile:v1:select:schedule_region",
        values=[str(REGION.id)],
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert interaction.original_edits == []
    assert any(
        "Could not update your profile tags" in text
        for text in _followup_texts(interaction)
    )


# ---------------------------------------------------------------------------
# Legacy surfaces: identical old behavior, never edited in place
# ---------------------------------------------------------------------------


def test_pick_on_classic_ephemeral_keeps_followup_reply(role_plumbing) -> None:
    held, calls = role_plumbing
    member = make_member(54)
    held[id(member)] = []

    interaction = make_interaction(
        member,
        "dank:profile:v1:select:schedule_region",
        values=[str(REGION.id)],
        ephemeral=True,
        components_v2=False,  # e.g. the Member Setup interests picker
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert calls["add"] == [[REGION.id]]
    assert interaction.response.defer_kwargs == [{"ephemeral": True, "thinking": True}]
    assert interaction.original_edits == []
    assert any("Added: <@&3001>" in text for text in _followup_texts(interaction))


def test_pick_on_public_message_keeps_followup_reply(role_plumbing) -> None:
    held, calls = role_plumbing
    member = make_member(55)
    held[id(member)] = []

    interaction = make_interaction(
        member,
        "dank:profile:v1:select:schedule_region",
        values=[str(REGION.id)],
        ephemeral=False,
        components_v2=False,
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert interaction.original_edits == []
    assert any("Added: <@&3001>" in text for text in _followup_texts(interaction))


# ---------------------------------------------------------------------------
# Clear: refreshed on the v2 editor, untouched on legacy panels
# ---------------------------------------------------------------------------


def test_clear_on_v2_editor_replaces_it_with_cleared_editor(role_plumbing) -> None:
    held, calls = role_plumbing
    member = make_member(56)
    held[id(member)] = [REGION, GAME]

    interaction = make_interaction(member, "dank:profile:v1:clear")
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert sorted(calls["remove"][0]) == [REGION.id, GAME.id]
    assert held[id(member)] == []

    assert len(interaction.original_edits) == 1
    view = interaction.original_edits[0]["view"]
    assert isinstance(view, profiles.ProfileEditorLayout)
    texts = _editor_texts(view)
    assert "✅ Removed your optional profile tags." in texts
    assert _button(view, "dank:profile:v1:open:schedule_region").label == "Add"
    assert _button(view, "dank:profile:v1:open:games").label == "Add"
    assert interaction.followup.sent == []


def test_clear_on_public_panel_never_edits_the_shared_message(role_plumbing) -> None:
    held, calls = role_plumbing
    member = make_member(57)
    held[id(member)] = [REGION]

    interaction = make_interaction(
        member,
        "dank:profile:v1:clear",
        ephemeral=False,
        components_v2=True,  # the posted ProfilePanelLayout is v2 but public
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert calls["remove"] == [[REGION.id]]
    assert interaction.original_edits == []
    assert interaction.response.edits == []
    assert any(
        "Removed your optional profile tags." in text
        for text in _followup_texts(interaction)
    )


# ---------------------------------------------------------------------------
# open: now sends the v2 picker layout hosting the same house picker
# ---------------------------------------------------------------------------


def test_open_sends_v2_picker_layout_with_legacy_select_id(role_plumbing) -> None:
    member = make_member(58)
    interaction = make_interaction(member, "dank:profile:v1:open:schedule_region")
    assert run(profiles._handle_profile_interaction(interaction)) is True

    assert len(interaction.response.sent) == 1
    _args, kwargs = interaction.response.sent[0]
    assert kwargs["ephemeral"] is True
    assert "embed" not in kwargs
    view = kwargs["view"]
    assert isinstance(view, profiles.ProfileCategoryPickerLayout)
    assert view.has_components_v2()
    selects = [i for i in view.walk_children() if isinstance(i, discord.ui.Select)]
    assert [s.custom_id for s in selects] == ["dank:profile:v1:select:schedule_region"]


def test_picker_layout_pages_and_page_button_swaps_layout() -> None:
    roles = [
        SimpleNamespace(id=2000 + i, name=f"Interest: thing{i}", mention=f"<@&{2000 + i}>")
        for i in range(30)
    ]
    original = profiles._category_roles
    profiles._category_roles = lambda guild, key: roles  # type: ignore[assignment]
    try:
        member = SimpleNamespace(id=42, roles=[])
        layout = profiles.ProfileCategoryPickerLayout(SimpleNamespace(id=GUILD_ID), member, "interests")  # type: ignore[arg-type]
        assert layout.pages == 2
        next_button = next(
            item for item in layout.walk_children()
            if isinstance(item, discord.ui.Button)
            and item.custom_id == "dank:profile:v1:select_page:interests:next"
        )

        press = SimpleNamespace(response=FakeResponse())
        run(next_button.callback(press))  # type: ignore[arg-type]
        assert len(press.response.edits) == 1
        new_view = press.response.edits[0]["view"]
        assert isinstance(new_view, profiles.ProfileCategoryPickerLayout)
        assert new_view.page == 1
        selects = [i for i in new_view.walk_children() if isinstance(i, discord.ui.Select)]
        assert [s.custom_id for s in selects] == ["dank:profile:v1:select:interests:p1"]
    finally:
        profiles._category_roles = original  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Editor notice: visible, and never pushes past the component ceiling
# ---------------------------------------------------------------------------


def test_editor_notice_combinations_stay_within_component_cap() -> None:
    member = SimpleNamespace(roles=[])
    baseline_ids: set[str] | None = None
    for notice in ("", "✅ Added: <@&3001>"):
        for review in ("", "The server added new options. Take a look?"):
            view = profiles.ProfileEditorLayout(member, setup_review=review, notice=notice)  # type: ignore[arg-type]
            assert cards.component_count(view) <= cards.MAX_COMPONENTS
            ids = {
                str(item.custom_id)
                for item in view.walk_children()
                if isinstance(item, discord.ui.Button) and item.custom_id
            }
            if baseline_ids is None:
                baseline_ids = ids
            assert ids == baseline_ids, "notice/review must not change editor actions"
            if notice:
                assert notice in _editor_texts(view)
