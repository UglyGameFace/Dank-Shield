"""Profile Role Selector expansion (Slice B) — data, mechanics, replay.

Covers the expanded Pronouns / Identity lists (split into Core +
Neopronouns and Core + More identities picker pages), the new Games,
Schedule & Region, Vibe and Colors groups, single-pick enforcement,
cross-page accumulation, and a replay of the pre-expansion option lists
(per the test-rule-changes skill: old accepted picks stay accepted —
a member holding any old role loses nothing under the new logic).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from stoney_verify.commands_ext import public_self_roles_group as profiles
from stoney_verify.ui import cards


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------------------
# Pre-expansion option lists (fixtures from main before this change)
# ---------------------------------------------------------------------------

OLD_PRONOUN_ROLE_NAMES = (
    "Pronouns: he/him",
    "Pronouns: she/her",
    "Pronouns: they/them",
    "Pronouns: he/they",
    "Pronouns: she/they",
    "Pronouns: it/its",
    "Pronouns: any pronouns",
    "Pronouns: no pronouns",
    "Pronouns: ask me",
)

OLD_IDENTITY_ROLE_NAMES = (
    "Identity: man",
    "Identity: woman",
    "Identity: non-binary",
    "Identity: genderfluid",
    "Identity: agender",
    "Identity: trans",
    "Identity: questioning",
    "Identity: prefer not to say",
)

OLD_INTEREST_ROLE_NAMES = (
    "Interest: gaming",
    "Interest: memes",
    "Interest: music",
    "Interest: movies",
    "Interest: anime",
    "Interest: smoke lounge",
    "Interest: late-night chat",
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

_state = SimpleNamespace()


def make_role(role_id: int, name: str) -> discord.Role:
    guild = SimpleNamespace(_state=_state, id=1)
    return discord.Role(
        state=_state,
        guild=guild,  # type: ignore[arg-type]
        data={
            "id": role_id,
            "name": name,
            "permissions": "0",
            "color": 0,
            "hoist": False,
            "mentionable": False,
            "managed": False,
            "position": 1,
            "flags": 0,
        },
    )


def roles_for(names: tuple[str, ...], *, start: int = 3000) -> list[discord.Role]:
    return [make_role(start + i, name) for i, name in enumerate(names)]


def by_name(roles: list[discord.Role]) -> dict[str, discord.Role]:
    return {role.name: role for role in roles}


def diff_ids(category: str, roles: list[discord.Role], selected: set[int], held: set[int], *, page=None):
    to_add, to_remove = profiles._profile_pick_diff(category, roles, selected, held, page=page)
    return [int(r.id) for r in to_add], [int(r.id) for r in to_remove]


# ---------------------------------------------------------------------------
# 1. The spec lists are exact
# ---------------------------------------------------------------------------


def test_pronoun_pages_match_the_spec() -> None:
    assert [profiles._short_role_label(n) for n in profiles.PRONOUN_CORE_ROLE_NAMES] == [
        "he/him", "she/her", "they/them", "it/its", "he/they", "she/they",
        "they/he", "they/she", "he/she", "she/he", "any pronouns",
        "no pronouns", "ask me", "custom",
    ]
    assert [profiles._short_role_label(n) for n in profiles.PRONOUN_NEOPRONOUN_ROLE_NAMES] == [
        "xe/xem", "fae/faer", "ze/zir", "ze/hir", "ey/em", "e/em",
        "ae/aer", "ve/ver", "per/pers", "star/star", "thon/thon",
    ]
    assert profiles.PROFILE_CATEGORY_PAGE_SIZES["pronouns"] == 14
    assert profiles.PROFILE_CATEGORY_PAGE_LABELS["pronouns"] == (
        "Pronouns — Core", "Pronouns — Neopronouns",
    )


def test_identity_pages_match_the_spec() -> None:
    assert [profiles._short_role_label(n) for n in profiles.IDENTITY_CORE_ROLE_NAMES] == [
        "man", "woman", "cisgender", "trans man", "trans woman",
        "transmasculine", "transfeminine", "trans", "non-binary",
        "demiboy", "demigirl", "demigender", "bigender", "pangender",
        "genderqueer", "gender non-conforming", "genderfluid",
        "genderflux", "agender", "queer (gender)", "questioning",
        "prefer not to say", "custom / ask staff",
    ]
    assert [profiles._short_role_label(n) for n in profiles.IDENTITY_MORE_ROLE_NAMES] == [
        "neutrois", "maverique", "xenogender", "enby",
    ]
    assert profiles.PROFILE_CATEGORY_PAGE_SIZES["identity"] == 23


def test_intersex_and_two_spirit_are_never_selectable() -> None:
    lowered = [name.casefold() for name in profiles._all_profile_role_names()]
    assert not any("intersex" in name for name in lowered)
    assert not any("two-spirit" in name or "two spirit" in name for name in lowered)


def test_games_schedule_vibe_colors_match_the_spec() -> None:
    assert [profiles._short_role_label(n) for n in profiles.DEFAULT_GAME_ROLE_NAMES] == [
        "Xbox", "PlayStation", "PC", "Switch",
        "FPS", "MMO", "Open World/Survival", "Racing", "Simulation",
        "Minecraft", "Warzone", "DMZ", "Black Ops 7", "MW4", "Fortnite",
        "GTA Online", "GTA VI", "Apex",
        "Valorant", "Overwatch 2", "Rocket League", "Roblox",
        "Helldivers 2", "Marvel Rivals", "Madden/2K",
    ]
    assert [profiles._short_role_label(n) for n in profiles.DEFAULT_SCHEDULE_REGION_ROLE_NAMES] == [
        "NA-East", "NA-West", "EU", "Wake & Bake", "Daytime",
        "Night Owl", "After Midnight", "Weekend Warrior",
    ]
    assert [profiles._short_role_label(n) for n in profiles.DEFAULT_VIBE_ROLE_NAMES] == [
        "Indica", "Sativa", "Hybrid", "Grower", "Sipper", "Movie Night",
        "Music/DJ", "Anime", "Munchies/Chef", "Art", "Cars", "Pets",
    ]
    assert len(profiles.DEFAULT_COLOR_ROLE_NAMES) == 12
    # Every color role carries a hex for the builder to create it with.
    assert set(profiles.PROFILE_COLOR_ROLE_HEX) == set(profiles.DEFAULT_COLOR_ROLE_NAMES)
    assert profiles.PROFILE_CATEGORY_MODES["colors"] == "single"
    # The game titles (12 originals + GTA VI + MW4 + DMZ + Black Ops 7,
    # with COD/Warzone renamed in place to Warzone) are the pingable ones.
    assert profiles.PROFILE_PINGABLE_ROLE_NAMES == frozenset(profiles.GAME_TITLE_ROLE_NAMES)


def test_every_category_fits_its_picker_pages() -> None:
    names = profiles._all_profile_role_names()
    assert len(names) == len({n.casefold() for n in names}), "duplicate role names"
    for key, (_emoji, _label, cat_names, _desc) in profiles.PROFILE_CATEGORIES.items():
        size = profiles._category_page_size(key)
        assert size <= 25
        for start in range(0, len(cat_names), size):
            assert len(cat_names[start:start + size]) <= 25


# ---------------------------------------------------------------------------
# 2. Replay: pre-expansion holders lose nothing
# ---------------------------------------------------------------------------


def test_replay_old_roles_still_exist_and_reconcile_clean() -> None:
    all_names = set(profiles._all_profile_role_names())
    for old in OLD_PRONOUN_ROLE_NAMES + OLD_IDENTITY_ROLE_NAMES + OLD_INTEREST_ROLE_NAMES:
        assert old in all_names, f"old role dropped from the selector: {old}"

    # A member holding every old pronoun role, pressing the legacy
    # unpaged picker with exactly those picks, gets a no-op diff.
    roles = roles_for(profiles.DEFAULT_PRONOUN_ROLE_NAMES)
    lookup = by_name(roles)
    old_ids = {int(lookup[name].id) for name in OLD_PRONOUN_ROLE_NAMES}
    add, remove = diff_ids("pronouns", roles, set(old_ids), set(old_ids))
    assert add == [] and remove == []

    roles = roles_for(profiles.DEFAULT_IDENTITY_ROLE_NAMES)
    lookup = by_name(roles)
    old_ids = {int(lookup[name].id) for name in OLD_IDENTITY_ROLE_NAMES}
    add, remove = diff_ids("identity", roles, set(old_ids), set(old_ids))
    assert add == [] and remove == []


def test_replay_old_picks_show_as_defaults_when_reopening() -> None:
    roles = roles_for(profiles.DEFAULT_PRONOUN_ROLE_NAMES)
    lookup = by_name(roles)
    held = [lookup[name] for name in OLD_PRONOUN_ROLE_NAMES]
    member = SimpleNamespace(id=42, roles=held)
    guild = SimpleNamespace(id=1)
    original = profiles._category_roles
    profiles._category_roles = lambda g, key: roles  # type: ignore[assignment]
    try:
        page0 = profiles.ProfileCategorySelectView(guild, member, "pronouns", page=0)
        page1 = profiles.ProfileCategorySelectView(guild, member, "pronouns", page=1)
    finally:
        profiles._category_roles = original  # type: ignore[assignment]
    defaults0 = {c.label for c in page0.choices if c.default}
    assert defaults0 == {profiles._short_role_label(n) for n in OLD_PRONOUN_ROLE_NAMES}
    assert page1.pages == 2
    assert not any(c.default for c in page1.choices)


# ---------------------------------------------------------------------------
# 3. Cross-page accumulation (split pages never strip each other)
# ---------------------------------------------------------------------------


def test_pronouns_page_two_press_keeps_page_one_picks() -> None:
    roles = roles_for(profiles.DEFAULT_PRONOUN_ROLE_NAMES)
    lookup = by_name(roles)
    held = {int(lookup["Pronouns: he/him"].id), int(lookup["Pronouns: they/them"].id)}
    add, remove = diff_ids(
        "pronouns", roles, {int(lookup["Pronouns: xe/xem"].id)}, held, page=1,
    )
    assert add == [int(lookup["Pronouns: xe/xem"].id)]
    assert remove == []


def test_pronouns_page_one_press_keeps_neopronoun_picks() -> None:
    roles = roles_for(profiles.DEFAULT_PRONOUN_ROLE_NAMES)
    lookup = by_name(roles)
    held = {int(lookup["Pronouns: he/him"].id), int(lookup["Pronouns: xe/xem"].id)}
    add, remove = diff_ids(
        "pronouns", roles, {int(lookup["Pronouns: she/her"].id)}, held, page=0,
    )
    assert add == [int(lookup["Pronouns: she/her"].id)]
    assert remove == [int(lookup["Pronouns: he/him"].id)]


def test_identity_more_page_press_keeps_core_picks() -> None:
    roles = roles_for(profiles.DEFAULT_IDENTITY_ROLE_NAMES)
    lookup = by_name(roles)
    held = {int(lookup["Identity: transmasculine"].id), int(lookup["Identity: demiboy"].id)}
    add, remove = diff_ids(
        "identity", roles, {int(lookup["Identity: enby"].id)}, held, page=1,
    )
    assert add == [int(lookup["Identity: enby"].id)]
    assert remove == []


def test_deselect_on_one_page_removes_only_that_pages_roles() -> None:
    roles = roles_for(profiles.DEFAULT_PRONOUN_ROLE_NAMES)
    lookup = by_name(roles)
    held = {int(lookup["Pronouns: he/him"].id), int(lookup["Pronouns: fae/faer"].id)}
    add, remove = diff_ids("pronouns", roles, set(), held, page=1)
    assert add == []
    assert remove == [int(lookup["Pronouns: fae/faer"].id)]


# ---------------------------------------------------------------------------
# 4. Single-pick groups replace only within their group
# ---------------------------------------------------------------------------


def test_colors_single_pick_replaces_within_group_only() -> None:
    roles = roles_for(profiles.DEFAULT_COLOR_ROLE_NAMES)
    lookup = by_name(roles)
    held = {int(lookup["Color: Dank Purple"].id)}
    add, remove = diff_ids(
        "colors", roles, {int(lookup["Color: Kush Green"].id)}, held,
    )
    assert add == [int(lookup["Color: Kush Green"].id)]
    assert remove == [int(lookup["Color: Dank Purple"].id)]

    # Picking none removes the held color.
    add, remove = diff_ids("colors", roles, set(), held)
    assert add == [] and remove == [int(lookup["Color: Dank Purple"].id)]

    # A stale press carrying two values keeps only the first in order.
    both = {int(lookup["Color: Kush Green"].id), int(lookup["Color: Ember Red"].id)}
    add, remove = diff_ids("colors", roles, both, set())
    assert add == [int(lookup["Color: Kush Green"].id)]


def test_colors_picker_is_single_select() -> None:
    roles = roles_for(profiles.DEFAULT_COLOR_ROLE_NAMES)
    member = SimpleNamespace(id=42, roles=[])
    original = profiles._category_roles
    profiles._category_roles = lambda g, key: roles  # type: ignore[assignment]
    try:
        view = profiles.ProfileCategorySelectView(SimpleNamespace(id=1), member, "colors")
    finally:
        profiles._category_roles = original  # type: ignore[assignment]
    select_item = view.children[0]
    assert select_item.max_values == 1
    assert select_item.min_values == 0
    assert len(view.choices) == 12


def test_vibe_strain_trio_is_single_pick_but_the_rest_is_multi() -> None:
    roles = roles_for(profiles.DEFAULT_VIBE_ROLE_NAMES)
    lookup = by_name(roles)
    held = {int(lookup["Vibe: Indica"].id), int(lookup["Vibe: Grower"].id)}
    selected = {int(lookup["Vibe: Sativa"].id), int(lookup["Vibe: Grower"].id)}
    add, remove = diff_ids("vibe", roles, selected, held)
    assert add == [int(lookup["Vibe: Sativa"].id)]
    assert remove == [int(lookup["Vibe: Indica"].id)]

    # Selecting two strains in one press keeps only the first.
    both = {int(lookup["Vibe: Indica"].id), int(lookup["Vibe: Hybrid"].id)}
    add, remove = diff_ids("vibe", roles, both, set())
    assert add == [int(lookup["Vibe: Indica"].id)]

    # Multi picks outside the trio accumulate freely.
    many = {int(lookup[n].id) for n in ("Vibe: Grower", "Vibe: Art", "Vibe: Pets", "Vibe: Cars")}
    add, remove = diff_ids("vibe", roles, many, set())
    assert sorted(add) == sorted(many)


# ---------------------------------------------------------------------------
# 5. Provisioning: create-or-lookup by exact name, idempotent, with attrs
# ---------------------------------------------------------------------------


class FakeGuild:
    def __init__(self) -> None:
        self.id = 99
        self.roles: list[discord.Role] = []
        self.created: list[dict[str, Any]] = []
        self._next_id = 5000

    async def create_role(self, **kwargs: Any) -> discord.Role:
        self.created.append(dict(kwargs))
        self._next_id += 1
        role = make_role(self._next_id, str(kwargs["name"]))
        self.roles.append(role)
        return role


def test_ensure_role_creates_once_then_looks_up() -> None:
    guild = FakeGuild()
    first = run(profiles._ensure_role(guild, "Game: Minecraft", reason="test", mentionable=True))  # type: ignore[arg-type]
    second = run(profiles._ensure_role(guild, "Game: Minecraft", reason="test", mentionable=True))  # type: ignore[arg-type]
    assert first is second
    assert len(guild.created) == 1
    assert guild.created[0]["mentionable"] is True


def test_create_profile_roles_provisions_everything_idempotently(monkeypatch) -> None:
    monkeypatch.setattr(profiles, "_can_manage", lambda role, guild: (True, ""))
    guild = FakeGuild()
    interaction = SimpleNamespace(user=SimpleNamespace(id=7, __str__=lambda self: "staff#1"))
    _roles, created, reused = run(profiles._create_profile_roles(interaction, guild))  # type: ignore[arg-type]
    assert sorted(created) == sorted(profiles._all_profile_role_names())
    assert reused == []

    by_kwargs = {c["name"]: c for c in guild.created}
    # Color roles are created with their hex + hoist; game titles pingable.
    assert by_kwargs["Color: Kush Green"]["colour"] == discord.Color(profiles.PROFILE_COLOR_ROLE_HEX["Color: Kush Green"])
    assert by_kwargs["Color: Kush Green"]["hoist"] is True
    assert by_kwargs["Game: Fortnite"]["mentionable"] is True
    assert by_kwargs["Game: Xbox"]["mentionable"] is False
    assert by_kwargs["Pronouns: he/him"]["mentionable"] is False

    guild.created.clear()
    _roles, created, reused = run(profiles._create_profile_roles(interaction, guild))  # type: ignore[arg-type]
    assert created == []
    assert sorted(reused) == sorted(profiles._all_profile_role_names())


# ---------------------------------------------------------------------------
# 6. Explainers + panel surface
# ---------------------------------------------------------------------------


def test_terms_embed_explains_every_new_term() -> None:
    embeds = profiles._profile_terms_embeds()
    # Partitioned for mobile: each builder stays within the field cap
    # the mobile-panel regression guard enforces.
    assert all(len(embed.fields) <= 4 for embed in embeds)
    text = "\n".join(
        f"{field.name}\n{field.value}" for embed in embeds for field in embed.fields
    )
    for term in (
        "they/he", "he/she", "xe/xem", "fae/faer", "ze/zir", "ze/hir",
        "ey/em", "e/em", "ae/aer", "ve/ver", "per/pers", "star/star",
        "thon/thon", "cisgender", "trans man", "trans woman",
        "transmasculine", "transfeminine", "demiboy", "demigirl",
        "demigender", "bigender", "pangender", "genderqueer",
        "gender non-conforming", "genderflux", "queer (gender)",
        "neutrois", "maverique", "xenogender", "enby",
        "intersex", "Two-Spirit", "Suggest one",
    ):
        assert term.casefold() in text.casefold(), f"missing explainer: {term}"
    for embed in embeds:
        for field in embed.fields:
            assert len(field.value) <= 1024


def test_new_sections_reachable_from_panel_and_editor() -> None:
    def suffixes(view) -> set[str]:
        return {
            str(item.custom_id)[len(profiles.PROFILE_PREFIX):]
            for item in view.walk_children()
            if isinstance(item, discord.ui.Button) and item.custom_id
        }

    legacy = suffixes(profiles.ProfilePanelView()) | suffixes(profiles.ProfileEditView())
    for key in ("games", "schedule_region", "vibe", "colors"):
        assert f"open:{key}" in legacy

    member = SimpleNamespace(roles=[])
    layout = profiles.ProfileEditorLayout(member)  # type: ignore[arg-type]
    assert cards.component_count(layout) <= cards.MAX_COMPONENTS
    layout_suffixes = suffixes(layout)
    for key in profiles.PROFILE_CATEGORIES:
        assert f"open:{key}" in layout_suffixes


# ---------------------------------------------------------------------------
# 7. End-to-end handler: a paged press applies only that page
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.sent: list[tuple[tuple, dict]] = []

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append((args, kwargs))
        self.done = True

    async def defer(self, *args: Any, **kwargs: Any) -> None:
        self.done = True


class _FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[tuple[tuple, dict]] = []

    async def send(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append((args, kwargs))


def test_handler_paged_pronoun_press_accumulates_across_pages(monkeypatch) -> None:
    from stoney_verify.commands_ext import public_profile_cards as cards_module

    roles = roles_for(profiles.DEFAULT_PRONOUN_ROLE_NAMES)
    lookup = by_name(roles)
    monkeypatch.setattr(profiles, "_category_roles", lambda guild, key: roles)
    monkeypatch.setattr(profiles, "_can_manage", lambda role, guild: (True, ""))

    held: dict[int, list[Any]] = {}
    monkeypatch.setattr(
        discord.Member, "roles",
        property(lambda self: list(held.get(id(self), []))),
    )
    calls: dict[str, list[list[int]]] = {"add": [], "remove": []}

    async def fake_add(self: Any, *picked: Any, reason: Any = None) -> None:
        calls["add"].append([int(r.id) for r in picked])

    async def fake_remove(self: Any, *picked: Any, reason: Any = None) -> None:
        calls["remove"].append([int(r.id) for r in picked])

    monkeypatch.setattr(discord.Member, "add_roles", fake_add)
    monkeypatch.setattr(discord.Member, "remove_roles", fake_remove)

    async def fake_invalidate(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(cards_module, "invalidate_member_live_cards", fake_invalidate)

    member = object.__new__(discord.Member)
    member._user = SimpleNamespace(id=43, name="user43", global_name=None, bot=False, discriminator="0", avatar=None)
    member.nick = None
    member.joined_at = None
    member._roles = []
    held[id(member)] = [lookup["Pronouns: he/him"]]

    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        user=member,
        data={
            "custom_id": "dank:profile:v1:select:pronouns:p1",
            "values": [str(int(lookup["Pronouns: xe/xem"].id))],
        },
        response=_FakeResponse(),
        followup=_FakeFollowup(),
        client=SimpleNamespace(),
    )
    assert run(profiles._handle_profile_interaction(interaction)) is True
    assert calls["add"] == [[int(lookup["Pronouns: xe/xem"].id)]]
    # The page-1 (Core) role survives a page-2 (Neopronouns) press.
    assert calls["remove"] == []


def test_games_picker_shows_all_25_roles_on_one_page() -> None:
    roles = roles_for(profiles.DEFAULT_GAME_ROLE_NAMES)
    member = SimpleNamespace(id=42, roles=[])
    original = profiles._category_roles
    profiles._category_roles = lambda g, key: roles  # type: ignore[assignment]
    try:
        view = profiles.ProfileCategorySelectView(SimpleNamespace(id=1), member, "games")
    finally:
        profiles._category_roles = original  # type: ignore[assignment]
    assert view.pages == 1
    assert len(view.choices) == 25
    assert view.children[0].max_values == 25
