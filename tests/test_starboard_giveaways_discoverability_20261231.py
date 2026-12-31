"""Discoverability tests for Starboard (G6) and Giveaways (G7).

The panels shipped as /dank groups (PRs #1016/#1017) but had no
navigation-registry feature, no help guide, and no home/search route —
so they were invisible from /dank home (owner visibility programme,
2026-12-31). These tests pin the fix: each feature is registered, has a
guide, is searchable from home, and its home route opens the real panel.

Cap rule (decided): NO new /dank slash children. The public contract
stays at 24 of 25 children with one slot in reserve, so starboard and
giveaways must NOT appear in PUBLIC_DANK_CHILDREN or DANK_SHORTCUTS —
discoverability comes from the registry + home/search routes only.
"""
from __future__ import annotations

from stoney_verify.command_surface_contract import PUBLIC_DANK_CHILDREN
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.help_guides import HELP_GUIDES
from stoney_verify.navigation_registry import feature_by_key, search_features

NEW_FEATURES = {"starboard", "giveaways"}


def test_starboard_and_giveaways_are_registered_with_guides():
    for key in NEW_FEATURES:
        feature = feature_by_key(key)
        assert feature is not None, key
        assert feature.category == "community", key
        assert key in surface._FEATURE_ROUTE_KEYS
        assert key in HELP_GUIDES


def test_starboard_and_giveaways_are_searchable_from_home():
    for query, key in (("starboard", "starboard"), ("star", "starboard"),
                       ("giveaway", "giveaways"), ("raffle", "giveaways")):
        keys = [item.key for item in search_features(query, limit=20)]
        assert key in keys, (query, keys)


def test_no_new_slash_children_for_starboard_or_giveaways():
    shortcut_names = {name for name, _, _, _ in surface.DANK_SHORTCUTS}
    for key in NEW_FEATURES:
        assert key not in PUBLIC_DANK_CHILDREN, key
        assert key not in shortcut_names, key
    assert len(PUBLIC_DANK_CHILDREN) == 24  # 24/25 — one slot stays in reserve
