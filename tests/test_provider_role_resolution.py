from __future__ import annotations

"""Regression tests for the 2026-12-02 provider verification outage.

A member passed a provider check (approved + over 21) but was never
verified: ``check_bot_can_assign_roles`` read ONLY the global env role IDs
(unset / 0 in production), ignoring the guild's own saved config, and the
bot-command worker returned before posting any result panel when the
approval failed, so the member heard nothing at all.

These tests pin the fixed behavior:
- approval roles resolve per-guild first, global env IDs as fallback;
- an approval failure still posts the result panel in the ticket;
- an approved panel hands the member straight into the existing
  Roles & Profiles flow (choose-your-roles button), a declined panel
  does not.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from stoney_verify import role_truth, transcripts
from stoney_verify.verification_new import service as verification_service


ROOT = Path(__file__).resolve().parents[1]

VERIFIED_ID = 1514374903938154526
RESIDENT_ID = 1514374903938154526
UNVERIFIED_ID = 1514374902675673182
GUILD_ID = 1514374173517152418


class _StubRole:
    def __init__(self, role_id: int, name: str, position: int = 1) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = False

    def __le__(self, other: "_StubRole") -> bool:
        return self.position <= other.position

    def __lt__(self, other: "_StubRole") -> bool:
        return self.position < other.position


class _StubGuild:
    def __init__(self, roles: dict[int, _StubRole]) -> None:
        self.id = GUILD_ID
        self._roles = roles
        top = _StubRole(999, "BotTop", position=100)
        self.me = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_roles=True),
            top_role=top,
        )

    def get_role(self, role_id: int):
        return self._roles.get(int(role_id))


@pytest.fixture()
def guild_config(monkeypatch):
    """Per-guild config present, global env role IDs unset (production)."""
    monkeypatch.setattr(transcripts, "VERIFIED_ROLE_ID", 0)
    monkeypatch.setattr(transcripts, "RESIDENT_ROLE_ID", 0)
    monkeypatch.setattr(
        role_truth,
        "get_guild_role_config",
        lambda guild_id: {
            "verified_role_id": str(VERIFIED_ID),
            "resident_role_id": str(RESIDENT_ID),
            "unverified_role_id": str(UNVERIFIED_ID),
        },
    )
    role_truth.clear_cache()
    return {
        VERIFIED_ID: _StubRole(VERIFIED_ID, "Verified"),
        RESIDENT_ID: _StubRole(RESIDENT_ID, "Verified"),
    }


def test_check_bot_can_assign_roles_resolves_per_guild_config(guild_config) -> None:
    guild = _StubGuild(guild_config)
    can_assign, error_msg, roles = asyncio.run(
        transcripts.check_bot_can_assign_roles(guild)
    )
    assert can_assign is True, error_msg
    assert [role.id for role in roles] == [VERIFIED_ID]


def test_check_bot_can_assign_roles_falls_back_to_global_ids(monkeypatch) -> None:
    monkeypatch.setattr(transcripts, "VERIFIED_ROLE_ID", VERIFIED_ID)
    monkeypatch.setattr(transcripts, "RESIDENT_ROLE_ID", RESIDENT_ID)
    monkeypatch.setattr(role_truth, "get_guild_role_config", lambda guild_id: {})
    role_truth.clear_cache()
    guild = _StubGuild(
        {
            VERIFIED_ID: _StubRole(VERIFIED_ID, "Verified"),
            RESIDENT_ID: _StubRole(RESIDENT_ID, "Verified"),
        }
    )
    can_assign, error_msg, roles = asyncio.run(
        transcripts.check_bot_can_assign_roles(guild)
    )
    assert can_assign is True, error_msg
    assert roles


DISTINCT_RESIDENT_ID = 1514374903000000999


def _config_without_globals(monkeypatch, config: dict) -> None:
    monkeypatch.setattr(transcripts, "VERIFIED_ROLE_ID", 0)
    monkeypatch.setattr(transcripts, "RESIDENT_ROLE_ID", 0)
    monkeypatch.setattr(
        role_truth, "get_guild_role_config", lambda guild_id: dict(config)
    )
    role_truth.clear_cache()


def test_resident_unset_still_assigns_verified_only(monkeypatch) -> None:
    """Resident is optional: a guild with no resident role configured
    approves with Verified alone (the owner does not use a resident role)."""
    _config_without_globals(
        monkeypatch,
        {
            "verified_role_id": str(VERIFIED_ID),
            "unverified_role_id": str(UNVERIFIED_ID),
        },
    )
    guild = _StubGuild({VERIFIED_ID: _StubRole(VERIFIED_ID, "Verified")})
    can_assign, error_msg, roles = asyncio.run(
        transcripts.check_bot_can_assign_roles(guild)
    )
    assert can_assign is True, error_msg
    assert [role.id for role in roles] == [VERIFIED_ID]


def test_resident_configured_but_role_deleted_still_assigns(monkeypatch) -> None:
    """A resident ID that no longer resolves to a role must not block."""
    _config_without_globals(
        monkeypatch,
        {
            "verified_role_id": str(VERIFIED_ID),
            "resident_role_id": str(DISTINCT_RESIDENT_ID),
            "unverified_role_id": str(UNVERIFIED_ID),
        },
    )
    guild = _StubGuild({VERIFIED_ID: _StubRole(VERIFIED_ID, "Verified")})
    can_assign, error_msg, roles = asyncio.run(
        transcripts.check_bot_can_assign_roles(guild)
    )
    assert can_assign is True, error_msg
    assert "Resident" not in error_msg
    assert [role.id for role in roles] == [VERIFIED_ID]


def test_distinct_resident_role_still_granted(monkeypatch) -> None:
    """Guilds that DO configure a separate resident role keep getting it."""
    _config_without_globals(
        monkeypatch,
        {
            "verified_role_id": str(VERIFIED_ID),
            "resident_role_id": str(DISTINCT_RESIDENT_ID),
            "unverified_role_id": str(UNVERIFIED_ID),
        },
    )
    guild = _StubGuild(
        {
            VERIFIED_ID: _StubRole(VERIFIED_ID, "Verified"),
            DISTINCT_RESIDENT_ID: _StubRole(DISTINCT_RESIDENT_ID, "Resident"),
        }
    )
    can_assign, error_msg, roles = asyncio.run(
        transcripts.check_bot_can_assign_roles(guild)
    )
    assert can_assign is True, error_msg
    assert [role.id for role in roles] == [VERIFIED_ID, DISTINCT_RESIDENT_ID]


def test_verified_missing_still_blocks_without_naming_resident(monkeypatch) -> None:
    _config_without_globals(monkeypatch, {"unverified_role_id": str(UNVERIFIED_ID)})
    guild = _StubGuild({})
    can_assign, error_msg, roles = asyncio.run(
        transcripts.check_bot_can_assign_roles(guild)
    )
    assert can_assign is False
    assert "Verified" in error_msg
    assert "Resident" not in error_msg
    assert roles == []


def test_service_role_id_helper_resolves_per_guild_config(monkeypatch) -> None:
    monkeypatch.setattr(
        role_truth,
        "get_guild_role_config",
        lambda guild_id: {"unverified_role_id": str(UNVERIFIED_ID)},
    )
    role_truth.clear_cache()
    guild = SimpleNamespace(id=GUILD_ID)
    resolved = verification_service._guild_config_role_id(
        guild, "unverified_role_id", 0
    )
    assert resolved == UNVERIFIED_ID
    fallback = verification_service._guild_config_role_id(
        guild, "verified_role_id", 4242
    )
    assert fallback == 4242


def test_service_approval_path_uses_per_guild_unverified_role() -> None:
    src = (ROOT / "stoney_verify" / "verification_new" / "service.py").read_text()
    apply_section = src.split("async def _apply_verified_roles(", 1)[1]
    apply_section = apply_section.split("async def ", 1)[0]
    assert '_guild_config_role_id(member.guild, "unverified_role_id"' in apply_section
    remove_section = src.split("async def _remove_unverified_role_if_present(", 1)[1]
    remove_section = remove_section.split("def _member_has_any_role", 1)[0]
    assert '_guild_config_role_id(member.guild, "unverified_role_id"' in remove_section


def test_worker_posts_panel_on_approval_failure() -> None:
    src = (ROOT / "stoney_verify" / "workers" / "bot_command_worker.py").read_text()
    branch = src.split('action == "record_provider_verification_result"', 1)[1]
    branch = branch.split('action == "repost_verify_ui"', 1)[0]
    failure_at = branch.index('"provider_approval_failed"')
    failure_block = branch[:failure_at]
    # A panel call carrying the approval error must run before the
    # failure return, not only on the success path below it.
    assert "approval_error=" in failure_block
    assert failure_block.rindex("post_provider_verification_result_panel(") > failure_block.index(
        "is_duplicate_result(service_result)"
    )


def test_approved_embed_with_approval_error_names_staff_action() -> None:
    embed = transcripts.build_provider_result_embed(
        member_mention="<@333>",
        provider="didit",
        result="approved",
        over_21=True,
        decided_at="2026-12-02T02:35:08Z",
        session_ref="sess_test_123",
        approval_error="Cannot assign roles: Missing roles",
    )
    blob = repr(embed.to_dict())
    assert "Cannot assign roles" in blob
    assert "staff" in blob.lower()


def _custom_ids(view) -> set[str]:
    return {
        str(getattr(item, "custom_id", "") or "")
        for item in getattr(view, "children", [])
    }


def test_approved_view_carries_role_choice_entry_point() -> None:
    view = transcripts.ProviderVerificationApprovedView()
    assert "sv:verify:provider:choose_roles" in _custom_ids(view)


def test_declined_view_has_no_role_choice_entry_point() -> None:
    view = transcripts.ProviderVerificationResultView()
    ids = _custom_ids(view)
    assert "sv:verify:provider:retry" in ids
    assert "sv:verify:provider:appeal" in ids
    assert "sv:verify:provider:choose_roles" not in ids


def test_approved_panel_wiring_and_registration() -> None:
    src = (ROOT / "stoney_verify" / "transcripts.py").read_text()
    panel = src.split("async def post_provider_verification_result_panel(", 1)[1]
    panel = panel.split("# ============================================================\n# Open ticket actions view", 1)[0]
    assert "ProviderVerificationApprovedView()" in panel
    assert '("provider_result_approved", ProviderVerificationApprovedView)' in src
    # The role-choice button must launch the existing Roles & Profiles
    # center, not a parallel selector built in transcripts.
    assert "open_roles_profiles_center" in src
