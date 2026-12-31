from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from stoney_verify.commands_ext import public_protection_center as protection
from stoney_verify.commands_ext import member_command_center, public_ticket_command_center
from stoney_verify.commands_ext import public_verify_command_center


def test_every_protection_action_remains_in_a_short_section():
    groups = protection._PROTECTION_SECTION_BUTTONS
    mapped = [item for actions in groups.values() for item in actions]
    assert len(mapped) == len(set(mapped))
    # 21 through the AntiNuke preset/panic additions; Slice 8 (2026-12-31)
    # added the 5-button Raid, Panic & Honeypot section; R3 (2026-12-31)
    # added the 2 join-gate controls to that same section.
    assert len(mapped) == 28
    assert {key for key, _, _ in protection._PROTECTION_SECTIONS} == set(groups)
    for section, labels in groups.items():
        view = protection.ProtectionCenterView(author_id=123, cfg={}, spam={}, section=section)
        child_ids = {str(getattr(item, "custom_id", "")) for item in view.children}
        assert child_ids == {
            "dank_protection:section:open:v1",
            "dank_protection:refresh",
            "dank_protection:close",
            *(f"dank_protection:{label}" for label in labels),
        }
        # AntiNuke gained the preset picker and Panic mode buttons:
        # 11 children there. Raid carries 7 section controls (Slice 8's
        # five plus R3's two join-gate controls) = 10 children; every
        # other section stays at 9 or fewer.
        assert len(view.children) <= (11 if section == "antinuke" else 10 if section == "raid" else 9)
        assert all(getattr(item, "row", 0) <= 4 for item in view.children)
        assert len(child_ids) == len(view.children)


def test_protection_home_and_sections_are_compact_and_keep_live_data(monkeypatch):
    monkeypatch.setattr(
        protection.anti_nuke_service,
        "antinuke_permission_health",
        lambda *_args, **_kwargs: [],
    )
    guild = SimpleNamespace(me=None)
    for section, _, _ in protection._PROTECTION_SECTIONS:
        embed = protection._protection_embed(
            guild, {}, {"enabled": False, "mode": "timeout"}, "loaded",
            section=section,
        )
        assert section != "overview" or not embed.fields
        # Raid carries a third field since R3: the join-gate status.
        assert len(embed.fields) <= (3 if section == "raid" else 2)
        assert len(embed.description or "") <= 600
        assert all(len(field.value) <= 1024 for field in embed.fields)
        assert "Protection" in embed.title
        assert "What buttons do" not in str(embed.to_dict())
        assert "Quick recommendation" not in str(embed.to_dict())
    overview = protection._protection_embed(guild, {}, {}, "loaded")
    assert "Automod" in overview.description
    assert "AntiNuke" in overview.description


def test_protection_section_picker_switches_without_mutating(monkeypatch):
    events = []

    async def allowed(_interaction):
        return True

    async def refresh(_interaction, *, section=None, **_kwargs):
        events.append(section)

    monkeypatch.setattr(protection, "_require_setup_permission", allowed)
    monkeypatch.setattr(protection, "_refresh_panel", refresh)
    picker = protection._ProtectionSectionPickerView(author_id=1, current="overview")
    asyncio.run(picker.handle_pick(SimpleNamespace(user=SimpleNamespace(id=1)), "antinuke"))
    assert events == ["antinuke"]


def test_degraded_section_disables_all_actions_except_retry_and_close():
    for section in protection._PROTECTION_SECTION_BUTTONS:
        view = protection.ProtectionCenterView(
            author_id=1, cfg={}, spam={}, section=section, degraded=True,
        )
        active = {
            str(getattr(item, "custom_id", ""))
            for item in view.children
            if not item.disabled
        }
        assert active == {"dank_protection:refresh", "dank_protection:close"}


def test_core_entry_screens_explain_next_action_not_repeat_commands():
    for build in (
        member_command_center._center_embed,
        public_verify_command_center._center_embed,
    ):
        embed = build()
        assert not embed.fields
        assert len(embed.description) <= 280
        assert "choose" in embed.description.lower()
    ticket = public_ticket_command_center._ticket_center_embed(None)
    assert len(ticket.fields) == 0
    assert len(ticket.description) <= 280


