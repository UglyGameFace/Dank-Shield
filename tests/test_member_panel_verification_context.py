from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from stoney_verify.commands_ext import member_role_browser_actions as actions


def _role(name: str, *, default: bool = False) -> SimpleNamespace:
    return SimpleNamespace(mention=f"@{name}", is_default=lambda: default)


def _member(*, role_count: int = 3) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    roles = [_role("everyone", default=True)] + [_role(f"r{i}") for i in range(role_count)]
    return SimpleNamespace(
        id=42,
        mention="<@42>",
        bot=False,
        name="mellowjay",
        display_name="mellowjay",
        nick="Jay",
        color=SimpleNamespace(value=0),
        display_avatar=SimpleNamespace(url="https://cdn.example/avatar.png"),
        joined_at=now - timedelta(days=3),
        created_at=now - timedelta(days=14),
        timed_out_until=None,
        is_timed_out=lambda: False,
        roles=roles,
        top_role=roles[-1],
        guild=SimpleNamespace(id=99),
    )


def _field(embed, name: str) -> str:
    for field in embed.fields:
        if field.name == name:
            return str(field.value)
    raise AssertionError(f"field {name!r} missing from {[f.name for f in embed.fields]}")


def _context(row=None, events=None, *, lookup_failed: bool = False) -> dict:
    return {"member_row": row, "events": events or [], "lookup_failed": lookup_failed}


def _provider_event(provider: str) -> dict:
    return {
        "event_type": "provider_verification_result",
        "actor_name": f"system:provider:{provider}",
        "created_at": "2026-12-01T10:00:00+00:00",
        "metadata": {
            "provider": provider,
            "result": "approved",
            "over_21": True,
            "session_ref": "sess-1234567890abcdef",
            "decided_at": "2026-12-01T09:59:00+00:00",
            "source": "provider_webhook",
        },
    }


def _approval_event() -> dict:
    return {
        "event_type": "verification_approved",
        "actor_name": "StaffSam",
        "created_at": "2026-12-01T10:05:00+00:00",
        "metadata": {"channel_id": "555"},
    }


def test_didit_provider_member_shows_provider_and_actor() -> None:
    row = {
        "has_verified_role": True,
        "role_state": "verified_ok",
        "verification_source": "ticket_staff_approval",
        "approved_by": "0",
        "approved_by_name": "system:provider:didit",
        "verification_ticket_id": "555",
        "updated_at": "2026-12-01T10:05:00+00:00",
    }
    embed = actions.member_detail_embed(
        _member(), None, context=_context(row, [_provider_event("didit"), _approval_event()])
    )
    verification = _field(embed, "Verification")
    assert "**Status:** Verified" in verification
    assert "Didit (ID provider)" in verification
    assert "Didit (automated ID check)" in verification
    assert "<#555>" in verification
    assert "21+: Yes" in verification
    assert "Result: approved" in verification


def test_shufti_provider_member_shows_provider() -> None:
    row = {
        "has_verified_role": True,
        "role_state": "verified_ok",
        "verification_source": "",
        "approved_by": "0",
        "approved_by_name": "system:provider:shufti",
    }
    embed = actions.member_detail_embed(
        _member(), None, context=_context(row, [_provider_event("shufti")])
    )
    verification = _field(embed, "Verification")
    assert "Shufti (ID provider)" in verification
    assert "Shufti (automated ID check)" in verification


def test_staff_appeal_member_shows_manual_review_and_staff_name() -> None:
    row = {
        "has_verified_role": True,
        "role_state": "verified_ok",
        "verification_source": "staff_appeal",
        "approved_by": "777",
        "approved_by_name": "StaffSam",
        "approval_reason": "APPROVED (STAFF APPEAL)",
        "verification_ticket_id": "555",
    }
    embed = actions.member_detail_embed(
        _member(), None, context=_context(row, [_approval_event()])
    )
    verification = _field(embed, "Verification")
    assert "Manual staff ID review (staff appeal)" in verification
    assert "StaffSam (<@777>)" in verification
    assert "<#555>" in verification


