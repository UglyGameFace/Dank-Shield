from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BROWSER = ROOT / "stoney_verify" / "commands_ext" / "public_member_role_browser.py"
CENTER_UI = ROOT / "stoney_verify" / "commands_ext" / "member_command_center.py"
COMMAND_HUB = ROOT / "stoney_verify" / "commands_ext" / "public_command_hub.py"
COMMON = ROOT / "stoney_verify" / "commands_ext" / "member_role_browser_common.py"
REVIEW_PANEL = ROOT / "stoney_verify" / "commands_ext" / "member_role_browser_review.py"
ACTIONS = ROOT / "stoney_verify" / "commands_ext" / "member_role_browser_actions.py"
BULK = ROOT / "stoney_verify" / "commands_ext" / "member_role_browser_bulk.py"
ROSTER = ROOT / "stoney_verify" / "commands_ext" / "member_role_browser_roster.py"
REVIEW = ROOT / "stoney_verify" / "commands_ext" / "public_member_review_feedback.py"
CENTER = ROOT / "stoney_verify" / "members_cleanup_center_services.py"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_sources_parse() -> None:
    for path in (
        BROWSER,
        CENTER_UI,
        COMMAND_HUB,
        COMMON,
        REVIEW_PANEL,
        ACTIONS,
        BULK,
        ROSTER,
        REVIEW,
        CENTER,
    ):
        ast.parse(_source(path))


def test_one_members_command_replaces_visible_subcommand_group() -> None:
    source = _source(BROWSER)
    review = _source(REVIEW)
    assert "from .public_setup_group import dank_group" in source
    assert 'dank_group.get_command("members")' in source
    assert "isinstance(existing, app_commands.Group)" in source
    assert 'dank_group.remove_command("members")' in source
    assert '@dank_group.command(\n            name="members"' in source
    assert "open_member_command_center" in source
    assert 'name="browse"' not in source
    assert "register_public_member_role_browser_commands(bot, tree)" in review


def test_members_entry_survives_final_dank_compaction() -> None:
    hub = _source(COMMAND_HUB)
    assert 'for name in ("setup", "status", "diagnostics", "members")' in hub
    # The retired hub home view no longer exists; the live home reaches the
    # members owner through the members_moderation route checked below.
    assert "class DankHomeView" not in hub
    assert "from .public_members_group import members_scan" not in hub
    # /dank members is now a hidden legacy alias. Help must not advertise it,
    # but both /mod and Home → Members & Moderation must still reach its owner.
    surface = _source(ROOT / "stoney_verify" / "commands_ext" / "public_command_surface_v2.py")
    registry = _source(ROOT / "stoney_verify" / "navigation_registry.py")
    contract = _source(ROOT / "stoney_verify" / "command_surface_contract.py")
    assert 'if key == "members_moderation":' in surface
    assert "from .public_mod_command_center import open_mod_command_center" in surface
    assert '"members_moderation",' in registry
    assert '"mod",' in contract
    assert '"members",' in contract
    assert '`/dank members` — complete member command center' not in hub


def test_member_center_has_button_driven_categories() -> None:
    source = _source(CENTER_UI)
    assert "class MemberCommandCenterView(OwnedView)" in source
    assert 'label="Live Members"' in source
    assert 'label="Activity & Cleanup"' in source
    assert 'label="Intelligence"' in source
    assert 'label="Operations & Safety"' in source
    assert "class LiveMembersMenuView" in source
    assert "class ActivityCleanupMenuView" in source
    assert "class IntelligenceMenuView" in source
    assert "class OperationsSafetyMenuView" in source


