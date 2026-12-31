"""Discoverability tests for Reaction Roles (G9).

Reaction roles ship registry-route-only (owner visibility programme,
2026-12-31): a navigation-registry feature, a help guide, and a
home/search route to the plain ``open_reaction_roles_panel``
coroutine.

Cap rule (decided): NO new /dank slash child. The public contract
stays at 24 of 25 children with one slot in reserve, so reaction
roles must NOT appear in PUBLIC_DANK_CHILDREN or DANK_SHORTCUTS —
discoverability comes from the registry + home/search route only.
"""
from __future__ import annotations

from stoney_verify.command_surface_contract import PUBLIC_DANK_CHILDREN
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.help_guides import HELP_GUIDES
from stoney_verify.navigation_registry import feature_by_key, search_features


def test_reaction_roles_registered_with_guide():
    feature = feature_by_key("reaction_roles")
    assert feature is not None
    assert feature.category == "people"  # roles category; Community's help topic is at its 10-guide mobile cap
    assert feature.manager_only is True
    assert "reaction_roles" in surface._FEATURE_ROUTE_KEYS
    assert "reaction_roles" in HELP_GUIDES


def test_reaction_roles_searchable_from_home():
    for query in ("reaction roles", "reaction role", "react role", "emoji roles"):
        keys = [item.key for item in search_features(query, limit=20)]
        assert "reaction_roles" in keys, (query, keys)


def test_no_new_slash_child_for_reaction_roles():
    shortcut_names = {name for name, _, _, _ in surface.DANK_SHORTCUTS}
    assert "reaction_roles" not in PUBLIC_DANK_CHILDREN
    assert "reaction_roles" not in shortcut_names
    assert "reaction-roles" not in PUBLIC_DANK_CHILDREN
    assert len(PUBLIC_DANK_CHILDREN) == 24  # 24/25 — one slot stays in reserve
