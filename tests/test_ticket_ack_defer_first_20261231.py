"""Regression pins for the 2026-12-31 ack burn-down, lane 2 (tickets).

Every handler listed here once did DB/config/API work before its first
Discord acknowledgement, risking the 3-second interaction timeout. The
fix defers first (via the file's existing safe_defer/defer conventions);
these pins fail if a heavy await ever moves back ahead of the first ack.
Owner approval for the burn-down: on 2026-12-31 ~15:51 EST the owner
said "Proceed with the burn-down clones despite this new flag".
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ACK = re.compile(
    r"(response\.defer|response\.send_message|response\.send_modal|"
    r"response\.edit_message|response\.pong|followup\.send|_ack|_defer|"
    r"safe_defer|_send\(|_reply\(|_respond|_followup\(|"
    r"edit_original_response|_edit\(|send_message|edit_message|defer\(\))"
)
HEAVY = re.compile(
    r"(get_guild_config|get_config|load_|fetch|supabase|_save_|save_|"
    r"execute\(|\.table\(|postgrest|requests\.|aiohttp|http_get|http_post|api_)"
)

HANDLERS = {
    "stoney_verify/commands_ext/public_ticket_category_group.py": [
        "category_sync", "category_create", "category_delete",
        "category_set_default", "category_reorder", "category_keywords",
    ],
    "stoney_verify/commands_ext/public_ticket_command_center.py": [
        "use_this_channel",
    ],
    "stoney_verify/commands_ext/public_ticket_intake_group.py": [
        "intake_categories", "intake_match", "intake_status", "intake_preview",
    ],
    "stoney_verify/commands_ext/public_ticket_transcripts.py": [
        "refresh_button",
    ],
    "stoney_verify/commands_ext/public_tickets_group.py": [
        "tickets_recent_closed", "tickets_overdue",
    ],
    "stoney_verify/commands_ext/public_tickettool_parity_polish.py": [
        "create_ticket",
    ],
    "stoney_verify/commands_ext/ticket_automation_admin.py": [
        "ticket_automation_status", "ticket_automation_enable",
        "ticket_automation_sla", "ticket_automation_inactivity",
        "ticket_automation_autoclose",
    ],
    "stoney_verify/commands_ext/ticket_category_admin.py": [
        "ticket_category_create", "ticket_category_delete",
        "ticket_category_set_default", "ticket_category_reorder",
        "ticket_category_keywords",
    ],
    "stoney_verify/commands_ext/ticket_governance_admin.py": [
        "ticket_guardrails_status", "ticket_set_cooldown", "ticket_set_limit",
    ],
    "stoney_verify/commands_ext/ticket_intake_admin.py": [
        "ticket_categories", "ticket_category_match", "ticket_intake_status",
        "ticket_category_preview",
    ],
    "stoney_verify/commands_ext/ticket_macro_admin.py": ["ticket_macro_delete"],
    "stoney_verify/commands_ext/ticket_panel_admin.py": [
        "ticket_setup_save_discovered",
    ],
    "stoney_verify/commands_ext/ticket_panel_admin_safe.py": [
        "ticket_setup_save_discovered",
    ],
    "stoney_verify/commands_ext/ticket_queue_admin.py": [
        "tickets_recent_closed", "tickets_overdue",
    ],
    "stoney_verify/commands_ext/ticket_sla_admin.py": ["tickets_due_soon"],
}


def _handler_segment(rel: str, name: str) -> str:
    path = ROOT / rel
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    lines = src.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return "\n".join(lines[node.lineno - 1 : node.end_lineno])
    raise AssertionError(f"{name} not found in {rel}")


def test_all_lane2_handlers_ack_before_heavy_work() -> None:
    failures = []
    for rel, names in HANDLERS.items():
        for name in names:
            seg = _handler_segment(rel, name)
            first_ack = None
            first_heavy = None
            for i, line in enumerate(seg.splitlines()):
                if first_ack is None and ACK.search(line):
                    first_ack = i
                if first_heavy is None and "await " in line and HEAVY.search(line):
                    first_heavy = i
            if first_heavy is not None and (first_ack is None or first_heavy < first_ack):
                failures.append(f"{rel}:{name}")
    assert not failures, f"heavy await before first ack: {failures}"


def test_alert_channel_save_defer_is_idempotent() -> None:
    # use_this_channel now defers first; the shared save helper must not
    # double-ack when it is reached already-deferred (and must still defer
    # on the picker path, where it is entered undeferred).
    seg = _handler_segment(
        "stoney_verify/commands_ext/public_ticket_command_center.py",
        "_save_ticket_staff_alert_channel",
    )
    assert "if not interaction.response.is_done():" in seg
    assert seg.index("is_done()") < seg.index("upsert_ticket_automation_settings")


def test_create_ticket_defers_after_unverified_routing_check() -> None:
    # The unverified-panel flow defers/responds itself when it handles the
    # click, so the parity panel must defer only after that check returns
    # unhandled — but before any DB/API await of its own.
    seg = _handler_segment(
        "stoney_verify/commands_ext/public_tickettool_parity_polish.py",
        "create_ticket",
    )
    assert seg.index("_handle_unverified_panel_click") < seg.index("_defer_ephemeral")
    assert seg.index("_defer_ephemeral") < seg.index("_existing_open_ticket")
    assert seg.index("_defer_ephemeral") < seg.index("_load_ticket_rows")
