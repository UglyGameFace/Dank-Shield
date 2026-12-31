"""ACK burn-down lane 1 (protection + setup), 2026-12-31.

Owner approval (2026-12-31 ~15:51 EST): "Proceed with the burn-down
clones despite this new flag".

Defer-first order for every heavy_before_ack handler in the lane-1
files, plus regression pins for handlers that already acknowledged
before their heavy work (no edit was made to those):

* ``public_protection_center.py`` — honeypot action/clear buttons, the
  honeypot timeout modal and the honeypot channel pick now call
  ``_ack_protection_entry`` before the owner gate / save; the security
  depth button seeds its modals from the synchronous config cache
  (``send_modal`` is the ack and cannot follow a defer) and the
  honeypot branch is guard-deferred again.
* ``public_protection_invite_ui.py`` — save buttons defer via
  ``safe_defer_interaction`` before any save/load; the Advanced IDs
  modal is seeded from the panel's already-loaded scope.
* ``public_setup_picker.py`` — home/back/refresh handlers
  ``safe_defer`` before the ``refresh=True`` config load.
* ``public_setup_solid.py`` — Advanced Logs and the verification
  timer enable/disable buttons defer before the config load/save.
* ``spam_guard.py`` — the four toggle buttons defer before
  ``get_spam_settings``; the two role selects are pinned as already
  safe (they delegate straight to ``_save_patch_and_rerender``, which
  defers before ``save_spam_settings``).
* ``setup_service_modes.py`` — the three SpamGuard toggle buttons
  defer before ``_load_spam_actual_state``.
* ``public_leveling.py`` — ``AnnounceView._set_mode`` and the nested
  picker callbacks (``_picked`` x4, ``_on_pick``) ack after the
  manager gate, before ``_load_settings``. (After the rebase onto the
  leveling panel-trap fix on main, the ack at these exact spots is
  main's ``_ack_update`` helper, kept over this lane's ``_defer`` —
  same position, and it matches the panel's in-place re-render.)
* Pins only (already safe, unedited): ``public_member_setup.refresh``
  (``_defer_panel_update`` before the state load),
  ``public_protection_contextual_permission_repair`` callback
  (``_defer_update`` before the config load), ``public_automod_group``
  preset/enable/disable (``_defer`` before the save).
"""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def _functions(relative: str) -> dict[tuple[str, str], str]:
    """Map (enclosing class or function, function name) -> source segment.

    Nested callbacks (picker ``_picked``/``back``/``picked``) are keyed by
    their enclosing function name so same-named siblings stay distinct
    where the enclosing names differ; repeated ``_picked`` segments are
    collected under a shared key as a list joined by a marker.
    """
    source = (ROOT / relative).read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source)
    out: dict[tuple[str, str], str] = {}

    def visit(node: ast.AST, context: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, child.name)
            elif isinstance(child, ast.AsyncFunctionDef):
                segment = "\n".join(lines[child.lineno - 1 : child.end_lineno])
                key = (context, child.name)
                if key in out:
                    out[key] = out[key] + "\n@@@SEGMENT@@@\n" + segment
                else:
                    out[key] = segment
                visit(child, child.name)
            else:
                visit(child, context)

    visit(tree, "")
    return out


def _assert_before(segment: str, ack: str, heavy: str, label: str) -> None:
    assert ack in segment, (label, f"missing ack {ack!r}")
    assert heavy in segment, (label, f"missing heavy {heavy!r}")
    assert segment.index(ack) < segment.index(heavy), label


# ---------------------------------------------------------------------------
# public_protection_center.py
# ---------------------------------------------------------------------------

def test_honeypot_handlers_ack_before_save() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_protection_center.py")
    for key in [
        ("HoneypotView", "action_button"),
        ("HoneypotView", "clear_button"),
        ("HoneypotView", "_on_pick_channel"),
        ("HoneypotTimeoutModal", "on_submit"),
    ]:
        _assert_before(
            funcs[key], "await _ack_protection_entry(interaction)", "_save_and_note", str(key)
        )


