from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import discord

from stoney_verify.commands_ext.public_cleanup_command_center import (
    CleanupCenterView,
    UserPurgeView,
)
from stoney_verify.commands_ext.public_command_surface_v2 import (
    CardAssetView,
    CompactDankHomeView,
    FeatureCategoryView,
)
from stoney_verify.navigation_registry import CATEGORIES, features_for_category
from stoney_verify.commands_ext.public_lifecycle_menu_compat import (
    build_compact_welcome_setup_view,
)
from stoney_verify.commands_ext.public_mod_command_center import ModerationCenterView
from stoney_verify.commands_ext.public_ticket_command_center import (
    TicketActionCenterView,
    TicketCategoryToolsView,
    TicketIntakeToolsView,
    TicketOperationsView,
    TicketNotificationSettingsView,
)
from stoney_verify.commands_ext.public_verify_command_center import (
    VerifyCenterView,
    VerifyMemberActionView,
    VerifyRoleMappingView,
)

ROOT = Path(__file__).resolve().parents[1]


def _labels(view: discord.ui.View) -> set[str]:
    return {
        str(getattr(item, "label", "") or "")
        for item in view.children
        if str(getattr(item, "label", "") or "")
    }


def _select_values(view: discord.ui.View, custom_id: str) -> set[str]:
    for item in view.children:
        if isinstance(item, discord.ui.Select) and str(getattr(item, "custom_id", "")) == custom_id:
            return {str(option.value) for option in item.options}
    raise AssertionError(f"select not found: {custom_id}")


def test_home_uses_categories_without_hiding_feature_destinations() -> None:
    view = CompactDankHomeView(1)
    labels = _labels(view)
    assert {"Tickets", "Verify", "Setup", "Check", "Help", "Voice", "All Features", "Close"} <= labels

    # Slice 3: the section catalogue lives behind All Features.
    from stoney_verify.commands_ext.public_command_surface_v2 import FeatureDirectoryView

    directory = FeatureDirectoryView(1)
    section_opener = next(
        item
        for item in directory.children
        if str(getattr(item, "custom_id", "")) == "dank:home:sections:open:v1"
    )
    section_picker = section_opener._build(SimpleNamespace(user=SimpleNamespace(id=1)))
    section_select = section_picker.children[0]
    assert str(getattr(section_select, "custom_id", "")) == "dank:home:sections:v1"
    assert [str(option.label) for option in section_select.options] == [
        category.label for category in CATEGORIES
    ]

    feature_labels = {
        feature.label
        for category in CATEGORIES
        for feature in features_for_category(category.key)
    }
    home_feature_overlap = feature_labels & labels
    # Slice 3: home's centre buttons are the everyday destinations
    # themselves, so Tickets joins Help as an intended overlap; every
    # other feature still lives behind All Features / its category.
    assert home_feature_overlap == {"Help", "Tickets"}

    surfaced = {
        label
        for category in CATEGORIES
        for label in _labels(FeatureCategoryView(1, category.key))
    }
    assert feature_labels <= surfaced


def _picker_values(view: discord.ui.View, opener_custom_id: str) -> set[str]:
    opener = next(
        item
        for item in view.children
        if str(getattr(item, "custom_id", "")) == opener_custom_id
    )
    picker = opener._build(SimpleNamespace(user=SimpleNamespace(id=1)))
    return {str(choice.value) for choice in picker.choices}


def test_current_ticket_center_preserves_complete_action_menu() -> None:
    actions = _picker_values(TicketActionCenterView(1), "dank:ticket:center:action:open:v1")
    assert len(actions) == 16
    assert {"info", "claim", "unclaim", "transfer", "priority", "close", "reopen", "transcript"} <= actions
    assert {"add", "remove", "rename", "lock", "unlock", "owner", "access", "delete"} <= actions



def test_ticket_operations_preserve_queue_lookup_and_setup_families() -> None:
    queues = _labels(TicketOperationsView(1, section="queues"))
    setup = _labels(TicketOperationsView(1, section="setup"))
    assert {"Active", "Unassigned", "Mine", "Recent Closed", "Overdue", "Find Ticket"} <= queues
    assert {"This Ticket", "Public Panel", "Intake & Routing", "Categories", "Staff Alerts"} <= setup
    assert "Public Panel" not in queues
    assert "Active" not in setup
    for section in ("queues", "setup"):
        assert _picker_values(
            TicketOperationsView(1, section=section),
            "dank:tickets:operations:section:open:v1",
        ) == {"queues", "setup"}
    assert _picker_values(TicketIntakeToolsView(1), "dank:tickets:intake:action:open:v1") == {
        "categories", "status", "match", "preview", "post-actions"
    }
    assert _picker_values(TicketCategoryToolsView(1), "dank:tickets:categories:action:open:v1") == {
        "sync", "create", "edit", "delete", "set-default", "reorder", "keywords"
    }

