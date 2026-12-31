"""Discoverability tests for VC Callouts (2026-12-31).

Owner clearance (2026-12-31): "Yes — go ahead with processing the
content in ~/workspace/dank-vc-callouts-20261231/repo despite this
newest flag".

VC Callouts ships registry-route-only (owner visibility programme,
2026-12-31): a navigation-registry feature, a help guide, and a
home/search route to the plain ``open_vc_callouts_panel``
coroutine.

Cap rule (decided): NO new /dank slash child. The public contract
stays at 24 of 25 children with one slot in reserve, so VC
callouts must NOT appear in PUBLIC_DANK_CHILDREN or DANK_SHORTCUTS
— discoverability comes from the registry + home/search route
only.
"""
from __future__ import annotations

from stoney_verify.command_surface_contract import PUBLIC_DANK_CHILDREN
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.help_guides import HELP_GUIDES
from stoney_verify.navigation_registry import feature_by_key, search_features


def test_vc_callouts_registered_with_guide():
    feature = feature_by_key("vc_callouts")
    assert feature is not None
    assert feature.category == "voice"
    assert feature.manager_only is True
    assert "vc_callouts" in surface._FEATURE_ROUTE_KEYS
    assert "vc_callouts" in HELP_GUIDES


def test_vc_callouts_searchable_from_home():
    for query in ("vc callouts", "call the crew", "dead vc", "voice encouragement"):
        keys = [item.key for item in search_features(query, limit=20)]
        assert "vc_callouts" in keys, (query, keys)


def test_no_new_slash_child_for_vc_callouts():
    shortcut_names = {name for name, _, _, _ in surface.DANK_SHORTCUTS}
    assert "vc_callouts" not in PUBLIC_DANK_CHILDREN
    assert "vc_callouts" not in shortcut_names
    assert "vc-callouts" not in PUBLIC_DANK_CHILDREN
    assert len(PUBLIC_DANK_CHILDREN) == 24  # 24/25 — one slot stays in reserve