def test_browser_has_role_picker_pagination_search_and_sort() -> None:
    source = _source(ROSTER) + "\n" + _source(CENTER_UI)
    assert "class CenterRoleSelect(DankRoleSelect)" in source
    assert "_BROWSER_PAGE_SIZE = 20" in source
    assert "dank_members_browser:member" in source  # roster picker opener (house picker)
    assert "dank_members_browser:sort" in source  # sort picker opener (house picker)
    assert "dank_members_browser:filter" in source  # filter picker opener (house picker)
    assert "class CenterQuickRoleButton(discord.ui.Button)" in source
    assert "class DirectMemberSelect(DankUserSelect)" in source
    assert "class MemberSearchModal" in source
    assert 'label="Previous"' in source
    assert 'label="Next"' in source
    assert 'label="Refresh"' in source
    assert 'label="Command Center"' in source


def test_internal_member_tools_are_reused_behind_ui() -> None:
    source = _source(CENTER_UI)
    assert "async def _invoke_command" in source
    assert "from .public_members_group import _run_activity_scan" in source
    assert "from .public_members_group import members_locked" in source
    assert "from .public_members_group import members_notices" in source
    assert "from .public_members_group import members_coverage" in source
    assert "from .public_members_cleanup_group import members_cleanup_user" in source
    assert "from .public_members_cleanup_group import members_cleanup_queue" in source
    assert "from .public_members_cleanup_group import members_purge_all" in source
    assert "from .public_members_cleanup_group import members_cleanup_settings" in source
    # History used to import a callback defined inside a registration closure.
    # That callback is not a module export and crashed these buttons in runtime.
    # Current and departed users now share a direct, staff-scoped DB reader.
    assert "async def _show_stored_member_history" in source
    assert "get_member_context_snapshot(" in source
    assert "from stoney_verify.member_review_feedback import get_member_review_history" in source
    assert "self.member_id, presence=status, view=self" in source
    assert "HistoricalIntelligenceTargetView(int(interaction.user.id), target_id)" in source
    assert "from .public_member_review_feedback import review_history" not in source
    assert "open_review_panel" in source


def test_browser_modules_are_wired_without_private_cross_module_calls() -> None:
    common = _source(COMMON)
    roster = _source(ROSTER)
    bulk = _source(BULK)
    assert "async def ensure_member_cache" in common
    assert "ensure_member_cache(interaction.guild)" in roster
    assert "from .member_role_browser_bulk import BulkSelectView" in roster
    assert "MemberActionView, member_detail_embed_with_context" in roster
    assert "self.browser.render_embed()" in bulk
    assert "_role_browser_embed" not in bulk


def test_member_actions_are_guarded_and_confirmed() -> None:
    source = _source(COMMON) + "\n" + _source(ACTIONS)
    assert "def action_blockers(" in source
    assert "def role_action_blockers(" in source
    assert "target.top_role >= actor.top_role" in source
    assert "target.top_role >= me.top_role" in source
    assert "async def load_protected_role_ids" in source
    assert (
        "Configured staff/control roles require the server owner or an Administrator."
        in source
    )
    assert "class MemberDestructiveActionModal" in source
    assert "Confirmation did not match" in source
    assert "class MemberTimeoutModal" in source
    assert "record_member_action" in source
    assert source.count("if not await require_review(interaction):") >= 3


def test_verify_reuses_owned_basic_verification_service_without_bypassing_protected_modes() -> None:
    source = _source(COMMON) + "\n" + _source(ACTIONS)
    assert "stoney_verify.verification_new.basic_verify" in source
    assert "apply_basic_verification" in source
    assert "stoney_verify.setup_engine.verification_modes" in source
    assert "effective_verification_mode" in source
    assert 'if mode != "basic_button":' in source
    assert "protected ID/ticket verification flow" in source
    assert "unverified_role not in target.roles" in source
    assert "ok, message = await apply_basic_verification(target)" in source


