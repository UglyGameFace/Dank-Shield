"""ACK-risk top cluster (2026-12-31 hardening PR 3): defer-first order.

Every handler listed in the audit's heavy_before_ack top cluster must
acknowledge the interaction before its first settings load / heavy save:

* ``public_leveling.py`` — 23 component handlers now call ``_defer``
  (ephemeral, idempotent) after the manager gate and before
  ``_load_settings``; ``_reply`` then routes to followup, so the visible
  panel/message is unchanged.
* ``public_protection_center.py`` — the 9 protection modal ``on_submit``
  handlers now call ``_ack_protection_entry`` as their first statement,
  before the guarded action body performs any heavy save work (the
  guard's own defer then no-ops on the already-done response).
* ``panel_bootstrap_admin.py`` — ``ticket_panel_bootstrap_run`` /
  ``ticket_panel_bootstrap_all`` already deferred via ``safe_defer``
  before the bootstrap call; pinned here so it cannot regress.
"""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

from stoney_verify.commands_ext import public_leveling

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
    return out


LEVELING_HANDLERS = [
    ("LevelingPanelView", "toggle_button"),
    ("LevelingPanelView", "rules_button"),
    ("LevelingRulesView", "noxp_channels_button"),
    ("LevelingRulesView", "noxp_roles_button"),
    ("LevelingRulesView", "multipliers_button"),
    ("LevelingRulesView", "double_xp_button"),
    ("LevelingRulesView", "announce_button"),
    ("LevelingRulesView", "voice_button"),
    ("LevelingRulesView", "rank_color_button"),
    ("NoXpChannelsView", "add_select"),
    ("NoXpChannelsView", "remove_button"),
    ("NoXpRolesView", "add_select"),
    ("NoXpRolesView", "remove_button"),
    ("DoubleXpView", "end_button"),
    ("_AnnounceChannelPickView", "pick"),
    ("PerLevelAnnounceView", "clear_button"),
    ("AnnouncePackView", "choose_button"),
    ("AnnouncePackView", "preview_button"),
    ("VoiceRewardsView", "mode_button"),
    ("VoiceRewardsView", "drop_button"),
    ("StatrolesPanelView", "add_button"),
    ("StatrolesPanelView", "remove_button"),
    ("StatrolesPanelView", "refresh_button"),
]


def test_leveling_handlers_defer_before_loading_settings() -> None:
    segments = _segments("stoney_verify/commands_ext/public_leveling.py")
    assert len(LEVELING_HANDLERS) == 23
    for key in LEVELING_HANDLERS:
        segment = segments[key]
        assert "await _defer(interaction)" in segment, key
        assert segment.index("await _defer(interaction)") < segment.index(
            "await _load_settings"
        ), key


def test_leveling_defer_is_ephemeral_and_never_double_acks() -> None:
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
    asyncio.run(public_leveling._defer(fresh))
    asyncio.run(public_leveling._defer(fresh))
    assert events == ["defer"]

    already = SimpleNamespace(response=_Response(done=True))
    asyncio.run(public_leveling._defer(already))
    assert events == ["defer"]


PROTECTION_MODALS = [
    "AntiNukeTrustedIdsModal",
    "AntiNukeThresholdsModal",
    "SpamGuardSettingsModal",
    "SpamGuardActionSettingsModal",
    "StarterPackImportModal",
    "RestoreMemberModal",
    "JoinGateScoreModal",
    "PanicAutoLiftModal",
    "RaidSettingsModal",
]


def test_protection_modals_ack_before_heavy_save_work() -> None:
    segments = _segments("stoney_verify/commands_ext/public_protection_center.py")
    assert len(PROTECTION_MODALS) == 9
    for modal in PROTECTION_MODALS:
        segment = segments[(modal, "on_submit")]
        body_lines = [line.strip() for line in segment.splitlines()[1:] if line.strip()]
        assert body_lines[0] == "await _ack_protection_entry(interaction)", modal
        assert segment.index("_ack_protection_entry") < segment.index("await _guard_protection_action"), modal


def test_panel_bootstrap_commands_defer_before_bootstrap() -> None:
    source = (
        ROOT / "stoney_verify/commands_ext/panel_bootstrap_admin.py"
    ).read_text(encoding="utf-8")
    run = source.split("async def ticket_panel_bootstrap_run", 1)[1].split(
        "@tree.command", 1
    )[0]
    assert run.index("await safe_defer(interaction, ephemeral=True)") < run.index(
        "await bootstrap_panel_system_for_guild"
    )
    all_ = source.split("async def ticket_panel_bootstrap_all", 1)[1].split(
        "@tree.command", 1
    )[0]
    assert all_.index("await safe_defer(interaction, ephemeral=True)") < all_.index(
        "await bootstrap_panel_system_for_bot"
    )
