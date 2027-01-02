from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import discord

from stoney_verify.command_surface_contract import (
    PUBLIC_GLOBAL_COMMAND_COUNT,
    PUBLIC_GLOBAL_COMMAND_NAMES,
)
from stoney_verify.commands_ext.public_role_center import RolesProfilesView
from stoney_verify.commands_ext.public_self_roles_group import (
    ProfileBuilderView,
    ProfilePanelView,
)
from stoney_verify.commands_ext import public_toke
from stoney_verify.commands_ext import public_community_pings as community_ui
from stoney_verify.commands_ext.public_community_pings import CommunityPingsManagerView
from stoney_verify.community_pings_service import (
    CAP_MOVIE_NIGHT_NOTIFY,
    CAP_TOKE_NOTIFY,
    CAP_TOKE_START,
    COMMUNITY_PINGS_KEY,
    CommunityPingGroup,
    CommunityPingOption,
    CommunityPingsConfig,
    movie_night_role_id,
    parse_community_pings,
    toke_role_ids,
)
from stoney_verify.profile_card_runtime import _compact_profile_tag_labels


ROOT = Path(__file__).resolve().parents[1]


def _labels(view: discord.ui.View) -> set[str]:
    return {
        str(getattr(item, "label", "") or "")
        for item in view.children
        if str(getattr(item, "label", "") or "")
    }


def test_public_surface_intentionally_exposes_toke() -> None:
    assert PUBLIC_GLOBAL_COMMAND_COUNT == 9
    assert PUBLIC_GLOBAL_COMMAND_NAMES == (
        "dank",
        "captions",
        "mod",
        "role",
        "ticket",
        "tickets",
        "toke",
        "verify",
        "View Dank Profile",
    )


def test_profile_surfaces_expose_community_and_pings() -> None:
    assert "Community Pings" in _labels(ProfilePanelView())
    assert "Community Pings" in _labels(
        ProfileBuilderView(author_id=1, ready=True, fixable=False, title="Profile Panel")
    )
    assert "My Community" in _labels(
        RolesProfilesView(
            1,
            staff=False,
            role_manager=False,
            setup_manager=False,
        )
    )


def test_configured_ids_fail_closed_on_bad_values() -> None:
    assert public_toke._configured_ids(
        {
            public_toke.STONER_ROLE_KEY: "123",
            public_toke.SESH_PING_ROLE_KEY: 456,
            public_toke.TOKE_CHANNEL_KEY: "789",
        }
    ) == (123, 456, 789)
    assert public_toke._configured_ids(
        {
            public_toke.STONER_ROLE_KEY: "not-an-id",
            public_toke.SESH_PING_ROLE_KEY: None,
            public_toke.TOKE_CHANNEL_KEY: False,
        }
    ) == (0, 0, 0)


def test_member_role_authority_uses_exact_role_id() -> None:
    member = SimpleNamespace(
        roles=[
            SimpleNamespace(id=111),
            SimpleNamespace(id=222),
        ]
    )
    assert public_toke._member_has_role_id(member, 222)
    assert not public_toke._member_has_role_id(member, 333)
    assert not public_toke._member_has_role_id(member, 0)


def test_member_message_cannot_smuggle_mass_mentions() -> None:
    clean = public_toke._clean_member_message(
        "  @everyone    pull up\n@here   "
    )
    assert clean == "@\u200beveryone pull up @\u200bhere"
    assert len(public_toke._clean_member_message("x" * 500)) == 180


