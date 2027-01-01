"""Profile Signature Level/XP field (owner order, 2026-12-31).

The signature gains a real level field: a dedicated renderer element fed
from leveling_service, gated by a member preference (show_level, default
on) and the server allowed-fields list, with level/XP in the render cache
key so a level-up never serves the stale pre-level image.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import discord
from PIL import Image, ImageChops

import stoney_verify.profile_card_runtime as runtime
import stoney_verify.profile_signature_live_renderer as live_renderer
from stoney_verify.profile_card_service import (
    DEFAULT_PROFILE_PREFERENCES,
    PROFILE_FIELDS,
    normalize_preferences,
    normalize_server_allowed_fields,
)

STYLE = {
    "theme": "default",
    "font": "clean",
    "color_mode": "theme",
    "background_mode": "theme",
    "layout": "classic",
    "avatar_frame": "glow",
}


def _render(**kwargs) -> bytes:
    return live_renderer.render_profile_signature(
        avatar_bytes=b"",
        display_name="UgLy",
        server_name="The 420 Lobby",
        style=STYLE,
        **kwargs,
    )


def _diff_bbox(a: bytes, b: bytes) -> tuple[int, int, int, int] | None:
    with Image.open(BytesIO(a)) as first, Image.open(BytesIO(b)) as second:
        diff = ImageChops.difference(first.convert("RGB"), second.convert("RGB"))
        return diff.getbbox()


def test_service_registers_level_field_with_default_on_preference():
    assert "level" in PROFILE_FIELDS
    assert DEFAULT_PROFILE_PREFERENCES["show_level"] is True
    # Server roles keep their deliberate default-off contrast.
    assert DEFAULT_PROFILE_PREFERENCES["show_server_roles"] is False
    assert normalize_preferences({})["show_level"] is True
    assert normalize_preferences({"show_level": False})["show_level"] is False
    # Stored server lists stay authoritative; the default set gains level.
    assert "level" in normalize_server_allowed_fields(None)
    assert "level" not in normalize_server_allowed_fields(["server_roles"])


def test_renderer_draws_level_element_in_its_own_band():
    plain = _render(date_labels=["Joined Jun 2026", "Discord since Oct 2019"])
    with_level = _render(
        date_labels=["Joined Jun 2026", "Discord since Oct 2019"],
        level=12,
        total_xp=3450,
    )
    assert plain != with_level
    bbox = _diff_bbox(plain, with_level)
    assert bbox is not None
    # The difference is confined to the level band between the dates line
    # (y=151) and the pills row (y>=202): nothing else on the card moved.
    assert bbox[1] >= 165 and bbox[3] <= 202
    assert bbox[0] >= 270  # content column, right of the avatar


def test_renderer_omits_level_cleanly_when_not_fed():
    baseline = _render()
    assert _render(level=None, total_xp=None) == baseline
    # XP without a level is not a state the feed can produce; the element
    # is keyed on the level value alone.
    assert _render(total_xp=500) == baseline


def test_renderer_level_coexists_at_full_caps():
    entries = [
        {"platform": key, "username": f"user{i}", "url": "", "shared": True, "mode": "username"}
        for i, key in enumerate(("steam", "xbox", "playstation", "twitch", "youtube"))
    ]
    tags = [
        "Pronouns: He/Him",
        "Identity: Gamer",
        "Interests: gaming / music / movies",
        "Community: Dank",
    ]
    full = dict(
        server_role_labels=["Server Owner", "Admin", "Moderator"],
        profile_tag_labels=tags,
        date_labels=["Joined Jun 2026", "Discord since Oct 2019"],
        platform_entries=entries,
    )
    without_level = _render(**full)
    with_level = _render(level=27, total_xp=35100, **full)
    with Image.open(BytesIO(with_level)) as image:
        assert image.size == (1400, 300)
    assert with_level != without_level
    bbox = _diff_bbox(without_level, with_level)
    assert bbox is not None
    assert bbox[1] >= 165 and bbox[3] <= 202


class _Member:
    def __init__(self) -> None:
        self.id = 42
        self.guild = SimpleNamespace(id=7, name="The 420 Lobby")
        self.display_name = "UgLy"
        self.name = "UgLy"
        self.roles: list = []
        self.joined_at = datetime.now(timezone.utc)
        self.created_at = datetime.now(timezone.utc)
        self.display_avatar = SimpleNamespace(url="https://cdn.example/avatar.png")
        self.color = discord.Color.blurple()


def _install_runtime(monkeypatch, *, preferences, stats):
    captured: list[dict] = []
    stats_calls: list[tuple[int, int]] = []

    async def settings(_guild_id: int, _user_id: int):
        return {"preferences": dict(preferences), "platforms": {}}

    async def config(_guild_id: int):
        return {}

    async def fake_stats(guild_id: int, user_id: int):
        stats_calls.append((guild_id, user_id))
        return stats() if callable(stats) else stats

    async def image_renderer(_member, **kwargs):
        captured.append(kwargs)
        return b"image-%d" % len(captured)

    monkeypatch.setattr(runtime, "get_effective_profile_settings", settings)
    monkeypatch.setattr(runtime, "get_guild_config", config)
    monkeypatch.setattr(runtime, "_member_level_stats", fake_stats)
    monkeypatch.setattr(runtime, "render_member_profile_signature", image_renderer)
    runtime._SIGNATURE_CACHE.clear()
    return captured, stats_calls


_BASE_PREFS = {
    "live_cards_enabled": True,
    "show_server_roles": False,
    "show_profile_tags": False,
    "show_account_dates": False,
    "show_platforms": False,
    "show_level": True,
}


def test_runtime_feeds_level_when_allowed_and_preferred(monkeypatch):
    async def scenario() -> None:
        captured, stats_calls = _install_runtime(
            monkeypatch, preferences=_BASE_PREFS, stats=(12, 3450)
        )
        rendered = await runtime.render_live_profile_card(
            _Member(), {"level"}, trigger_message_id=1
        )
        assert rendered is not None
        assert stats_calls == [(7, 42)]
        assert captured[0]["level"] == 12
        assert captured[0]["total_xp"] == 3450

    asyncio.run(scenario())


def test_runtime_hides_level_when_preference_off(monkeypatch):
    async def scenario() -> None:
        prefs = {**_BASE_PREFS, "show_level": False}
        captured, stats_calls = _install_runtime(
            monkeypatch, preferences=prefs, stats=(12, 3450)
        )
        rendered = await runtime.render_live_profile_card(
            _Member(), {"level"}, trigger_message_id=2
        )
        assert rendered is not None
        # The leveling read is not even paid when the member hides the field.
        assert stats_calls == []
        assert captured[0]["level"] is None
        assert captured[0]["total_xp"] is None

    asyncio.run(scenario())


def test_runtime_hides_level_when_server_disallows(monkeypatch):
    async def scenario() -> None:
        captured, stats_calls = _install_runtime(
            monkeypatch, preferences=_BASE_PREFS, stats=(12, 3450)
        )
        rendered = await runtime.render_live_profile_card(
            _Member(), {"server_roles"}, trigger_message_id=3
        )
        assert rendered is not None
        assert stats_calls == []
        assert captured[0]["level"] is None

    asyncio.run(scenario())


def test_runtime_fresh_member_renders_without_level(monkeypatch):
    async def scenario() -> None:
        captured, _calls = _install_runtime(
            monkeypatch, preferences=_BASE_PREFS, stats=None
        )
        rendered = await runtime.render_live_profile_card(
            _Member(), {"level"}, trigger_message_id=4
        )
        assert rendered is not None
        assert captured[0]["level"] is None
        assert captured[0]["total_xp"] is None

    asyncio.run(scenario())


def test_runtime_cache_key_tracks_level_changes(monkeypatch):
    async def scenario() -> None:
        current = {"stats": (5, 500)}
        captured, _calls = _install_runtime(
            monkeypatch,
            preferences=_BASE_PREFS,
            stats=lambda: current["stats"],
        )
        member = _Member()
        first = await runtime.render_live_profile_card(member, {"level"}, trigger_message_id=5)
        second = await runtime.render_live_profile_card(member, {"level"}, trigger_message_id=6)
        assert first is not None and second is not None
        # Same level: the second render is a cache hit (renderer ran once).
        assert len(captured) == 1
        # Level up: the cache key changes, so the stale image is not served.
        current["stats"] = (6, 620)
        third = await runtime.render_live_profile_card(member, {"level"}, trigger_message_id=7)
        assert third is not None
        assert len(captured) == 2
        assert captured[1]["level"] == 6
        assert captured[1]["total_xp"] == 620

    asyncio.run(scenario())


class _FakeResponse:
    def __init__(self) -> None:
        self._done = False
        self.edited: dict | None = None

    def is_done(self) -> bool:
        return self._done

    async def defer(self, **_kwargs) -> None:
        self._done = True

    async def edit_message(self, **kwargs) -> None:
        self.edited = kwargs


class _FakeInteraction:
    def __init__(self, member, guild) -> None:
        self.user = member
        self.guild = guild
        self.client = SimpleNamespace()
        self.response = _FakeResponse()
        self.original_edits: list[dict] = []

    async def edit_original_response(self, **kwargs) -> None:
        self.original_edits.append(kwargs)


def test_privacy_panel_level_toggle_press_persists(monkeypatch):
    import stoney_verify.commands_ext.public_profile_cards as cards
    import stoney_verify.commands_ext.public_profile_cards_core as cards_core

    async def scenario() -> None:
        guild = SimpleNamespace(id=7, name="The 420 Lobby")
        member = object.__new__(discord.Member)
        member._user = SimpleNamespace(
            id=42,
            avatar=None,
            default_avatar=SimpleNamespace(url="https://cdn.example/avatar.png"),
            display_avatar=SimpleNamespace(url="https://cdn.example/avatar.png"),
        )
        member._avatar = None
        member.guild = guild

        store = {"preferences": {"show_level": True}, "settings": {}}
        writes: list[dict] = []

        async def fake_get_user(user_id: int, *, refresh: bool = False):
            return {"user_id": str(user_id), "preferences": dict(store["preferences"]), "platforms": {}}

        async def fake_upsert(user_id: int, updates):
            writes.append(dict(updates))
            store["preferences"].update(updates)
            return await fake_get_user(user_id, refresh=True)

        async def fake_payload(guild_id: int, user_id: int):
            from stoney_verify.profile_card_service import effective_preferences

            user_row = await fake_get_user(user_id, refresh=True)
            guild_row = {"settings": dict(store["settings"])}
            effective = {
                "preferences": effective_preferences(user_row.get("preferences"), guild_row.get("settings")),
                "platforms": {},
            }
            return user_row, guild_row, effective

        async def fake_invalidate(*_args, **_kwargs):
            return None

        monkeypatch.setattr(cards_core, "get_profile_user", fake_get_user)
        monkeypatch.setattr(cards_core, "upsert_profile_user_preferences", fake_upsert)
        monkeypatch.setattr(cards_core, "invalidate_member_live_cards", fake_invalidate)
        monkeypatch.setattr(cards, "_settings_payload", fake_payload)

        view = cards.ProfileSettingsView(
            author_id=42,
            guild_id=7,
            user_preferences={"show_level": True},
            guild_settings={},
        )
        toggle = next(
            child
            for child in view.children
            if getattr(child, "custom_id", "") == "dank:profilecard:v2:global:show_level"
        )
        assert toggle.label == "Hide Level & XP Everywhere"

        interaction = _FakeInteraction(member, guild)
        await toggle.callback(interaction)

        # The press deferred first, persisted the flip, and re-rendered the
        # panel in place with the toggle now offering to show the field.
        assert interaction.response.is_done()
        assert writes == [{"show_level": False}]
        assert store["preferences"]["show_level"] is False
        assert interaction.original_edits, "panel must re-render after the press"
        new_view = interaction.original_edits[-1]["view"]
        new_toggle = next(
            child
            for child in new_view.children
            if getattr(child, "custom_id", "") == "dank:profilecard:v2:global:show_level"
        )
        assert new_toggle.label == "Show Level & XP Everywhere"

    asyncio.run(scenario())


def test_setup_panel_offers_level_allowed_field_toggle():
    from stoney_verify.profile_card_setup_ui import ProfileCardSetupView

    view = ProfileCardSetupView(owner_id=42, config={})
    field_buttons = {
        getattr(child, "field_key", None): child
        for child in view.children
        if getattr(child, "field_key", None)
    }
    assert "level" in field_buttons
    assert field_buttons["level"].label == "Level & XP: Allowed"