def test_ticket_staff_alerts_fit_mobile_discord_component_rows() -> None:
    # Discord selects consume the entire row. Construct the real views so
    # width overflows fail before deployment, rather than relying on text checks.
    operations = TicketOperationsView(1)
    history = next(
        item for item in operations.children
        if isinstance(item, discord.ui.UserSelect)
    )
    setup = TicketOperationsView(1, section="setup")
    alerts_button = next(
        item for item in setup.children
        if getattr(item, "label", None) == "Staff Alerts"
    )
    # The section picker opener owns row 0; the history UserSelect owns
    # row 1. Queue buttons start on row 2, while setup buttons use rows 1-2.
    assert history.row == 1
    assert alerts_button.row == 2
    assert "Staff Alerts" not in _labels(operations)
    section_opener_id = "dank:tickets:operations:section:open:v1"
    assert all(
        item.row in (2, 3)
        for item in operations.children
        if isinstance(item, discord.ui.Button)
        and getattr(item, "custom_id", "") != section_opener_id
    )
    assert all(
        item.row in (1, 2)
        for item in setup.children
        if isinstance(item, discord.ui.Button)
        and getattr(item, "custom_id", "") != section_opener_id
    )

    settings = TicketNotificationSettingsView(1, [("support", "Support")])
    assert len(settings.children) == 9
    assert "Use This Channel" in _labels(settings)
    for item in settings.children:
        if isinstance(item, (discord.ui.Select, discord.ui.RoleSelect, discord.ui.ChannelSelect)):
            assert item.row in (0, 1, 2)
        elif getattr(item, "custom_id", None) in (
            "dank:tickets:notifications:category:open:v1",
            "dank:tickets:notifications:channel:open:v1",
        ):
            # Picker opener buttons own rows 0 and 1 (they replaced the
            # full-width category/channel selects).
            assert item.row in (0, 1)
        elif getattr(item, "label", None) == "Use This Channel":
            # Row 3 already contains five staff-alert actions. Discord
            # cannot add a sixth button, so the shortcut uses row 4.
            assert item.row == 4
        else:
            assert item.row == 3


def test_verification_center_preserves_member_server_and_role_mapping_paths() -> None:
    assert {
        "Repair Roles",
        "Refresh Panel",
        "Role Mapping",
        "Verify Setup",
    } <= _labels(VerifyCenterView(1))
    assert len(_labels(VerifyMemberActionView(1, 2))) >= 8
    assert {
        "Pending List",
        "Verified",
        "Member/Resident",
        "Staff / Support",
        "VC Staff",
        "Back",
    } <= _labels(VerifyRoleMappingView(1))


def test_moderation_center_preserves_cleanup_and_recovery_paths() -> None:
    assert {
        "Member Center",
        "Cleanup Tools",
        "Ban/Unban ID",
        "Gateway Intents",
        "Dank Shield Home",
    } <= _labels(ModerationCenterView(1))

    assert {
        "Cleanup Status",
        "Run Cleanup",
        "Channel Purge",
        "Purge by User",
        "Blocked Invites",
        "Report DM Spam",
        "Mod Center",
    } <= _labels(CleanupCenterView(1))


def test_user_purge_remains_picker_plus_preview_first_flow() -> None:
    view = UserPurgeView(1)
    assert any(isinstance(item, discord.ui.UserSelect) for item in view.children)
    assert any(isinstance(item, discord.ui.ChannelSelect) for item in view.children)
    assert "Preview Options" in _labels(view)
    cleanup_source = (ROOT / "stoney_verify/commands_ext/public_cleanup_command_center.py").read_text(encoding="utf-8")
    assert "dry_run=True" in cleanup_source
    assert "CleanupUserPurgeConfirmView" in (
        ROOT / "stoney_verify/commands_ext/public_cleanup_group.py"
    ).read_text(encoding="utf-8")


def test_asset_center_routes_three_upload_types_and_keeps_clear_font_action() -> None:
    assert {"Welcome Studio", "Clear Font", "Control Center"} <= _labels(CardAssetView(1))
    source = (ROOT / "stoney_verify/commands_ext/public_command_surface_v2.py").read_text(encoding="utf-8")
    for value in ("join_background", "exit_background", "custom_font"):
        assert value in source
    assert "welcome_card_font_clear(interaction)" in source


def test_lifecycle_refresh_keeps_compact_upload_navigation() -> None:
    view = build_compact_welcome_setup_view(owner_id=1, config={})
    custom_ids = {
        str(getattr(item, "custom_id", "") or "")
        for item in view.children
    }
    assert "dank:lifecycle:compact_assets:v1" in custom_ids
    assert "dank:lifecycle:compact_refresh:v1" in custom_ids
    assert "Uploads/Advanced" in _labels(view)
    assert "Refresh" in _labels(view)


def test_final_compaction_occurs_after_exit_compatibility_registration() -> None:
    commands_source = (ROOT / "stoney_verify/commands.py").read_text(encoding="utf-8")
    exit_source = (ROOT / "stoney_verify/commands_ext/public_exit_compact_surface.py").read_text(encoding="utf-8")
    profile_source = (ROOT / "stoney_verify/commands_ext/__init__.py").read_text(encoding="utf-8")
    assert "register_compact_exit_card_commands(bot, bot.tree)" in commands_source
    assert "compact_surface._INSTALLED = False" in exit_source
    assert "compact_surface.install_compact_public_surface_v2(bot, tree)" in exit_source
    assert "install_lifecycle_menu_compat()" in exit_source
    assert "install_cleanup_menu_compat()" in exit_source
    for module in (
        "public_cleanup_group",
        "public_mod_group",
        "public_ticket_group_clean",
        "public_ticket_delete",
        "public_tickets_group",
        "public_ticket_intake_group",
        "public_ticket_category_group",
        "public_ticket_panel_clean",
        "public_verify_basic_panel",
        "public_verify_group",
    ):
        assert f'"{module}"' in profile_source
