from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from stoney_verify import events, modlog
from stoney_verify.startup_guards import member_lifecycle_router_guard as router

ROOT = Path(__file__).resolve().parents[1]
EVENTS_SRC = (ROOT / "stoney_verify" / "events.py").read_text(encoding="utf-8")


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
    """Historical-case shape: a 40-day member with two roles who leaves."""

    def __init__(self) -> None:
        now = datetime.now(timezone.utc)
        self.id = 123
        self.mention = "<@123>"
        self.name = "member"
        self.display_name = "Member Display"
        self.created_at = now - timedelta(days=400)
        self.joined_at = now - timedelta(days=40)
        self.bot = False
        self.display_avatar = FakeAvatar()
        self.roles = [
            FakeRole(10, "Member", 1),
            FakeRole(20, "Trusted", 2),
        ]
        self.guild = SimpleNamespace(id=777, member_count=321)

    def __str__(self) -> str:
        return "member#0001"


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
                    "Entry method: **invite**\nPrior warnings: **2**",
                    False,
                ),
            ]
        )

    monkeypatch.setattr(modlog, "_build_member_context_fields", context)


def _stub_audit(monkeypatch, *, kick=None, ban=None):
    async def find_kick(_guild, _user_id):
        return kick

    async def find_ban(_guild, _user_id):
        return ban

    monkeypatch.setattr(modlog, "_audit_find_recent_kick", find_kick)
    monkeypatch.setattr(modlog, "_audit_find_recent_ban", find_ban)


# ---------------------------------------------------------------
# (a) The detail fields carry everything the mod log record had
# ---------------------------------------------------------------


def test_leave_detail_fields_carry_classification_roles_and_context(monkeypatch):
    member = FakeMember()
    _stub_context(monkeypatch)
    _stub_audit(monkeypatch)

    fields = asyncio.run(modlog.build_member_leave_detail_fields(member.guild, member))
    by_name = {name: value for name, value, _inline in fields}

    assert [name for name, _value, _inline in fields][:2] == [
        "Exit Classification",
        "Roles At Exit",
    ]
    assert "Voluntary/ordinary leave" in by_name["Exit Classification"]
    assert "Trusted" in by_name["Roles At Exit"]
    assert "Member" in by_name["Roles At Exit"]
    assert by_name["Assessment"] == "Status: **LOW CONCERN**"
    assert "Prior warnings: **2**" in by_name["Relevant Context"]


def test_leave_detail_fields_classify_kick_and_ban(monkeypatch):
    member = FakeMember()
    _stub_context(monkeypatch, fields=[])

    _stub_audit(monkeypatch, kick=SimpleNamespace(id=1))
    fields = asyncio.run(modlog.build_member_leave_detail_fields(member.guild, member))
    assert "Removed by staff (kick)" in fields[0][1]

    _stub_audit(monkeypatch, ban=SimpleNamespace(id=2))
    fields = asyncio.run(modlog.build_member_leave_detail_fields(member.guild, member))
    assert "Removed by staff (ban)" in fields[0][1]


def test_lifecycle_leave_post_is_enriched_end_to_end(monkeypatch):
    member = FakeMember()
    _stub_context(monkeypatch)
    _stub_audit(monkeypatch)

    embed = router._member_lifecycle_embed(member, joined=False)
    asyncio.run(router._enrich_leave_embed(member, embed))
    fields = _field_map(embed)

    assert embed.title == "🍂 Member Left"
    # Pre-existing lifecycle fields are untouched.
    assert "Account Created" in fields
    assert "Server Membership" in fields
    assert "Profile" in fields
    # Folded-in detail fields are all present.
    assert "Voluntary/ordinary leave" in fields["Exit Classification"]
    assert "Trusted" in fields["Roles At Exit"]
    assert "Member" in fields["Roles At Exit"]
    assert fields["Assessment"] == "Status: **LOW CONCERN**"
    assert "Prior warnings: **2**" in fields["Relevant Context"]
    # Joined line now carries the relative-time variant, like the old record.
    assert "<t:" in fields["Server Membership"]


# ---------------------------------------------------------------
# (b)/(c) The mod log leave post is suppressed only with a lifecycle log
# ---------------------------------------------------------------


def test_leave_decision_truth_table():
    assert (
        events._should_post_leave_to_modlog(lifecycle_log_configured=True)
        is False
    )
    assert (
        events._should_post_leave_to_modlog(lifecycle_log_configured=False)
        is True
    )


def test_leave_gate_wiring_in_on_member_remove():
    start = EVENTS_SRC.index("async def on_member_remove(member: discord.Member):")
    end = EVENTS_SRC.index("@bot.event\nasync def on_member_update", start)
    leave_source = EVENTS_SRC[start:end]

    assert "_should_post_leave_to_modlog(" in leave_source
    assert "_lifecycle_join_log_configured(gid)" in leave_source
    assert "Skipped duplicate modlog leave post" in leave_source
    # The old detailed builder remains for guilds without a lifecycle log.
    assert "await build_member_leave_embed(guild, member)" in leave_source
    assert 'event_key=f"member_leave:{member.id}"' in leave_source
    # Kick/ban single-pathing is untouched and still runs before the gate.
    assert leave_source.index("maybe_log_recent_kick") < leave_source.index(
        "_should_post_leave_to_modlog("
    )
    assert leave_source.index("suppress_leave_for_ban") < leave_source.index(
        "_should_post_leave_to_modlog("
    )


def test_router_enriches_leave_posts_in_the_leave_branch():
    send_source = Path(router.__file__).read_text(encoding="utf-8")
    # Leave enrichment still runs, in the non-join branch (join posts are
    # enriched separately — see test_modlog_join_enrichment_behavior.py).
    assert "await _enrich_leave_embed(member, embed)" in send_source
    assert "await _enrich_join_embed(member, embed)" in send_source


# ---------------------------------------------------------------
# (d) Replay: a historical leave renders with no field missing
# ---------------------------------------------------------------


def test_replay_historical_leave_matches_old_modlog_record(monkeypatch):
    member = FakeMember()
    _stub_context(monkeypatch)
    _stub_audit(monkeypatch)

    old_embed = asyncio.run(modlog.build_member_leave_embed(member.guild, member))
    old_fields = _field_map(old_embed)

    new_embed = router._member_lifecycle_embed(member, joined=False)
    asyncio.run(router._enrich_leave_embed(member, new_embed))
    new_fields = _field_map(new_embed)

    # Every old field is either folded into the lifecycle post verbatim or
    # is one of the two whose data the lifecycle post already carries in
    # its own shape (User -> description/Profile, Account & Membership ->
    # Account Created/Server Membership).
    carried_elsewhere = {"User", "Account & Membership"}
    for name in old_fields:
        assert name in new_fields or name in carried_elsewhere, name

    for name in (
        "Exit Classification",
        "Roles At Exit",
        "Assessment",
        "Relevant Context",
    ):
        assert new_fields[name] == old_fields[name], name

    assert "400" in new_fields["Account Created"]
    assert "40" in new_fields["Server Membership"]
    assert "321" in new_fields["Members"]