def test_no_laundry_list_on_reworked_core_screen_sources():
    root = Path(__file__).resolve().parents[1] / "stoney_verify" / "commands_ext"
    sources = (
        "public_protection_center.py",
        "member_command_center.py",
        "public_verify_command_center.py",
        "public_ticket_command_center.py",
        "public_design_studio_v2.py",
        "public_server_stats.py",
    )
    for name in sources:
        assert (root / name).is_file()
    protection_source = (root / sources[0]).read_text()
    assert "class _ProtectionSectionPickerView" in protection_source
    assert "self.clear_items()" in protection_source
    assert "self.add_item(_ProtectionSectionOpenButton(author_id=self.author_id, section=self.section))" in protection_source
    # Direct callbacks still belong to the original source, with stable IDs.
    assert 'custom_id="dank_protection:antinuke_restore_member"' in protection_source
    assert 'custom_id="dank_protection:import_pack"' in protection_source


def test_member_setup_every_admin_action_is_visible_in_exactly_one_section():
    from stoney_verify.commands_ext import public_member_setup as setup
    labels = [name for page in setup._MEMBER_SETUP_SECTIONS.values() for name in page]
    assert len(labels) == len(set(labels)) == 15
    for key, names in setup._MEMBER_SETUP_SECTIONS.items():
        view = setup.MemberSetupAdminView(123, section=key)
        buttons = [
            item.label for item in view.children
            if isinstance(item, __import__("discord").ui.Button)
        ]
        assert set(buttons) == set(names) | {"Refresh", "Close", "Switch Section"}
        assert len(view.children) <= 9
        assert all((getattr(item, "row", 0) or 0) < 5 for item in view.children)
    assert setup.MemberSetupAdminView(123).section == "roles"


def test_community_hub_every_home_control_is_kept_in_one_section():
    from stoney_verify.commands_ext import public_community_hub as hub
    keys = [name for values in hub._COMMUNITY_HOME_SECTIONS.values() for name in values]
    assert len(keys) == len(set(keys)) == 14
    for section, names in hub._COMMUNITY_HOME_SECTIONS.items():
        view = hub.CommunityHubView(123, section=section)
        buttons = [
            item.label for item in view.children
            if isinstance(item, __import__("discord").ui.Button)
        ]
        # Picker migration slice 8: the section select is a house picker
        # opened by the "Switch Area" button, which is kept on every section.
        assert set(buttons) == set(names) | {"Back to Home", "Close", "Switch Area"}
        assert len(view.children) <= 9
        embed = hub._hub_embed(section=section)
        assert len(embed.fields) == 0
        assert len(embed.description) < 380


def test_community_hub_settings_are_short_and_complete():
    from stoney_verify.commands_ext import public_community_hub as hub
    labels = [name for page in hub._HUB_SETTINGS_GROUPS.values() for name in page]
    assert len(labels) == len(set(labels)) == 15
    fake_bot = SimpleNamespace(intents=SimpleNamespace(presences=False))
    for section, names in hub._HUB_SETTINGS_GROUPS.items():
        view = hub.HubSettingsView(123, {}, section=section)
        buttons = [
            item.label for item in view.children
            if isinstance(item, __import__("discord").ui.Button)
        ]
        # Picker migration slice 8: section/mode selects are house
        # pickers opened by "Choose Settings Area" (every section) and
        # "Change Mode" (general section, as the mode select was).
        expected = set(names) | {"Staff Dashboard", "Choose Settings Area"}
        if section == "general":
            expected.add("Change Mode")
        assert set(buttons) == expected
        assert len(view.children) <= 9
        embed = hub._settings_embed({}, fake_bot, section=section)
        assert len(embed.fields) <= 2
        assert len(embed.description) < 220
        assert all(len(field.value) <= 1024 for field in embed.fields)


def test_community_pings_manager_keeps_every_control_without_wall_of_buttons():
    from stoney_verify.commands_ext import public_community_pings as pings
    labels = [name for page in pings._PINGS_MANAGER_SECTIONS.values() for name in page]
    assert len(labels) == len(set(labels)) == 12
    for section, names in pings._PINGS_MANAGER_SECTIONS.items():
        view = pings.CommunityPingsManagerView(123, section=section)
        buttons = [
            item.label for item in view.children
            if isinstance(item, __import__("discord").ui.Button)
        ]
        # Picker migration slice 8: the section select is a house picker
        # opened by the "Switch Section" button (same update slices 2/6/7
        # applied to the other section pickers in this file).
        assert set(buttons) == set(names) | {"Refresh", "Home", "Close", "Switch Section"}
        assert len(view.children) <= 9
        assert max((item.row or 0) for item in view.children) < 5


