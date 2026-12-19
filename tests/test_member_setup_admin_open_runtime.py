"""Member Setup Manager must actually open when its button is pressed.

Owner report (2026-12-18, live in #profile-role-selector): pressing
**Member Setup Manager** in the control center did nothing at all.
The live bot log showed why — every press crashed inside
``open_member_setup_admin``:

    File "public_member_setup.py", line 1680, in open_member_setup_admin
        embed=_admin_embed(guild, state, section=self.section),
    NameError: name 'self' is not defined

The module-level opener was copied from a view method and kept its
``self.section``. Existing tests only asserted the function's source
text, never called it, so the crash shipped. This test calls it.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from stoney_verify.commands_ext import public_member_setup as setup


def test_open_member_setup_admin_actually_opens(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def authorized(_interaction: Any) -> bool:
        return True

    async def defer(_interaction: Any) -> None:
        return None

    async def load_state(_guild_id: int, *, refresh: bool = False) -> dict:
        return {}

    def admin_embed(guild: Any, state: Any, *, section: str = "roles") -> str:
        captured["section"] = section
        return "embed"

    async def replace(_interaction: Any, *, embed: Any, view: Any) -> None:
        captured["embed"] = embed
        captured["view"] = view

    monkeypatch.setattr(setup, "_staff_authorized", authorized)
    monkeypatch.setattr(setup, "_defer_panel_update", defer)
    monkeypatch.setattr(setup, "load_guild_setup_state", load_state)
    monkeypatch.setattr(setup, "_admin_embed", admin_embed)
    monkeypatch.setattr(setup, "_replace", replace)

    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=777),
        user=SimpleNamespace(id=4242),
    )

    asyncio.run(setup.open_member_setup_admin(interaction))

    assert captured["embed"] == "embed"
    # The opener lands on the same default section the admin view opens on.
    assert captured["section"] == "roles"
    view = captured["view"]
    assert isinstance(view, setup.MemberSetupAdminView)
    assert view.section == "roles"