def test_ticket_staff_approval_member() -> None:
    row = {
        "has_verified_role": True,
        "role_state": "verified_ok",
        "verification_source": "ticket_staff_approval",
        "approved_by": "888",
        "approved_by_name": "TicketMod",
    }
    embed = actions.member_detail_embed(_member(), None, context=_context(row, []))
    verification = _field(embed, "Verification")
    assert "Staff approval in ticket" in verification
    assert "TicketMod (<@888>)" in verification


def test_denied_member_shows_last_decision() -> None:
    row = {
        "has_unverified": True,
        "role_state": "unverified_only",
        "verification_source": "ticket_staff_denial",
        "approved_by": "888",
        "approved_by_name": "TicketMod",
    }
    embed = actions.member_detail_embed(_member(), None, context=_context(row, []))
    verification = _field(embed, "Verification")
    assert "**Status:** Pending Verification" in verification
    assert "**Last decision:** Staff denial in ticket" in verification


def test_no_db_row_shows_not_recorded_and_keeps_status_and_roles() -> None:
    embed = actions.member_detail_embed(_member(), None, context=_context(None, []))
    verification = _field(embed, "Verification")
    assert "**Method:** Not recorded" in verification
    assert "**Verified by:** Not recorded" in verification
    names = [field.name for field in embed.fields]
    assert "Roles (3)" in names
    assert "Joined " in embed.description


def test_empty_verification_fields_show_not_recorded() -> None:
    row = {"has_unverified": True, "role_state": "unverified_only"}
    embed = actions.member_detail_embed(_member(), None, context=_context(row, []))
    verification = _field(embed, "Verification")
    assert "**Method:** Not recorded" in verification
    assert "**Verified by:** Not recorded" in verification


def test_lookup_failure_degrades_without_blocking_panel() -> None:
    embed = actions.member_detail_embed(
        _member(), None, context=_context(None, [], lookup_failed=True)
    )
    verification = _field(embed, "Verification")
    assert "lookup unavailable" in verification
    assert "Roles (3)" in [field.name for field in embed.fields]


def test_member_details_and_entry_fields_render() -> None:
    row = {
        "has_verified_role": True,
        "role_state": "verified_ok",
        "verification_source": "staff_appeal",
        "approved_by": "777",
        "approved_by_name": "StaffSam",
        "nickname": "Jay",
        "times_joined": 2,
        "times_left": 1,
        "first_seen_at": "2026-09-01T10:00:00+00:00",
        "last_seen_at": "2026-12-01T10:00:00+00:00",
        "previous_usernames": ["oldjay"],
        "entry_method": "invite",
        "invite_code": "stoners42",
        "invited_by": "777",
        "invited_by_name": "StaffSam",
        "vouched_by_name": "VouchPal",
    }
    embed = actions.member_detail_embed(_member(), None, context=_context(row, []))
    details = _field(embed, "Member details")
    assert "**Username:** `mellowjay`" in details
    assert "**Nickname:** Jay" in details
    assert "**Joins:** 2 joined · 1 left" in details
    assert "oldjay" in details
    assert "Invite: `stoners42`" in details
    assert "Invited by: StaffSam (<@777>)" in details
    assert "Vouched by: VouchPal" in details


def test_long_content_stays_within_discord_limits() -> None:
    row = {
        "has_verified_role": True,
        "role_state": "verified_ok",
        "verification_source": "staff_appeal",
        "approved_by": "777",
        "approved_by_name": "StaffSam",
        "approval_reason": "x" * 900,
        "previous_usernames": ["name" * 60] * 12,
        "previous_display_names": ["display" * 60] * 12,
        "entry_method": "invite",
    }
    embed = actions.member_detail_embed(
        _member(role_count=30),
        SimpleNamespace(mention="@Mods"),
        context=_context(row, [_provider_event("didit")]),
    )
    assert len(embed.fields) <= 4, "mobile guardrail: at most four fields"
    for field in embed.fields:
        assert len(str(field.value)) <= 1024
    assert len(embed) <= 6000