def test_toke_media_url_validation_and_direct_detection() -> None:
    direct = "https://media.tenor.com/example/party.gif"
    assert public_toke._clean_media_url(f" <{direct}> ") == direct
    assert public_toke._is_direct_media_url(direct)
    assert public_toke._is_direct_media_url(
        "https://cdn.discordapp.com/attachments/1/2/reaction.webp?ex=123"
    )
    assert public_toke._is_direct_media_url(
        "https://media1.giphy.com/media/example/giphy.gif"
    )
    assert not public_toke._is_direct_media_url(
        "https://tenor.com/view/example-gif-123456"
    )

    for invalid in ("not-a-url", "ftp://example.com/file.gif", "https://example.com/a b.gif"):
        try:
            public_toke._clean_media_url(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected invalid media URL: {invalid}")


def test_toke_upload_accepts_only_supported_image_media() -> None:
    assert public_toke._attachment_is_supported_media(
        SimpleNamespace(content_type="image/gif", filename="reaction.bin")
    )
    assert public_toke._attachment_is_supported_media(
        SimpleNamespace(content_type="application/octet-stream", filename="reaction.webp")
    )
    assert public_toke._attachment_is_supported_media(
        SimpleNamespace(content_type="", filename="photo.JPG")
    )
    assert not public_toke._attachment_is_supported_media(
        SimpleNamespace(content_type="video/mp4", filename="clip.mp4")
    )
    assert not public_toke._attachment_is_supported_media(
        SimpleNamespace(content_type="image/svg+xml", filename="vector.svg")
    )


def test_toke_media_send_path_keeps_one_canonical_post() -> None:
    source = Path(public_toke.__file__).read_text(encoding="utf-8")

    assert "upload: Optional[discord.Attachment] = None" in source
    # The public slash URL option is retired; GIF URLs still work through the
    # existing normal message composer and the canonical media resolver.
    assert 'media="Optional image/GIF URL' not in source
    # Owner order 2027-01-01: the one-step Start Sesh modal brings back a
    # media-link field next to an optional upload, so the canonical impl
    # again rejects link+upload together. The slash surface itself still
    # has no media option (asserted above).
    assert "Choose either a media URL or an upload, not both." in source
    assert "media_url_from_message(media_message, allow_public_page=True)" in source
    # Editing an attachment:// embed causes some Discord clients to show
    # the same attachment above and inside the interactive Toke card.
    assert 'embed.set_image(url=f"attachment://{upload_file.filename}")' not in source
    assert "clean_media = await _resolve_toke_media_url(clean_media)" in source
    assert "embed.set_image(url=clean_media)" in source
    assert "Open shared GIF or image" not in source
    assert 'content += f"\\n{clean_media}"' not in source
    assert '"file": upload_file' in source
    assert 'TokeMediaLayout(guild, pending_card, intro=intro)' in source
    assert "await channel.send(**payload)" in source
    assert "await toke_sessions.save_new(" in source
    assert "public_tcp_connector" in source  # Provider page inspection is DNS-restricted.


def test_toke_allowed_mentions_only_serializes_selected_role() -> None:
    role = discord.Object(id=123456789012345678)
    payload = public_toke._toke_allowed_mentions(role).to_dict()

    assert payload.get("roles") == [123456789012345678]
    assert "everyone" not in payload.get("parse", [])
    assert "users" not in payload.get("parse", [])
    assert payload.get("replied_user") is not True


def test_ping_readiness_accepts_mentionable_role_or_bot_permission() -> None:
    mentionable = SimpleNamespace(mentionable=True)
    locked = SimpleNamespace(mentionable=False)

    assert public_toke._ping_permission_ready(
        mentionable,
        discord.Permissions.none(),
    )

    can_mass_mention = discord.Permissions.none()
    can_mass_mention.update(mention_everyone=True)
    assert public_toke._ping_permission_ready(locked, can_mass_mention)
    assert not public_toke._ping_permission_ready(
        locked,
        discord.Permissions.none(),
    )


def test_cooldowns_have_member_and_guild_boundaries() -> None:
    public_toke._TOKE_USER_LAST.clear()
    public_toke._TOKE_GUILD_LAST.clear()

    now = 10_000.0
    public_toke._TOKE_USER_LAST[(50, 10)] = now - 60
    public_toke._TOKE_GUILD_LAST[50] = now - 60

    remaining, label = public_toke._cooldown_remaining(
        now=now,
        guild_id=50,
        user_id=10,
    )
    assert 13 * 60 <= remaining <= 15 * 60
    assert label == "your /toke cooldown"

    remaining, label = public_toke._cooldown_remaining(
        now=now,
        guild_id=50,
        user_id=20,
    )
    assert 3 * 60 <= remaining <= 5 * 60
    assert label == "this server's /toke cooldown"

    remaining, label = public_toke._cooldown_remaining(
        now=now,
        guild_id=99,
        user_id=20,
    )
    assert remaining == 0
    assert label == ""

    public_toke._TOKE_USER_LAST.clear()
    public_toke._TOKE_GUILD_LAST.clear()


def test_stoner_is_profile_identity_but_sesh_subscription_is_not() -> None:
    stoner_id = 123456789012345678
    sesh_id = 223456789012345678

    stoner_member = SimpleNamespace(
        roles=[SimpleNamespace(id=stoner_id, name="Stoner")]
    )
    labels = _compact_profile_tag_labels(
        stoner_member,
        {
            public_toke.STONER_ROLE_KEY: str(stoner_id),
            public_toke.SESH_PING_ROLE_KEY: str(sesh_id),
        },
    )
    assert "Community: Stoner" in labels

    sesh_only_member = SimpleNamespace(
        roles=[SimpleNamespace(id=sesh_id, name="Sesh Pings")]
    )
    labels = _compact_profile_tag_labels(
        sesh_only_member,
        {
            public_toke.STONER_ROLE_KEY: str(stoner_id),
            public_toke.SESH_PING_ROLE_KEY: str(sesh_id),
        },
    )
    assert all("Sesh Pings" not in label for label in labels)


def test_generic_community_identity_is_not_duplicated_as_cosmetic_tag() -> None:
    community_id = 323456789012345678
    member = SimpleNamespace(
        roles=[SimpleNamespace(id=community_id, name="Gaming Crew")]
    )
    labels = _compact_profile_tag_labels(
        member,
        {
            COMMUNITY_PINGS_KEY: {
                "version": 2,
                "revision": 3,
                "groups": [{"key": "community", "label": "Community"}],
                "options": [
                    {
                        "key": "gaming-crew",
                        "role_id": str(community_id),
                        "label": "Gaming Crew",
                        "kind": "community",
                        "group_key": "community",
                    }
                ],
            },
            "profile_cosmetic_role_ids": [str(community_id)],
        },
    )
    assert "Community: Gaming Crew" in labels
    assert all(not label.startswith("Tags:") for label in labels)


def test_malformed_v2_does_not_restore_legacy_profile_identity() -> None:
    legacy_id = 423456789012345678
    member = SimpleNamespace(
        roles=[SimpleNamespace(id=legacy_id, name="Stoner")]
    )
    labels = _compact_profile_tag_labels(
        member,
        {
            COMMUNITY_PINGS_KEY: "corrupt",
            public_toke.STONER_ROLE_KEY: str(legacy_id),
        },
    )
    assert all("Community: Stoner" not in label for label in labels)


def test_toke_setup_uses_only_shared_resource_browser_for_channel_discovery() -> None:
    toke_source = Path(public_toke.__file__).read_text(encoding="utf-8")
    manager_source = (
        ROOT / "stoney_verify/commands_ext/public_community_pings.py"
    ).read_text(encoding="utf-8")

    assert "CommunityPingSetupView" not in toke_source
    assert "DankChannelSelect" not in toke_source
    assert "DankRoleSelect" not in toke_source
    assert "await open_community_ping_setup(interaction, replace_message=replace_message)" in toke_source

    start = manager_source.index(
        '@discord.ui.button(label="Toke Channel"'
    )
    end = manager_source.index(
        '@discord.ui.button(label="Clear Toke"',
        start,
    )
    block = manager_source[start:end]
    assert "DankGuildResourceBrowserView(" in block
    assert 'resource_kinds=("text",)' in block
    assert 'placeholder="Choose a text channel…"' in block
    assert "discord.ui.ChannelSelect" not in block


def test_generic_manager_exposes_add_edit_and_safe_remove_controls() -> None:
    sections = community_ui._PINGS_MANAGER_SECTIONS
    all_labels = set()
    for section, expected in sections.items():
        view = CommunityPingsManagerView(1, section=section)
        labels = _labels(view)
        assert set(expected) | {"Refresh", "Home", "Close"} <= labels
        assert len(view.children) <= 9
        all_labels.update(labels)
    assert {
        "Add Option", "Edit Option", "Add Group", "Edit Group", "Delete Group",
        "Member Preview", "Toke Starter", "Toke Notify", "Movie Night",
        "Toke Channel", "Toke Settings", "Clear Toke",
        "Refresh", "Home", "Close",
    } <= all_labels


def test_direct_toke_mapping_moves_one_capability_without_losing_the_other() -> None:
    model = CommunityPingsConfig(
        revision=4,
        groups=(
            CommunityPingGroup(
                key="community",
                label="Community",
            ),
        ),
        options=(
            CommunityPingOption(
                key="stoner",
                role_id=101,
                label="Stoner",
                group_key="community",
                capabilities=(CAP_TOKE_START,),
            ),
            CommunityPingOption(
                key="sesh-pings",
                role_id=202,
                label="Sesh Pings",
                kind="notification",
                group_key="community",
                capabilities=(CAP_TOKE_NOTIFY,),
            ),
        ),
    )

    moved_start = community_ui._assign_toke_capability(
        model,
        option_key="sesh-pings",
        capability=CAP_TOKE_START,
    )
    by_key = {item.key: item for item in moved_start.options}

    assert CAP_TOKE_START not in by_key["stoner"].capabilities
    assert CAP_TOKE_START in by_key["sesh-pings"].capabilities
    assert CAP_TOKE_NOTIFY in by_key["sesh-pings"].capabilities
    assert moved_start.revision > model.revision

    moved_notify = community_ui._assign_toke_capability(
        moved_start,
        option_key="stoner",
        capability=CAP_TOKE_NOTIFY,
    )
    by_key = {item.key: item for item in moved_notify.options}

    assert CAP_TOKE_NOTIFY in by_key["stoner"].capabilities
    assert CAP_TOKE_START in by_key["sesh-pings"].capabilities
    assert CAP_TOKE_NOTIFY not in by_key["sesh-pings"].capabilities


def test_direct_toke_mapping_survives_save_reload_round_trip() -> None:
    model = CommunityPingsConfig(
        revision=4,
        groups=(CommunityPingGroup(key="community", label="Community"),),
        options=(
            CommunityPingOption(
                key="stoner",
                role_id=101,
                label="Stoner",
                group_key="community",
            ),
        ),
        source="v2",
    )

    updated = community_ui._assign_toke_capability(
        model,
        option_key="stoner",
        capability=CAP_TOKE_START,
    )
    updated = community_ui._assign_toke_capability(
        updated,
        option_key="stoner",
        capability=CAP_TOKE_NOTIFY,
    )

    reloaded = parse_community_pings(
        {COMMUNITY_PINGS_KEY: updated.to_payload()}
    )

    assert reloaded.options[0].capabilities == (
        CAP_TOKE_START,
        CAP_TOKE_NOTIFY,
    )
    assert toke_role_ids(reloaded) == (101, 101)


def test_movie_night_mapping_survives_save_reload_and_preserves_toke() -> None:
    model = CommunityPingsConfig(
        revision=7,
        groups=(CommunityPingGroup(key="alerts", label="Alerts"),),
        options=(
            CommunityPingOption(
                key="movie-night",
                role_id=303,
                label="Movie Night",
                kind="notification",
                group_key="alerts",
                capabilities=(CAP_TOKE_NOTIFY,),
            ),
        ),
        source="v2",
    )

    updated = community_ui._assign_toke_capability(
        model,
        option_key="movie-night",
        capability=CAP_MOVIE_NIGHT_NOTIFY,
    )
    reloaded = parse_community_pings(
        {COMMUNITY_PINGS_KEY: updated.to_payload()}
    )

    assert movie_night_role_id(reloaded) == 303
    assert CAP_MOVIE_NIGHT_NOTIFY in reloaded.options[0].capabilities
    assert CAP_TOKE_NOTIFY in reloaded.options[0].capabilities


def test_movie_night_manager_mapping_is_notification_only_and_capability_driven() -> None:
    source = (
        ROOT / "stoney_verify/commands_ext/public_community_pings.py"
    ).read_text(encoding="utf-8")

    assert 'label="Movie Night"' in source
    assert "CAP_MOVIE_NIGHT_NOTIFY" in source
    assert 'required_kind="notification"' in source
    assert "movie_night_role_id(model)" in source
    assert "Movie Night uses the capability mapping, not the role name." in source


def test_toke_manager_has_direct_mapping_instructions() -> None:
    source = (
        ROOT / "stoney_verify/commands_ext/public_community_pings.py"
    ).read_text(encoding="utf-8")

    assert 'label="Toke Starter"' in source
    assert 'label="Toke Notify"' in source
    assert "Use **Toke Starter**, **Toke Notify**, and **Toke Channel** below." in source
    assert "_open_toke_capability_picker" in source
    assert "_assign_toke_capability" in source


def test_member_picker_rejects_stale_configuration_before_mutation() -> None:
    source = (ROOT / "stoney_verify/commands_ext/public_community_pings.py").read_text(encoding="utf-8")
    start = source.index("async def _handle_member_pick")
    end = source.index("async def open_community_ping_setup", start)
    block = source[start:end]

    assert "expected_model: Optional[CommunityPingsConfig]" in block
    assert "model != expected_model" in block
    assert "Community & Pings changed since this panel opened" in block
    assert "community_member_lock(guild.id, member.id)" in block

    member_open_start = source.index("async def open_member_community_pings")
    member_block = source[member_open_start:]
    assert "expected_model=model" in member_block
    assert "on_pick=apply_selection" in member_block


def test_cheers_card_shows_interested_joining_and_vc_actions() -> None:
    view = public_toke.TokeCheersView(starter_id=123, stoner_role_id=456)
    assert {"Cheers", "I'm Joining", "Withdraw", "Who's Coming?", "Remind Me", "Refresh", "Manage", "End Sesh"} <= _labels(view)
    assert view.timeout is None
    assert len(view.children) == 8
