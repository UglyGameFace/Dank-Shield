from pathlib import Path


HELPER = Path("stoney_verify/panel_lifecycle.py").read_text(encoding="utf-8")
VERIFY = Path("stoney_verify/verify_ui.py").read_text(encoding="utf-8")
PROFILE = Path("stoney_verify/commands_ext/public_self_roles_group.py").read_text(encoding="utf-8")
TICKET = Path("stoney_verify/commands_ext/public_ticket_panel_clean.py").read_text(encoding="utf-8")


PUBLIC_TEXT_JARGON = (
    "Control Center",
    "Health checks",
    "boot registration",
    "Stale private controls",
    "cannot inspect old dismissed/expired private menus",
)


def test_shared_lifecycle_helper_exists():
    assert "PUBLIC_PANEL_LIFECYCLE_TEXT" in HELPER
    assert "Public panel" in HELPER
    assert "temporary by design" in HELPER
    assert "persistent" in HELPER
    assert "reopen them from the public panel if they expire" in HELPER


def test_shared_lifecycle_helper_output_has_no_staff_jargon():
    from stoney_verify.panel_lifecycle import (
        PUBLIC_PANEL_LIFECYCLE_TEXT,
        public_panel_lifecycle_text,
    )

    for text in (
        PUBLIC_PANEL_LIFECYCLE_TEXT,
        public_panel_lifecycle_text(),
        public_panel_lifecycle_text("Verify panel", "Private verification links"),
        public_panel_lifecycle_text("Member Setup panel", "Private setup/profile menus"),
        public_panel_lifecycle_text("Create Ticket panel", "Private ticket type menus/confirm screens"),
    ):
        for jargon in PUBLIC_TEXT_JARGON:
            assert jargon not in text


def test_verify_panel_has_no_panel_lifetime_field_or_jargon():
    assert "Panel lifetime" not in VERIFY
    assert "public_panel_lifecycle_text" not in VERIFY

    from stoney_verify.verify_ui import build_verify_embed

    embed = build_verify_embed(
        member=None,
        member_id=333,
        site_url="https://verify.example.invalid/",
        ttl_minutes=240,
        reason="",
    )
    assert "Panel lifetime" not in [field.name for field in embed.fields]
    blob = str(embed.to_dict())
    assert "Panel lifetime" not in blob
    for jargon in PUBLIC_TEXT_JARGON:
        assert jargon not in blob
    # The panel still tells members when their link expires.
    assert "Generated links expire in **240 minutes**" in blob
    assert "This panel stays active" in blob


def test_profile_panels_explain_public_panel_vs_private_menus():
    assert "public_panel_lifecycle_text" in PROFILE
    assert "Profile Panel" in PROFILE
    assert "Private profile menus/dropdowns" in PROFILE
    assert "Profile Builder" in PROFILE or "Profile Builder result panel" in PROFILE
    assert "Advanced role panel" in PROFILE


def test_ticket_panel_health_explains_public_panel_vs_private_menus():
    assert "public_panel_lifecycle_text" in TICKET
    assert "Create Ticket panel" in TICKET
    assert "Private ticket type menus/confirm screens" in TICKET


def test_public_panels_still_use_persistent_views():
    assert "super().__init__(timeout=None)" in VERIFY
    assert "super().__init__(timeout=None)" in PROFILE
    assert "class PublicCreateTicketPanelView" in TICKET
    ticket_start = TICKET.index("class PublicCreateTicketPanelView")
    ticket_end = TICKET.index("def _panel_embed", ticket_start)
    assert "super().__init__(timeout=None)" in TICKET[ticket_start:ticket_end]
