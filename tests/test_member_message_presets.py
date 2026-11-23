from __future__ import annotations

import ast
from pathlib import Path

from stoney_verify.commands_ext.member_message_presets import (
    GENERIC_PRESETS,
    MAX_PRESETS,
    build_presets,
    parse_rules_text,
    render_preset,
    sanitize_mentions,
)

ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ROOT / "stoney_verify" / "commands_ext" / "member_role_browser_actions.py"


def test_parse_numbered_rules():
    presets = parse_rules_text("Server Rules\n1. No spamming the chat\n2. Be respectful to everyone\n3) No advertising without permission")
    assert [p.rule_number for p in presets] == [1, 2, 3]
    assert "spamming" in presets[0].rule_text
    assert presets[1].label.startswith("Rule 2")


def test_parse_bulleted_rules():
    presets = parse_rules_text("- No hate speech\n• Keep it in the right channel\n* No selling anything")
    assert len(presets) == 3
    assert "hate speech" in presets[0].rule_text


def test_parse_plain_lines_and_headers_skipped():
    presets = parse_rules_text("Server Rules\nTreat everyone with respect at all times\nDo not post NSFW content outside the NSFW channel")
    assert len(presets) == 2


def test_parse_malformed_falls_back_to_generics():
    assert parse_rules_text("") == []
    assert parse_rules_text("  \n---\n***") == []
    fallback = build_presets("", server_name="Any Server")
    assert fallback == list(GENERIC_PRESETS)
    assert len(fallback) == 12


def test_rules_presets_plus_escalations_capped_at_25():
    text = "\n".join(f"{i}. Rule number {i} about community behaviour" for i in range(1, 60))
    presets = build_presets(text, server_name="Big Server")
    assert len(presets) <= MAX_PRESETS == 25
    keys = {p.key for p in presets}
    assert "final_warning" in keys  # escalation preset rides along


def test_render_cites_server_and_rule_and_never_pings():
    presets = parse_rules_text("1. No spamming @everyone please")
    text = render_preset(presets[0], server_name="Test Lounge", member_name="Sam")
    assert "Test Lounge" in text
    assert "Rule 1" in text
    assert "No spamming" in text
    assert "@everyone" not in text
    assert len(text) <= 1500


def test_sanitize_mentions():
    assert "@everyone" not in sanitize_mentions("hey @everyone and @here <@123> <#456>")
    assert "<@123>" not in sanitize_mentions("<@&123>")


def test_generic_render_has_no_server_specific_wording():
    text = render_preset(GENERIC_PRESETS[1], server_name="Some Other Server", member_name="Jo")
    assert "Some Other Server" in text and "420" not in text


def test_generic_nsfw_preset_covers_sexual_talk():
    preset = next(p for p in GENERIC_PRESETS if p.key == "nsfw_channel")
    assert "sexual" in preset.label.lower()
    body = (preset.rule_text + " " + preset.guidance).lower()
    for phrase in ("masturbat", "sexual talk", "sexual acts", "fetish", "soliciting nudes", "hookups", "voice", "nsfw"):
        assert phrase in body, phrase
    text = render_preset(preset, server_name="Any Server", member_name="Jo")
    assert "masturbat" in text.lower() and "voice" in text.lower()


def test_rule7_shaped_preset_includes_sexual_talk_bullet():
    bullet = (
        "No explicit sexual talk anywhere outside an NSFW channel. That includes talking about "
        "masturbating or your own sexual activity, describing sexual acts in detail, fetish/kink talk, "
        "sexual stories, soliciting nudes or hookups, and sexual comments/jokes aimed at other members. "
        "No NSFW photos, GIFs, links, or audio either, and no sex talk in voice chat."
    )
    rules = (
        "Server Rules\n"
        "7. Keep Content in the Right Channels\n"
        "- Post in the channel that matches your topic\n"
        f"- {bullet}"
    )
    presets = build_presets(rules, server_name="Lobby")
    match = next(p for p in presets if "sexual talk" in p.rule_text)
    # The full bullet survives (no mid-bullet truncation) and reaches the DM.
    assert bullet in match.rule_text
    text = render_preset(match, server_name="Lobby", member_name="Sam")
    assert "masturbating" in text and "no sex talk in voice chat" in text


def test_actions_use_house_picker_and_no_new_raw_select():
    src = ACTIONS.read_text(encoding="utf-8")
    ast.parse(src)
    assert "DankPickerView" in src and "make_choice" in src
    assert "MemberMessageChoiceView" in src and "MemberMessagePreviewView" in src
    assert "fetch_rules_text" in src
    # The only raw discord.ui.Select left in the file is the pre-existing
    # timeout-duration modal component, untouched by this change.
    assert src.count("discord.ui.Select(") == 1