def test_member_panel_has_undo_actions_matching_bulk_semantics() -> None:
    source = _source(ACTIONS)
    common = _source(COMMON)
    # Both undo actions live on the single-member panel's action row.
    assert 'label="Remove Timeout"' in source
    assert 'label="Unban"' in source
    # Remove Timeout reuses the bulk action name and its guard machinery.
    assert 'action_blockers(\n            interaction.guild,\n            interaction.user,\n            target,\n            "clear_timeout",' in source
    assert 'action="clear_timeout"' in source
    assert "await target.timeout(None, reason=audit_reason)" in source
    assert '"clear_timeout"' in common  # permission mapping (Moderate Members)
    # Unban works from the stored user ID only — never via _fresh_target,
    # because a banned user is no longer a member.
    unban_start = source.index("async def unban(")
    unban_block = source[unban_start:source.index("label=\"Add Role\"", unban_start)]
    assert "_fresh_target" not in unban_block
    assert "guild.fetch_ban(" in unban_block
    assert "guild.unban(" in unban_block
    assert "unban_blockers(" in unban_block
    assert 'action="unban"' in unban_block
    assert "not currently banned" in unban_block
    # The card now exceeds the mobile guardrail's unpartitioned button cap,
    # so it must stay split into Moderation / Roles sections rebuilt from
    # a cleared view (the partitioning pattern the guardrail recognizes).
    assert "def _show_section(" in source
    assert "self.clear_items()" in source
    assert 'label="Roles"' in source
    assert 'label="Moderation"' in source


def test_bulk_tools_include_confirmed_per_target_moderation() -> None:
    source = _source(BULK)
    bulk_start = source.index("class BulkActionView")
    bulk_end = source.index("class BulkVerifyModal")
    bulk = source[bulk_start:bulk_end]

    for label in (
        'label="Verify"',
        'label="Timeout"',
        'label="Clear Timeout"',
        'label="Kick"',
        'label="Ban"',
        'label="Send Reminder"',
        'label="Add Role"',
        'label="Remove Role"',
    ):
        assert label in bulk

    assert "def bulk_confirmation_phrase" in source
    assert "def _confirmation_matches" in source
    assert "class BulkDestructiveActionModal" in source
    assert "class BulkTimeoutModal" in source
    assert "class BulkClearTimeoutModal" in source
    assert "class BulkVerifyModal" in source
    assert "_fresh_member" in source
    assert "action_blockers(" in source
    assert "protected_role_ids = await load_protected_role_ids" in source
    assert "role_action_blockers(" in source
    assert "async with action_lock(" in source
    assert "operation_lock.locked()" in source
    assert "record_member_action" in source
    assert "await target.kick(" in source
    assert "await guild.ban(" in source
    assert "await target.timeout(" in source
    assert "apply_staff_basic_verification" in source
    assert 'action="bulk_dm"' in source
    assert "Every target was re-fetched" in source


def test_setup_center_links_to_role_browser_without_command_slot() -> None:
    source = _source(CENTER)
    browser = _source(BROWSER)
    assert 'label="Browse by Role"' in source
    assert "public_member_role_browser as browser" in source
    assert "await browser._open_member_browser(interaction)" in source
    assert "without exposing another slash subcommand" in browser


def test_review_feedback_safety_contract_remains_non_enforcing() -> None:
    source = _source(REVIEW)
    start = source.index('if "review" not in existing:')
    end = source.index('if "history" not in existing:', start)
    block = source[start:end]
    assert "build_member_review_view" in block
    assert "_build_member_context_fields" in block
    assert "previous_feedback" in block
    assert "source_key" in block
    for forbidden in (
        ".ban(",
        ".kick(",
        ".timeout(",
        ".add_roles(",
        ".remove_roles(",
    ):
        assert forbidden not in source


def test_component_rows_stay_inside_discord_limits() -> None:
    source = "\n".join(
        _source(path)
        for path in (CENTER_UI, ROSTER, BULK, ACTIONS)
    )
    tree = ast.parse(source)
    rows: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.keyword)
            and node.arg == "row"
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, int)
        ):
            rows.append(node.value.value)
    assert rows
    assert min(rows) >= 0
    assert max(rows) <= 4
