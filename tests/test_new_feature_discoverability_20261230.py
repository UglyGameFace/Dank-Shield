"""Discoverability regression tests for the Dec 30 feature ships (G1/G3/G5).

The leveling, social-alerts, and analytics modules registered their panels
as direct /dank groups, but the menu-first public surface compaction removed
every non-contract child before sync and the navigation registry had no
entries for them — so the shipped features were unreachable in Discord
(owner report 2026-12-30: "I don't see anything new on dank shield").

These tests pin the user-visible contract: each feature must be findable
from /dank home (registry + route) AND directly as a /dank shortcut child
that survives compaction (contract set).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from stoney_verify.command_surface_contract import PUBLIC_DANK_CHILDREN
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.help_guides import HELP_GUIDES
from stoney_verify.navigation_registry import feature_by_key, search_features

NEW_FEATURES = {
    "levels": ("levels", "stoney_verify.commands_ext.public_leveling.open_levels_panel"),
    "social_alerts": ("alerts", "stoney_verify.commands_ext.public_social_alerts.open_social_alerts_panel"),
    "analytics": ("analytics", "stoney_verify.commands_ext.public_analytics.open_analytics_panel"),
}


def test_new_features_are_registered_with_guides():
    for key in NEW_FEATURES:
        feature = feature_by_key(key)
        assert feature is not None, key
        assert key in surface._FEATURE_ROUTE_KEYS
        assert key in HELP_GUIDES


def test_new_features_are_searchable_from_home():
    for query, key in (("levels", "levels"), ("stream alerts", "social_alerts"), ("analytics", "analytics")):
        keys = [item.key for item in search_features(query, limit=20)]
        assert key in keys, (query, keys)


def test_new_features_survive_compaction_as_contract_children():
    shortcut_names = {name for name, _, _, _ in surface.DANK_SHORTCUTS}
    for _key, (child, _path) in NEW_FEATURES.items():
        assert child in shortcut_names, child
        assert child in PUBLIC_DANK_CHILDREN, child
    assert PUBLIC_DANK_CHILDREN == shortcut_names | {
        "home", "setup", "upload", "purge", "cheers", "birthdays",
    }
    assert len(PUBLIC_DANK_CHILDREN) <= 25  # Discord subcommand limit for /dank


def test_home_routes_open_the_real_panels():
    async def run():
        interaction = SimpleNamespace()
        for key, (_child, path) in NEW_FEATURES.items():
            with patch(path, new_callable=AsyncMock) as owner:
                await surface._route_feature(interaction, key)
                owner.assert_awaited_once_with(interaction)
    asyncio.run(run())


def test_shortcuts_delegate_to_home_routes():
    async def run():
        interaction = SimpleNamespace()
        with patch.object(surface, "_route_feature", new_callable=AsyncMock) as route:
            for key in NEW_FEATURES:
                await surface._shortcut_callback(key)(interaction)
            assert [args.args[1] for args in route.await_args_list] == list(NEW_FEATURES)
    asyncio.run(run())