def test_all_section_selectors_are_read_only_navigation(monkeypatch):
    from stoney_verify.commands_ext import public_community_hub as hub
    from stoney_verify.commands_ext import public_member_setup as setup

    events = []

    async def allowed(*_args, **_kwargs):
        return True

    async def pending(_interaction):
        return None

    async def load_setup(*_args, **_kwargs):
        return {}

    async def replace(_interaction, **kwargs):
        events.append(kwargs["view"])

    monkeypatch.setattr(setup, "_staff_authorized", allowed)
    monkeypatch.setattr(setup, "_defer_panel_update", pending)
    monkeypatch.setattr(setup, "load_guild_setup_state", load_setup)
    selected_sections = []
    def fake_embed(*_args, section="roles"):
        selected_sections.append(section)
        return "summary"
    monkeypatch.setattr(setup, "_admin_embed", fake_embed)
    monkeypatch.setattr(setup, "_replace", replace)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=123),
        guild_id=77, guild=SimpleNamespace(id=77),
    )
    picker = setup._MemberSetupSectionPickerView(123, "roles")
    asyncio.run(picker.handle_pick(interaction, "gate"))
    assert isinstance(events[-1], setup.MemberSetupAdminView)
    assert events[-1].section == "gate"
    assert selected_sections == ["gate"]


def test_ticket_operations_sections_keep_all_actions_and_history():
    from stoney_verify.commands_ext import public_ticket_command_center as tickets
    keys = [name for items in tickets._TICKET_OPERATIONS_SECTIONS.values() for name in items]
    assert len(keys) == len(set(keys)) == 11
    for section, names in tickets._TICKET_OPERATIONS_SECTIONS.items():
        view = tickets.TicketOperationsView(123, section=section)
        button_labels = [item.label for item in view.children if isinstance(item, __import__("discord").ui.Button)]
        # "Switch Section" is the house-picker opener replacing the old
        # section select (Slice 4); every section action must still exist.
        assert set(button_labels) == set(names) | {"Switch Section"}
        assert len(view.children) <= 9
        assert max((item.row or 0) for item in view.children) < 5
        assert sum(isinstance(item, tickets.DankUserSelect) for item in view.children) == (1 if section == "queues" else 0)
        assert len(tickets._operations_embed(section=section).fields) == 0


def test_ticket_section_navigation_does_not_execute_actions(monkeypatch):
    from stoney_verify.commands_ext import public_ticket_command_center as tickets
    events = []

    async def allowed(_): return True
    async def replace(_, **kwargs): events.append(kwargs)
    monkeypatch.setattr(tickets, "_require_staff", allowed)
    monkeypatch.setattr(tickets, "_replace", replace)
    opener = tickets.TicketOperationsSectionOpenButton(123, "queues")
    picker = opener._build(SimpleNamespace(user=SimpleNamespace(id=123)))
    asyncio.run(picker.handle_pick(SimpleNamespace(user=SimpleNamespace(id=123)), "setup"))
    assert isinstance(events[0]["view"], tickets.TicketOperationsView)
    assert events[0]["view"].section == "setup"


def test_roles_and_profiles_sections_preserve_permission_gated_controls():
    from stoney_verify.commands_ext import public_role_center as roles
    groups = [name for values in roles._ROLES_PROFILES_SECTIONS.values() for name in values]
    assert len(groups) == len(set(groups)) == 11
    for section, names in roles._ROLES_PROFILES_SECTIONS.items():
        view = roles.RolesProfilesView(
            123, section=section, staff=True, role_manager=True, setup_manager=True,
        )
        actual = {
            item.label for item in view.children
            if isinstance(item, __import__("discord").ui.Button)
        }
        # Slice 9: the section select is a house picker behind a
        # "Choose Section" opener button on the panel.
        expected = set(names) | {"Dank Shield Home", "Close", "Choose Section"}
        if section == "profile":
            expected.discard("My Community")  # staff use manager entry instead
        assert actual == expected
        assert len(view.children) <= 7
        assert len(roles._center_embed(
            section=section, staff=True, role_manager=True, setup_manager=True,
        ).fields) == 0
    member = roles.RolesProfilesView(
        123, staff=False, role_manager=False, setup_manager=False, section="roles",
    )
    assert member.section == "profile"
    # Slice 9: the member's section picker (behind the opener) still
    # offers only the profile section to non-staff.
    member_picker = roles.RolesProfilesSectionSelect(
        123, "profile", staff=False, role_manager=False, setup_manager=False,
    )
    assert {item.value for item in member_picker.options} == {"profile"}
    assert all(item.label not in {"Role Editor", "Create Role", "Role Health"}
               for item in member.children if getattr(item, "label", None))



def _buttons(view):
    import discord
    return {item.label for item in view.children if isinstance(item, discord.ui.Button)}


def _assert_compact(view, *, maximum=9):
    assert len(view.children) <= maximum
    assert max((item.row or 0) for item in view.children) < 5


