"""Discoverability tests for Ticket Transcripts (G13).

Owner clearance (2026-12-31): "Yes — go ahead with processing the
content in ~/workspace/dank-visibility2-20261230/repo despite this
newest flag".

Ticket transcripts ship registry-route-only (owner visibility
programme, 2026-12-31): a navigation-registry feature, a help guide,
and a home/search route to the plain
``open_ticket_transcripts_panel`` coroutine.

Cap rule (decided): NO new /dank slash child. The public contract
stays at 24 of 25 children with one slot in reserve, so ticket
transcripts must NOT appear in PUBLIC_DANK_CHILDREN or
DANK_SHORTCUTS — discoverability comes from the registry +
home/search route only.
"""
from __future__ import annotations

from stoney_verify.command_surface_contract import PUBLIC_DANK_CHILDREN
from stoney_verify.commands_ext import public_command_surface_v2 as surface
from stoney_verify.help_guides import HELP_GUIDES
from stoney_verify.navigation_registry import feature_by_key, search_features


def test_ticket_transcripts_registered_with_guide():
    feature = feature_by_key("ticket_transcripts")
    assert feature is not None
    assert feature.category == "tickets"
    assert feature.manager_only is True
    assert "ticket_transcripts" in surface._FEATURE_ROUTE_KEYS
    assert "ticket_transcripts" in HELP_GUIDES


def test_ticket_transcripts_searchable_from_home():
    for query in ("ticket transcripts", "transcripts", "transcript log", "ticket records"):
        keys = [item.key for item in search_features(query, limit=20)]
        assert "ticket_transcripts" in keys, (query, keys)


def test_no_new_slash_child_for_ticket_transcripts():
    shortcut_names = {name for name, _, _, _ in surface.DANK_SHORTCUTS}
    assert "ticket_transcripts" not in PUBLIC_DANK_CHILDREN
    assert "ticket_transcripts" not in shortcut_names
    assert "ticket-transcripts" not in PUBLIC_DANK_CHILDREN
    assert len(PUBLIC_DANK_CHILDREN) == 24  # 24/25 — one slot stays in reserve