def test_security_depth_button_seeds_modals_from_cache_and_defers_honeypot() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_protection_center.py")
    segment = funcs[("_SecurityDepthButton", "callback")]
    assert "get_cached_guild_config(int(guild.id))" in segment
    assert "await get_guild_config" not in segment
    assert "send_modal" in segment
    source = (ROOT / "stoney_verify/commands_ext/public_protection_center.py").read_text(
        encoding="utf-8"
    )
    assert 'defer=name not in {"panic_auto_lift", "raid_settings", "join_gate_score"}' in source


# ---------------------------------------------------------------------------
# public_protection_invite_ui.py
# ---------------------------------------------------------------------------

def test_invite_ui_save_buttons_defer_before_save() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_protection_invite_ui.py")
    _assert_before(
        funcs[("InviteScopeIdsModal", "on_submit")],
        "_ack_protection_entry",
        "save_invite_scope_settings",
        "InviteScopeIdsModal.on_submit",
    )
    for name in ["fix_this_channel", "watch_every_bot", "all_channels"]:
        _assert_before(
            funcs[("InviteShieldView", name)],
            "safe_defer_interaction",
            "save_invite_scope_settings",
            name,
        )


def test_invite_ui_picker_closures_defer_before_refresh_load() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_protection_invite_ui.py")
    for host in ["choose_channel", "clean_existing"]:
        backs = funcs[(host, "back")]
        _assert_before(backs, "safe_defer_interaction", "load_invite_scope_settings", f"{host}.back")
    picked = funcs[("choose_channel", "picked")]
    _assert_before(picked, "safe_defer_interaction", "load_invite_scope_settings", "choose_channel.picked")


def test_invite_ui_advanced_ids_modal_uses_panel_scope_without_load() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_protection_invite_ui.py")
    segment = funcs[("InviteShieldView", "advanced_ids")]
    assert "send_modal" in segment
    assert "load_invite_scope_settings" not in segment
    assert "scope=self.scope" in segment


# ---------------------------------------------------------------------------
# public_setup_picker.py
# ---------------------------------------------------------------------------

def test_setup_picker_handlers_defer_before_refresh_load() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_setup_picker.py")
    for key in [
        ("SetupPickerHome", "tickets"),
        ("SetupPickerHome", "verification"),
        ("SetupPickerHome", "vc_verify"),
        ("SetupPickerHome", "logs"),
        ("SetupPickerHome", "refresh"),
        ("TicketPicker", "back"),
        ("VerifyPicker", "back"),
        ("VCPicker", "back"),
        ("LogPicker", "back"),
    ]:
        _assert_before(
            funcs[key],
            "await safe_defer(interaction, ephemeral=True)",
            "await get_guild_config(guild.id, refresh=True)",
            str(key),
        )


# ---------------------------------------------------------------------------
# public_setup_solid.py
# ---------------------------------------------------------------------------

def test_setup_solid_handlers_defer_before_heavy_work() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_setup_solid.py")
    _assert_before(
        funcs[("LogsSetupHubView", "advanced")],
        "await _safe_defer_update(interaction)",
        "await get_guild_config(interaction.guild.id, refresh=True)",
        "advanced",
    )
    for key in [
        ("VerificationTimerSettingsView", "enable_wait"),
        ("VerificationTimerSettingsView", "disable_wait"),
        ("VerificationIdleTimerSettingsView", "enable_idle"),
        ("VerificationIdleTimerSettingsView", "disable_idle"),
    ]:
        _assert_before(funcs[key], "await _safe_defer_update(interaction)", "await _save_config", str(key))


# ---------------------------------------------------------------------------
# spam_guard.py
# ---------------------------------------------------------------------------

def test_spam_guard_toggles_defer_before_settings_load() -> None:
    funcs = _functions("stoney_verify/spam_guard.py")
    for cls in [
        "ToggleEnabledButton",
        "ToggleExternalOnlyButton",
        "ToggleAllowServerInvitesButton",
        "ToggleVerifiedUsersButton",
    ]:
        _assert_before(funcs[(cls, "callback")], "await _defer(interaction)", "await get_spam_settings", cls)


