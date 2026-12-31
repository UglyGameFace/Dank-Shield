"""Home Voice entry (2026-12-31): the owner opened /dank home in
The 420 Lobby and reported "voice isn't on the home page".

Step 1 truth (code + live-container simulation agreed): the Voice &
Accessibility section view existed and listed Soundboard Studio,
Live Captions, AI Voice Safety, Temporary Voice Channels and VC
Callouts — but home linked to it only through All Features ->
Choose a Section, a dropdown. Home itself had no Voice entry, so a
feature the owner cannot find from home was not shipped.

The fix: a Voice button on the home panel itself opens the voice
category view in one press. To hold the home's 10-control cap, the
Roles task button moved into its section (All Features -> Choose a
Section -> Members, Roles & Profiles) — its route is unchanged.

Press tests follow the PR #1019 pattern: REAL buttons, REAL route,
REAL openers — only the data layer (guild config reads) is stubbed.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.commands_ext import public_temp_voice as temp_voice_panel
from stoney_verify.commands_ext import public_vc_callouts as vc_panel
from stoney_verify.navigation_registry import CATEGORIES, features_for_category

GUILD_ID = 1514374173517152418


# ---------------------------------------------------------------------------
# Fakes (surface style: recorded response edits; opener style: AsyncMock)
# ---------------------------------------------------------------------------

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


def _surface_interaction(*, user_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        id=123456789,
        user=SimpleNamespace(id=user_id),
        guild=SimpleNamespace(id=GUILD_ID, name="The 420 Lobby", member_count=216),
        channel=SimpleNamespace(id=2),
        message=SimpleNamespace(id=3),
        type=discord.InteractionType.component,
        client=SimpleNamespace(guilds=[]),
        response=_Response(),
        followup=_Followup(),
    )


def _opener_interaction(guild) -> SimpleNamespace:
    state = {"done": False}

    async def _defer(**kwargs):
        state["done"] = True

    async def _send_message(**kwargs):
        state["done"] = True

    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=123456789),
        permissions=SimpleNamespace(manage_guild=True, administrator=False),
        response=SimpleNamespace(
            is_done=lambda: state["done"],
            defer=AsyncMock(side_effect=_defer),
            send_message=AsyncMock(side_effect=_send_message),
            send_modal=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


class _FakeGuild:
    def __init__(self) -> None:
        self.id = GUILD_ID
        self.name = "The 420 Lobby"
        self.voice_channels: list = []
        self.members: list = []

    def get_channel(self, channel_id):
        return None


def _button_by_id(view, custom_id: str):
    for item in view.children:
        if str(getattr(item, "custom_id", "") or "") == custom_id:
            return item
    raise AssertionError(f"button not found: {custom_id}")


def _button_by_label(view, label: str):
    for item in view.children:
        if str(getattr(item, "label", "") or "") == label:
            return item
    raise AssertionError(f"button not found: {label}")


async def _press_voice_on_home(home_view) -> surface.FeatureCategoryView:
    interaction = _surface_interaction()
    await _button_by_id(home_view, "dank:home:voice:v1").callback(interaction)
    assert interaction.response.done, "Voice press went unanswered"
    payload = interaction.response.edits[-1]
    view = payload["view"]
    assert isinstance(view, surface.FeatureCategoryView)
    assert view.category_key == "voice"
    assert "Voice & Accessibility" in payload["embed"].title
    return view


# ---------------------------------------------------------------------------
# 1. The Voice entry is on home, for both audiences, inside the cap
# ---------------------------------------------------------------------------

def test_home_has_a_voice_entry_for_members_and_staff() -> None:
    for home in (
        surface.CompactDankHomeView(7),
        surface.CompactDankHomeView(7, is_staff=True),
    ):
        button = _button_by_id(home, "dank:home:voice:v1")
        assert button.label == "Voice"
        assert len(home.children) <= 10


# ---------------------------------------------------------------------------
# 2. Real press chain: home -> Voice -> VC Callouts panel
# ---------------------------------------------------------------------------

def test_press_chain_home_voice_to_vc_callouts_panel() -> None:
    async def run() -> None:
        async def fake_get(guild_id):
            return {}

        home = surface.CompactDankHomeView(7, is_staff=True)
        category_view = await _press_voice_on_home(home)
        labels = [str(getattr(c, "label", "") or "") for c in category_view.children]
        assert "Temporary Voice Channels" in labels
        assert "VC Callouts" in labels

        guild = _FakeGuild()
        press = _opener_interaction(guild)
        with patch.object(vc_panel, "get_guild_config", new=fake_get), \
                patch.object(vc_panel, "upsert_guild_config", new=AsyncMock()), \
                patch.object(vc_panel, "get_modlog_channel_id", new=AsyncMock(return_value=0)):
            await _button_by_label(category_view, "VC Callouts").callback(press)
        sent = press.response.send_message.await_args.kwargs
        assert sent["embed"].title == "📣 VC Callouts"
        assert isinstance(sent["view"], vc_panel.VcCalloutsPanelView)

    asyncio.run(run())


def test_press_chain_home_voice_to_temp_voice_panel() -> None:
    async def run() -> None:
        async def fake_get(guild_id):
            return {}

        home = surface.CompactDankHomeView(7)
        category_view = await _press_voice_on_home(home)

        guild = _FakeGuild()
        press = _opener_interaction(guild)
        with patch.object(temp_voice_panel, "get_guild_config", new=fake_get):
            await _button_by_label(category_view, "Temporary Voice Channels").callback(press)
        sent = press.response.send_message.await_args.kwargs
        assert sent["embed"] is not None
        assert isinstance(sent["view"], temp_voice_panel.TempVoicePanelView)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Every category keeps a home entry point (the next category
#    cannot ship unreachable), and Roles survived the restructure
# ---------------------------------------------------------------------------

def test_every_category_is_listed_in_the_home_section_picker() -> None:
    choice_values = [str(choice.value) for choice in surface._section_choices()]
    assert choice_values == [category.key for category in CATEGORIES]


def test_every_category_view_renders_all_its_features() -> None:
    async def run() -> None:
        for category in CATEGORIES:
            interaction = _surface_interaction()
            await surface._open_category(interaction, category.key)
            assert interaction.response.done, category.key
            view = interaction.response.edits[-1]["view"]
            assert isinstance(view, surface.FeatureCategoryView)
            labels = [str(getattr(c, "label", "") or "") for c in view.children]
            for feature in features_for_category(category.key):
                assert feature.label in labels, (category.key, feature.key)

    asyncio.run(run())


def test_roles_profiles_still_reachable_via_its_section() -> None:
    async def run() -> None:
        interaction = _surface_interaction()
        await surface._open_category(interaction, "people")
        view = interaction.response.edits[-1]["view"]
        labels = [str(getattr(c, "label", "") or "") for c in view.children]
        assert "Roles & Profiles" in labels
        assert "roles_profiles" in surface._FEATURE_ROUTE_KEYS

    asyncio.run(run())
