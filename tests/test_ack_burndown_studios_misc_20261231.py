"""ACK burn-down lane 4 (studios + misc, 2026-12-31): defer-first order.

Owner approval: on 2026-12-31 ~15:51 EST the owner said "Proceed with the
burn-down clones despite this new flag".

Scope: the heavy_before_ack handlers in the studios/misc cluster
(public_analytics, public_design_studio, public_quiet_notice,
public_share_router, public_starboard, public_temp_voice,
exit_card_studio_ui, profile_card_setup_ui, profile_signature_studio,
server_backup_ui, welcome_setup_ui) plus the handlers that were already
safe on reading because the helper they delegate to acks before any
heavy work — those are pinned here so they cannot regress.

Named safe remainders (cannot defer-first, by construction):
* ``public_soundboard_studio`` ``edit`` — the ack IS ``send_modal``;
  a modal cannot be sent after a defer, and the modal needs the fetched
  sound. The single ``fetch_soundboard_sound`` API call is the ack path.
* ``public_temp_voice`` ``rename_button`` / ``limit_button`` — the ack
  IS ``send_modal``; the only pre-ack work is a cached (60 s TTL)
  ``get_guild_config`` read inside ``_load_settings``.
* ``exit_card_studio_ui`` ``edit_text`` — the ack IS ``send_modal``;
  the modal's fields are built from the config read, and a modal cannot
  be sent after a defer.
"""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def _segments(relative: str) -> dict[tuple[str, str], str]:
    source = (ROOT / relative).read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source)
    out: dict[tuple[str, str], str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.AsyncFunctionDef, ast.FunctionDef)):
                    out[(node.name, item.name)] = "\n".join(
                        lines[item.lineno - 1 : item.end_lineno]
                    )
        elif isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            out.setdefault(("<module>", node.name), "\n".join(
                lines[node.lineno - 1 : node.end_lineno]
            ))
    return out


def _before(segment: str, first: str, second: str, key: object) -> None:
    assert first in segment, (key, first)
    assert second in segment, (key, second)
    assert segment.index(first) < segment.index(second), key


# ---------------------------------------------------------------- edited ---

def test_analytics_buttons_defer_before_loading_rows() -> None:
    seg = _segments("stoney_verify/commands_ext/public_analytics.py")
    _before(seg[[k for k in seg if k[1] == "members_button"][0]],
            "response.defer", "await _load_members", "members_button")
    _before(seg[[k for k in seg if k[1] == "voice_button"][0]],
            "response.defer", "await _load_voice", "voice_button")


def test_design_refresh_defers_before_fetch_and_edits_original() -> None:
    seg = _segments("stoney_verify/commands_ext/public_design_studio.py")
    for name in ("refresh_category", "refresh_channel"):
        segment = seg[[k for k in seg if k[1] == name][0]]
        _before(segment, "await interaction.response.defer()",
                "await _direct_rename_fetch_target", name)
        assert "await interaction.edit_original_response(" in segment, name
        assert "interaction.response.edit_message(" not in segment, name


def test_quiet_notice_acks_before_storage_reads() -> None:
    seg = _segments("stoney_verify/commands_ext/public_quiet_notice.py")
    _before(seg[[k for k in seg if k[1] == "use_here"][0]],
            "await _ack_first(interaction)", "await get_quiet_notice", "use_here")
    _before(seg[[k for k in seg if k[1] == "on_submit"][0]],
            "await _ack_first(interaction)", "await get_quiet_notice", "on_submit")


def test_quiet_notice_ack_first_is_idempotent() -> None:
    from stoney_verify.commands_ext import public_quiet_notice

    events: list[str] = []

    class _Response:
        def __init__(self, done: bool) -> None:
            self.done = done

        def is_done(self) -> bool:
            return self.done

        async def defer(self, *, ephemeral: bool = False) -> None:
            assert ephemeral is True
            events.append("defer")
            self.done = True

    fresh = SimpleNamespace(response=_Response(done=False))
    asyncio.run(public_quiet_notice._ack_first(fresh))
    asyncio.run(public_quiet_notice._ack_first(fresh))
    assert events == ["defer"]

    already = SimpleNamespace(response=_Response(done=True))
    asyncio.run(public_quiet_notice._ack_first(already))
    assert events == ["defer"]