def test_spam_guard_role_selects_are_safe_via_save_helper_pin() -> None:
    funcs = _functions("stoney_verify/spam_guard.py")
    for cls in ["SpamInviteAllowedRolesSelect", "SpamExemptRolesSelect"]:
        assert "await _save_patch_and_rerender(" in funcs[(cls, "callback")], cls
    helper = funcs[("", "_save_patch_and_rerender")]
    _assert_before(helper, "await interaction.response.defer(ephemeral=True)", "await save_spam_settings(", "helper")


def test_spam_guard_defer_is_idempotent() -> None:
    from stoney_verify import spam_guard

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
    asyncio.run(spam_guard._defer(fresh))
    asyncio.run(spam_guard._defer(fresh))
    assert events == ["defer"]


# ---------------------------------------------------------------------------
# setup_service_modes.py
# ---------------------------------------------------------------------------

def test_service_modes_spam_toggles_defer_before_state_load() -> None:
    funcs = _functions("stoney_verify/startup_guards/setup_service_modes.py")
    for name in ["external_only", "allow_own", "watch_verified"]:
        _assert_before(
            funcs[("SpamGuardSetupView", name)],
            "await _defer(interaction)",
            "await _load_spam_actual_state",
            name,
        )


def test_service_modes_defer_is_idempotent() -> None:
    from stoney_verify.startup_guards import setup_service_modes

    events: list[str] = []

    class _Response:
        def __init__(self, done: bool) -> None:
            self.done = done

        def is_done(self) -> bool:
            return self.done

        async def defer(self) -> None:
            events.append("defer")
            self.done = True

    fresh = SimpleNamespace(response=_Response(done=False))
    asyncio.run(setup_service_modes._defer(fresh))
    asyncio.run(setup_service_modes._defer(fresh))
    assert events == ["defer"]


# ---------------------------------------------------------------------------
# public_leveling.py — _set_mode + nested picker callbacks
# ---------------------------------------------------------------------------

def test_leveling_set_mode_acks_before_loading_settings() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_leveling.py")
    _assert_before(
        funcs[("AnnounceView", "_set_mode")],
        "await _ack_update(interaction)",
        "await _load_settings",
        "_set_mode",
    )


def test_leveling_nested_pickers_ack_before_loading_settings() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_leveling.py")
    picked = funcs[("", "_picked")]
    segments = picked.split("@@@SEGMENT@@@")
    assert len(segments) == 4, len(segments)
    for segment in segments:
        _assert_before(segment, "await _ack_update(pick_interaction)", "await _load_settings", "_picked")
    on_pick = funcs[("", "_on_pick")]
    _assert_before(on_pick, "await _ack_update(pick_interaction)", "await _load_settings", "_on_pick")


# ---------------------------------------------------------------------------
# Pins for handlers already safe on reading (no edit made)
# ---------------------------------------------------------------------------

def test_member_setup_refresh_defers_before_state_load_pin() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_member_setup.py")
    _assert_before(
        funcs[("MemberSetupAdminView", "refresh")],
        "await _defer_panel_update(interaction)",
        "await load_guild_setup_state",
        "member_setup.refresh",
    )


def test_protection_contextual_repair_defers_before_config_load_pin() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_protection_contextual_permission_repair.py")
    _assert_before(
        funcs[("ProtectionAccessButton", "callback")],
        "await _defer_update(interaction)",
        "await center.get_guild_config",
        "ProtectionAccessButton.callback",
    )


def test_automod_group_commands_defer_before_save_pin() -> None:
    funcs = _functions("stoney_verify/commands_ext/public_automod_group.py")
    for name in ["automod_preset", "automod_enable", "automod_disable"]:
        _assert_before(funcs[("", name)], "await _defer(interaction)", "await _save_config", name)