def test_welcome_and_exit_desktop_mobile_shared_navigation():
    from stoney_verify import welcome_setup_ui as welcome
    from stoney_verify import exit_card_studio_ui as exit_ui

    welcome_actions = [name for group in welcome._WELCOME_SECTIONS.values() for name in group]
    assert len(set(welcome_actions)) == 11
    for section, names in welcome._WELCOME_SECTIONS.items():
        panel = welcome.WelcomeSetupView(owner_id=10, config={}, section=section)
        assert set(names) <= _buttons(panel)
        assert {"Refresh", "Back to Features", "Close"} <= _buttons(panel)
        _assert_compact(panel)
        # Slice 9: the section select is a house picker behind an
        # opener button (the Exit Card Studio pattern), not a raw
        # select embedded in the panel.
        from stoney_verify.ui.picker import DankPickerOpenButton

        assert sum(
            isinstance(item, DankPickerOpenButton)
            and item.custom_id == "dank:welcome:settings:section:open"
            for item in panel.children
        ) == 1
        assert sum(isinstance(item, welcome.WelcomeChannelSelect) for item in panel.children) == (1 if section == "static" else 0)
    assert "Setup Home" in _buttons(welcome.WelcomeSetupView(owner_id=10, config={}, section="tools"))

    exit_actions = {name for group in exit_ui._EXIT_SECTIONS.values() for name in group}
    assert len(exit_actions) == 11
    for section, names in exit_ui._EXIT_SECTIONS.items():
        panel = exit_ui.ExitCardStudioView(owner_id=10, cfg={}, section=section)
        assert set(names) | {"Refresh", "Welcome & Join", "Close", "Switch Section"} | (
            {"Choose Channel"} if section == "delivery" else set()
        ) == _buttons(panel)
        _assert_compact(panel)
        assert sum(isinstance(item, exit_ui._ExitSectionOpenButton) for item in panel.children) == 1
        assert sum(isinstance(item, exit_ui._ExitChannelOpenButton) for item in panel.children) == (1 if section == "delivery" else 0)


def test_setup_and_trusted_advert_buttons_are_partitioned_not_deleted():
    from stoney_verify.commands_ext import public_setup_recommend as setup
    from stoney_verify.commands_ext import trusted_advert_ui as ads
    from stoney_verify.setup_ui import public_setup_compact as compact

    # Production registers the canonical compact setup implementation. Do not
    # assert against a legacy view that registration intentionally replaces.
    if compact._PATCHED:
        assert setup.AdvancedSettingsHubView is compact.CompactManagerView
    panel = compact.CompactManagerView()
    assert _buttons(panel) == {
        "Choose a Section", "Change Plan", "Check Configuration", "Advanced", "Setup Home", "Close",
    }
    _assert_compact(panel)
    # Picker migration slice 3: the area select is a house-framework
    # opener button now; the picker itself carries every area value.
    import discord as _discord

    assert not any(isinstance(item, _discord.ui.Select) for item in panel.children)
    openers = [
        item for item in panel.children
        if getattr(item, "custom_id", "") == "dank_setup_compact:area:open:v1"
    ]
    assert len(openers) == 1
    assert {choice.value for choice in compact._feature_area_choices()} == {
        area[0] for area in compact.FEATURE_AREAS
    }

    ad_actions = [name for actions in ads._TRUSTED_ADS_SECTIONS.values() for name in actions]
    assert len(set(ad_actions)) == len(ad_actions) == 10
    guild = SimpleNamespace(get_channel=lambda _id: None, me=None, default_role=None)
    for section, names in ads._TRUSTED_ADS_SECTIONS.items():
        panel = ads.TrustedAdsView(10, guild, 123, rules=[], section=section)
        # Picker migration slice 8: the section select is a house picker
        # opened by the "Switch Section" button.
        assert _buttons(panel) == set(names) | {"Refresh", "Invite Shield", "Switch Section"}
        _assert_compact(panel)
        embed = ads._embed(guild, 123, [], section=section)
        assert len(embed.fields) <= 3
        assert len(embed.description) <= 270


def test_trusted_ads_switching_sections_does_not_approve_or_delete(monkeypatch):
    from stoney_verify.commands_ext import trusted_advert_ui as ads

    events = []
    async def show(_interaction, owner, **kwargs):
        events.append((owner, kwargs))
    monkeypatch.setattr(ads, "_staff", lambda *args: True)
    monkeypatch.setattr(ads, "show_trusted_ads", show)
    picker = ads._TrustedAdsSectionSelect(33, 456, "approval")
    picker._values = ["retention"]
    asyncio.run(picker.callback(SimpleNamespace(user=SimpleNamespace(id=33))))
    assert events == [(33, {"channel_id": 456, "section": "retention"})]