def test_share_router_defers_before_download_state_reads() -> None:
    seg = _segments("stoney_verify/commands_ext/public_share_router.py")
    _before(seg[("ShareRouterDownloadSettingsView", "expiry")],
            "response.defer", "await _download_settings_embed", "expiry")
    _before(seg[("<module>", "_open_download_delivery_confirmation")],
            "response.defer", "await guild_download_channel_id", "confirmation")
    _before(seg[[k for k in seg if k[1] == "choose"][0]],
            "response.defer", "await guild_download_channel_id", "choose")
    _before(seg[("ShareRouterSingleDoorView", "toggle")],
            "response.defer", "await guild_single_door_state", "toggle")
    picked = seg[("ShareRouterSingleDoorView", "choose_channel")]
    _before(picked, "await pick_interaction.response.defer",
            "await save_single_door_state", "choose_channel.picked")


def test_starboard_buttons_defer_before_loading_settings() -> None:
    seg = _segments("stoney_verify/commands_ext/public_starboard.py")
    for name in ("show_button", "stats_button", "random_button"):
        _before(seg[[k for k in seg if k[1] == name][0]],
                "response.defer", "await _load_settings", name)


def test_temp_voice_lock_and_refresh_defer_first() -> None:
    seg = _segments("stoney_verify/commands_ext/public_temp_voice.py")
    for name in ("lock_button", "refresh_button"):
        _before(seg[[k for k in seg if k[1] == name][0]],
                "response.defer", "await _load_settings", name)


def test_exit_card_studio_defers_before_refresh_config_reads() -> None:
    seg = _segments("stoney_verify/exit_card_studio_ui.py")
    for name in ("toggle", "theme", "font", "colors", "shuffle"):
        _before(seg[("ExitCardStudioView", name)],
                "await _defer(interaction)", "await get_guild_config", name)


def test_profile_card_setup_use_current_channel_defers_before_refresh_read() -> None:
    seg = _segments("stoney_verify/profile_card_setup_ui.py")
    _before(seg[("_UseThisProfileChannelButton", "callback")],
            "response.defer", "await get_guild_config", "use_current_channel")


def test_profile_signature_platform_handlers_defer_before_profile_reads() -> None:
    seg = _segments("stoney_verify/profile_signature_studio.py")
    _before(seg[("PlatformEditModal", "on_submit")],
            "await _defer(interaction)", "await get_profile_user", "platform_edit")
    _before(seg[("_PlatformModeButton", "callback")],
            "await _defer(interaction)", "await get_profile_user", "platform_mode")
    _before(seg[("_PlatformPrivateButton", "callback")],
            "await _defer(interaction)", "await get_profile_user", "platform_private")


def test_server_backup_reapply_defers_before_config_read() -> None:
    seg = _segments("stoney_verify/server_backup_ui.py")
    _before(seg[("MemberRecoveryView", "reapply")],
            "await _safe_defer_update(interaction)", "await get_guild_config", "reapply")


def test_welcome_setup_enable_cards_defers_before_upsert() -> None:
    seg = _segments("stoney_verify/welcome_setup_ui.py")
    _before(seg[("WelcomeSetupView", "enable_cards")],
            "await solid._safe_defer_update(interaction)", "await _upsert_config",
            "enable_cards")


# ----------------------------------------------------------------- pinned ---

def test_pin_modlog_helpers_defer_before_save() -> None:
    seg = _segments("stoney_verify/commands_ext/public_modlog_group.py")
    for name in ("save_modlog_channel", "save_modlog_channel_by_id"):
        _before(seg[("<module>", name)],
                "await _defer(interaction)", "_save_modlog_channel_config", name)


def test_pin_welcome_group_helpers_defer_before_save() -> None:
    seg = _segments("stoney_verify/commands_ext/public_welcome_group.py")
    _before(seg[("<module>", "save_welcome_channel")],
            "await _defer(interaction)", "await _upsert_config", "save_welcome_channel")
    _before(seg[("<module>", "save_welcome_template_service")],
            "await _defer(interaction)", "await save_welcome_template",
            "save_welcome_template_service")


