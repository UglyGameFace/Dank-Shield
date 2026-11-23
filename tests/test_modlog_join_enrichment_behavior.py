from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from stoney_verify import events, modlog
from stoney_verify.startup_guards import member_lifecycle_router_guard as router

ROOT = Path(__file__).resolve().parents[1]
EVENTS_SRC = (ROOT / "stoney_verify" / "events.py").read_text(encoding="utf-8")
ROUTER_SRC = Path(router.__file__).read_text(encoding="utf-8")


class FakeAvatar:
    url = "https://example.invalid/avatar.png"


class FakeRole:
    def __init__(self, role_id: int, name: str, position: int) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.mention = f"<@&{role_id}>"

    def is_default(self) -> bool:
        return False


class FakeMember:
    """Joining member carrying the roles present when the join post builds."""

    def __init__(self, roles=None) -> None:
        now = datetime.now(timezone.utc)
        self.id = 456
        self.mention = "<@456>"
        self.name = "joiner"
        self.display_name = "Joiner Display"
        self.created_at = now - timedelta(days=400)
        self.joined_at = now
        self.bot = False
        self.display_avatar = FakeAvatar()
        self.roles = (
            list(roles)
            if roles is not None
            else [FakeRole(30, "Unverified", 1), FakeRole(10, "Member", 2)]
        )
        self.guild = SimpleNamespace(id=777, member_count=322)

    def __str__(self) -> str:
        return "joiner#0001"


def _field_map(embed):
    return {str(field.name): str(field.value) for field in embed.fields}


def _stub_context(monkeypatch, fields=None):
    async def context(_guild, _member):
        return list(
            fields
            if fields is not None
            else [
                ("Assessment", "Status: **LOW CONCERN**", False),
                (
                    "Relevant Context",
                    "Entry method: **invite**\nInvite: `discord.gg/test`\nPrior warnings: **2**",
                    False,
                ),
            ]
        )

    monkeypatch.setattr(modlog, "_build_member_context_fields", context)


def _stub_audit(monkeypatch):
    async def find_none(_guild, _user_id):
        return None

    monkeypatch.setattr(modlog, "_audit_find_recent_kick", find_none)
    monkeypatch.setattr(modlog, "_audit_find_recent_ban", find_none)


# ---------------------------------------------------------------
# (a) The join detail fields carry roles + the shared context
# ---------------------------------------------------------------


def test_join_detail_fields_carry_roles_and_shared_context(monkeypatch):
    member = FakeMember()
    _stub_context(monkeypatch)

    fields = asyncio.run(modlog.build_member_join_detail_fields(member.guild, member))
    by_name = {name: value for name, value, _inline in fields}

    assert fields[0][0] == "Roles At Join"
    assert "Unverified" in by_name["Roles At Join"]
    assert "Member" in by_name["Roles At Join"]
    # The context fields are the shared builder's output, verbatim.
    assert by_name["Assessment"] == "Status: **LOW CONCERN**"
    assert "Entry method: **invite**" in by_name["Relevant Context"]
    assert "Prior warnings: **2**" in by_name["Relevant Context"]


def test_join_detail_fields_pass_identity_links_through(monkeypatch):
    member = FakeMember()
    _stub_context(
        monkeypatch,
        fields=[
            ("Assessment", "Status: **POSSIBLE ALT LINK — REVIEW**", False),
            ("Relevant Context", "Account age: **5 year(s)**", False),
            ("Identity Links", "Proof match: `123`", False),
        ],
    )

    fields = asyncio.run(modlog.build_member_join_detail_fields(member.guild, member))
    by_name = {name: value for name, value, _inline in fields}
    assert by_name["Identity Links"] == "Proof match: `123`"


def test_join_detail_fields_with_no_roles(monkeypatch):
    member = FakeMember(roles=[])
    _stub_context(monkeypatch, fields=[])

    fields = asyncio.run(modlog.build_member_join_detail_fields(member.guild, member))
    assert fields == [("Roles At Join", "No non-default roles.", False)]


def test_lifecycle_join_post_is_enriched_end_to_end(monkeypatch):
    member = FakeMember()
    _stub_context(monkeypatch)

    embed = router._member_lifecycle_embed(member, joined=True)
    asyncio.run(router._enrich_join_embed(member, embed))
    fields = _field_map(embed)

    assert embed.title == "🌿 Member Joined"
    # Pre-existing lifecycle fields are untouched.
    assert "Account Created" in fields
    assert "Profile" in fields
    assert "Members" in fields
    # Enrichment fields are all present.
    assert "Unverified" in fields["Roles At Join"]
    assert fields["Assessment"] == "Status: **LOW CONCERN**"
    assert "Entry method: **invite**" in fields["Relevant Context"]


def test_join_enrichment_failure_never_blocks_the_post(monkeypatch):
    member = FakeMember()

    async def boom(_guild, _member):
        raise RuntimeError("db down")

    monkeypatch.setattr(modlog, "build_member_join_detail_fields", boom)

    embed = router._member_lifecycle_embed(member, joined=True)
    asyncio.run(router._enrich_join_embed(member, embed))
    fields = _field_map(embed)
    assert "Account Created" in fields
    assert "Assessment" not in fields


# ---------------------------------------------------------------
# Replay: the join post shows the same stored-field values the
# leave post later shows for the same member and stored context
# ---------------------------------------------------------------


def test_replay_join_and_leave_render_same_stored_fields(monkeypatch):
    member = FakeMember()
    _stub_context(monkeypatch)
    _stub_audit(monkeypatch)

    join_embed = router._member_lifecycle_embed(member, joined=True)
    asyncio.run(router._enrich_join_embed(member, join_embed))
    join_fields = _field_map(join_embed)

    leave_embed = router._member_lifecycle_embed(member, joined=False)
    asyncio.run(router._enrich_leave_embed(member, leave_embed))
    leave_fields = _field_map(leave_embed)

    for name in ("Assessment", "Relevant Context"):
        assert join_fields[name] == leave_fields[name], name
    # Same roles, rendered identically — only the field label differs.
    assert join_fields["Roles At Join"] == leave_fields["Roles At Exit"]


# ---------------------------------------------------------------
# Single-post rule (PR #904) is unchanged by the enrichment
# ---------------------------------------------------------------


def test_join_gate_truth_table_unchanged():
    # Routine join + lifecycle log -> no mod log post (single staff home).
    assert (
        events._should_post_join_to_modlog(
            review_alert=False, lifecycle_log_configured=True
        )
        is False
    )
    # Security-review joins keep their mod log alert.
    assert (
        events._should_post_join_to_modlog(
            review_alert=True, lifecycle_log_configured=True
        )
        is True
    )
    # Guilds without a lifecycle log keep the old behavior.
    assert (
        events._should_post_join_to_modlog(
            review_alert=False, lifecycle_log_configured=False
        )
        is True
    )


def test_join_gate_wiring_still_in_on_member_join():
    start = EVENTS_SRC.index("async def on_member_join(member: discord.Member):")
    end = EVENTS_SRC.index("@bot.event\nasync def on_member_remove", start)
    join_source = EVENTS_SRC[start:end]
    assert "_should_post_join_to_modlog(" in join_source
    assert "Skipped duplicate modlog join post" in join_source


def test_router_enriches_join_posts_in_the_join_branch():
    assert "if joined:" in ROUTER_SRC
    assert "await _enrich_join_embed(member, embed)" in ROUTER_SRC
    assert "await _enrich_leave_embed(member, embed)" in ROUTER_SRC