def test_universal_discord_panels_reuse_same_sections_on_desktop_and_mobile():
    # Discord's message components are shared across clients. This asserts
    # there is one authoritative layout, not separate device-specific menus.
    from stoney_verify import welcome_setup_ui as welcome
    from stoney_verify import exit_card_studio_ui as exit_ui
    for section in welcome._WELCOME_SECTIONS:
        first = welcome.WelcomeSetupView(owner_id=123, config={}, section=section)
        second = welcome.WelcomeSetupView(owner_id=456, config={}, section=section)
        assert _buttons(first) == _buttons(second)
    for section in exit_ui._EXIT_SECTIONS:
        first = exit_ui.ExitCardStudioView(owner_id=123, cfg={}, section=section)
        second = exit_ui.ExitCardStudioView(owner_id=456, cfg={}, section=section)
        assert _buttons(first) == _buttons(second)



def test_join_card_studio_remains_small_on_all_discord_clients():
    from stoney_verify import welcome_card_studio_ui as join
    buttons = {name for items in join._JOIN_CARD_SECTIONS.values() for name in items}
    assert buttons == {
        "Use This Channel", "Enable / Disable", "Preview", "Theme",
        "Font", "Colors", "Shuffle", "Uploads",
    }
    for section, names in join._JOIN_CARD_SECTIONS.items():
        view = join.WelcomeCardStudioView(owner_id=9, section=section)
        assert _buttons(view) == set(names) | {"Refresh", "Welcome & Join", "Close", "Switch Section"} | (
            {"Choose Channel"} if section == "delivery" else set()
        )
        _assert_compact(view)
        assert sum(isinstance(item, join._WelcomeChannelOpenButton) for item in view.children) == (1 if section == "delivery" else 0)


def test_action_center_member_and_staff_actions_have_distinct_pages():
    from stoney_verify.action_center_service import ActionSnapshot
    from stoney_verify.commands_ext import public_action_center as actions

    snap = ActionSnapshot(
        guild_id=42, user_id=7, items=(),
        checked_sources=("verification", "member_setup"),
        unavailable_sources=(),
    )
    regular = actions.ActionCenterView(7, snap, is_staff=False, section="staff")
    assert regular.section == "my"
    assert _buttons(regular) == {"My Preferences", "Refresh", "Home", "Close"}
    assert not any(isinstance(item, actions._ActionSectionOpenButton) for item in regular.children)
    _assert_compact(regular)

    for section, names in actions._ACTION_SECTIONS.items():
        staff = actions.ActionCenterView(7, snap, is_staff=True, section=section)
        assert _buttons(staff) <= set(names) | set(actions._ACTION_COMMON) | {"Switch Section"}
        assert set(actions._ACTION_COMMON) <= _buttons(staff)
        assert len(staff.children) <= 9
        embed = actions._embed(snap, section=section)
        assert len(embed.fields) <= 2
        assert len(embed.description) <= 250


def test_compact_setup_section_picker_keeps_staff_permission_gate(monkeypatch):
    from stoney_verify.setup_ui import public_setup_compact as compact
    from stoney_verify.commands_ext import public_command_surface_v2 as navigation

    calls = []

    async def deny(_interaction):
        calls.append("denied")
        return False

    async def allow(_interaction):
        calls.append("allowed")
        return True

    async def open_category(interaction, category):
        calls.append(("category", interaction, category))

    monkeypatch.setattr(navigation, "_open_category", open_category)
    # Picker migration slice 3: picks route through the house picker's
    # on_pick, which is the old select callback's _route_area call.
    async def on_pick(_interaction, value):
        await compact._route_area(_interaction, value)

    picker = compact._CompactPickerView(
        choices=compact._feature_area_choices(),
        on_pick=on_pick,
        custom_id="dank_setup_compact:area:v1",
        placeholder="Choose a section…",
        title="Choose a Section",
    )
    chosen = compact.FEATURE_AREAS[0][0]
    interaction = SimpleNamespace()

    monkeypatch.setattr(compact.setup.solid, "_require_setup_permission", deny)
    asyncio.run(picker.handle_pick(interaction, chosen))
    assert calls == ["denied"]

    monkeypatch.setattr(compact.setup.solid, "_require_setup_permission", allow)
    asyncio.run(picker.handle_pick(interaction, chosen))
    assert calls == ["denied", "allowed", ("category", interaction, chosen)]