def test_pin_welcome_card_studio_save_and_preview_defers_first() -> None:
    seg = _segments("stoney_verify/commands_ext/public_welcome_card_studio.py")
    _before(seg[("<module>", "_save_and_preview")],
            "await _defer(interaction)", "await _save_cfg", "_save_and_preview")


def test_pin_welcome_event_template_acks_before_upsert() -> None:
    seg = _segments("stoney_verify/welcome_event_services.py")
    _before(seg[("<module>", "_save_template")],
            "await _ack_update(interaction)", "await _upsert_config", "_save_template")


def test_pin_embed_studio_loaders_defer_first() -> None:
    seg = _segments("stoney_verify/embed_studio_ui.py")
    for name in ("_reload_saved", "_load_tracked_post_into_editor"):
        _before(seg[("<module>", name)], "response.defer", "await _load_library", name)


def test_pin_exit_card_channel_save_defers_before_save() -> None:
    seg = _segments("stoney_verify/exit_card_studio_ui.py")
    _before(seg[("<module>", "_save_exit_card_channel")],
            "await _defer(interaction)", "await _save(", "_save_exit_card_channel")


def test_pin_welcome_card_channel_save_defers_before_save() -> None:
    seg = _segments("stoney_verify/welcome_card_studio_ui.py")
    _before(seg[("<module>", "_save_live_welcome_card_channel")],
            "await _defer(interaction)", "await _save(", "_save_live_welcome_card_channel")


def test_pin_profile_signature_save_helpers_defer_before_upserts() -> None:
    seg = _segments("stoney_verify/profile_signature_studio.py")
    _before(seg[("<module>", "_save_mix_and_preview")],
            "await _defer(interaction)", "upsert_guild_config", "_save_mix_and_preview")
    _before(seg[("<module>", "_save_member_style")],
            "await _defer(interaction)", "await upsert_profile_user_preferences",
            "_save_member_style")
    _before(seg[("<module>", "_save_server_style")],
            "await _defer(interaction)", "await upsert_guild_config", "_save_server_style")


def test_pin_profile_card_channel_save_defers_before_refresh_read() -> None:
    seg = _segments("stoney_verify/profile_card_setup_ui.py")
    _before(seg[("<module>", "_save_selected_channels")],
            "response.defer", "await get_guild_config", "_save_selected_channels")


def test_pin_share_router_download_settings_entry_defers_first() -> None:
    seg = _segments("stoney_verify/commands_ext/public_share_router.py")
    _before(seg[("<module>", "open_share_router_download_settings")],
            "response.defer", "await guild_download_expiry_seconds",
            "open_share_router_download_settings")


def test_pin_design_save_exact_and_preview_defers_before_save() -> None:
    seg = _segments("stoney_verify/commands_ext/public_design_studio.py")
    _before(seg[("<module>", "_save_exact_and_preview")],
            "await interaction.response.defer", "await _save_exact_lock",
            "_save_exact_and_preview")


# -------------------------------------------------------------- remainders ---

def test_remainder_modal_handlers_stay_undeferred() -> None:
    """Modal-ack handlers: a defer would make send_modal impossible."""
    soundboard = _segments("stoney_verify/commands_ext/public_soundboard_studio.py")
    edit = soundboard[[k for k in soundboard if k[1] == "edit"][0]]
    assert "fetch_soundboard_sound" in edit
    assert "send_modal" in edit
    assert "defer" not in edit

    temp_voice = _segments("stoney_verify/commands_ext/public_temp_voice.py")
    for name in ("rename_button", "limit_button"):
        segment = temp_voice[[k for k in temp_voice if k[1] == name][0]]
        assert "send_modal" in segment, name
        assert "response.defer" not in segment, name

    exit_ui = _segments("stoney_verify/exit_card_studio_ui.py")
    edit_text = exit_ui[("ExitCardStudioView", "edit_text")]
    assert "send_modal" in edit_text
    assert "_defer(" not in edit_text
