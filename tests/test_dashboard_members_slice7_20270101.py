"""Dashboard revamp Slice 7 (2027-01-01): members bot commands.

Member information used to be scattered — Home deep-linked into the
tickets workspace's #members tab, verification reads lived on the
Verification page, quarantine on Protection, XP on Engagement. These
tests prove:

- the roster snapshot is built from the guild's cached member list,
  enriched with bulk XP (leveling Postgres), quarantine state
  (security-depth store) and warning counts, with search / filters /
  pagination applied over the enriched rows;
- a store outage degrades only its own field (XP unavailable keeps
  the roster; quarantine unavailable is reported, never faked as
  "nobody held");
- an empty cache in a non-empty guild reports roster_unavailable
  instead of an empty roster, and an unchunked guild is chunked
  first (the live cache held 1 of 220 members before this fix),
  with a still-partial roster flagged roster_partial;
- the detail view assembles verification (role state + latest ID
  result + latest staff decision), leveling (row + rank), the
  quarantine save, warnings and member_events history — and falls
  back to the last-synced row for a departed member;
- both commands dispatch through the bot-command worker.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import members_dashboard as md
from stoney_verify.leveling_service import LevelingUnavailable
from stoney_verify.services import security_depth_service as qstore
from stoney_verify.workers import bot_command_worker as worker

GID = 1514374173517152418  # The 420 Lobby
VERIFIED_ROLE = 111
UNVERIFIED_ROLE = 222
STAFF_ROLE = 333


def run(coro):
    return asyncio.run(coro)


def _dt(year, month, day):
    return datetime(year, month, day, tzinfo=timezone.utc)


class FakeRole:
    def __init__(self, role_id: int, name: str, position: int = 0):
        self.id = role_id
        self.name = name
        self.position = position


class FakeMember:
    def __init__(self, guild, user_id: int, name: str, roles=(), joined=None, bot=False):
        self.id = user_id
        self.name = name
        self.display_name = name
        self.bot = bot
        self.guild = guild
        self.roles = [FakeRole(GID, "@everyone", 0), *roles]
        self.joined_at = joined
        self.created_at = _dt(2020, 1, 1)
        self.display_avatar = SimpleNamespace(url=f"https://cdn.example/{user_id}.png")


class FakeGuild:
    def __init__(self, members=()):
        self.id = GID
        self.name = "The 420 Lobby"
        self._roles = {
            VERIFIED_ROLE: FakeRole(VERIFIED_ROLE, "Verified 21+", 10),
            UNVERIFIED_ROLE: FakeRole(UNVERIFIED_ROLE, "Unverified", 5),
            STAFF_ROLE: FakeRole(STAFF_ROLE, "Staff", 20),
        }
        self.roles = [FakeRole(GID, "@everyone", 0), *self._roles.values()]
        self._members = {int(m.id): m for m in members}
        self.members = list(members)
        self.member_count = len(members)

    def get_member(self, user_id: int):
        return self._members.get(int(user_id))

    async def fetch_member(self, user_id: int):
        member = self._members.get(int(user_id))
        if member is None:
            raise LookupError("unknown member")
        return member

    def get_role(self, role_id: int):
        return self._roles.get(int(role_id))


class UnchunkedGuild(FakeGuild):
    """The live condition measured 2027-01-01: the bot runs with
    chunk_guilds_at_startup=False, so its cache held only the bot
    itself (1 of 220 members) until something chunked the guild."""

    chunked = False

    def __init__(self, cached, full):
        super().__init__(cached)
        self._full = list(full)
        self.chunk_calls = 0

    async def chunk(self, *, cache=True):
        self.chunk_calls += 1
        self.members = list(self._full)
        self._members = {int(m.id): m for m in self._full}
        self.chunked = True
        return list(self._full)


def _guild() -> FakeGuild:
    guild = FakeGuild()
    verified = guild._roles[VERIFIED_ROLE]
    unverified = guild._roles[UNVERIFIED_ROLE]
    staff = guild._roles[STAFF_ROLE]
    members = [
        FakeMember(guild, 1001, "sage", roles=(staff, verified), joined=_dt(2024, 8, 1)),
        FakeMember(guild, 1002, "rowan", roles=(verified,), joined=_dt(2024, 9, 1)),
        FakeMember(guild, 1003, "juniper", roles=(unverified,), joined=_dt(2025, 1, 1)),
        FakeMember(guild, 1004, "clover", roles=(verified,), joined=_dt(2025, 3, 1)),
    ]
    guild._members = {int(m.id): m for m in members}
    guild.members = members
    guild.member_count = len(members)
    return guild


@pytest.fixture
def wired(monkeypatch):
    """Config + store fakes shared by the snapshot/detail tests."""
    config = {
        "verified_role_id": str(VERIFIED_ROLE),
        "unverified_role_id": str(UNVERIFIED_ROLE),
    }

    async def fake_config(guild_id):
        return dict(config)

    monkeypatch.setattr(md, "get_guild_config", fake_config)

    async def fake_xp(guild_id, user_ids):
        return {1001: 5000, 1002: 1200, 1004: 300}

    monkeypatch.setattr(md, "xp_rows_for_users", fake_xp)
    monkeypatch.setattr(
        qstore,
        "list_quarantine_sync",
        lambda guild_id, limit=100: [
            {
                "user_id": 1004,
                "role_ids": [VERIFIED_ROLE],
                "reason": "Anti-nuke containment",
                "created_at": _dt(2026, 12, 30),
            }
        ],
    )
    monkeypatch.setattr(md, "_warn_counts_sync", lambda guild_id: {1002: 1, 1004: 2})
    return config


def test_snapshot_roster_enriched_and_sorted(wired):
    result = run(md.build_members_snapshot(_guild()))
    assert result["status"] == "ok"
    assert result["member_count"] == 4
    assert result["counts"] == {"total": 4, "verified": 3, "unverified": 1, "quarantined": 1, "online": None}
    assert result["presence_available"] is False
    names = [row["name"] for row in result["members"]]
    assert names == ["sage", "rowan", "clover", "juniper"]  # XP desc, no-XP last
    sage = result["members"][0]
    assert sage["level"] == md.level_progress(5000)[0]
    assert sage["roles"][0]["name"] == "Staff"  # highest position first
    assert sage["verified"] is True
    juniper = result["members"][-1]
    assert juniper["xp"] is None and juniper["level"] is None
    assert juniper["has_unverified_role"] is True
    clover = next(row for row in result["members"] if row["name"] == "clover")
    assert clover["quarantined"] is True
    assert clover["warns"] == 2
    assert result["xp_available"] is True
    assert result["quarantine_available"] is True
    assert result["warns_available"] is True


def test_snapshot_filters_and_search(wired):
    guild = _guild()
    verified = run(md.build_members_snapshot(guild, filter="verified"))
    assert verified["total_filtered"] == 3
    assert all(row["verified"] for row in verified["members"])

    unverified = run(md.build_members_snapshot(guild, filter="unverified"))
    assert [row["name"] for row in unverified["members"]] == ["juniper"]

    held = run(md.build_members_snapshot(guild, filter="quarantined"))
    assert [row["name"] for row in held["members"]] == ["clover"]

    by_role = run(md.build_members_snapshot(guild, filter="role", role_id=STAFF_ROLE))
    assert [row["name"] for row in by_role["members"]] == ["sage"]

    by_name = run(md.build_members_snapshot(guild, search="ROW"))
    assert [row["name"] for row in by_name["members"]] == ["rowan"]

    by_id = run(md.build_members_snapshot(guild, search="1003"))
    assert [row["name"] for row in by_id["members"]] == ["juniper"]


def _guild_with_neither_role_members() -> FakeGuild:
    """The real Lobby population the original fixture missed: members
    (and a bot) holding NEITHER the verified nor the Unverified role.
    Under the old arithmetic (unverified = total - verified) they were
    counted as unverified — 49 dashboard vs 17 actual role holders in
    Discord, measured live 2027-01-01."""
    guild = _guild()
    members = list(guild.members) + [
        FakeMember(guild, 1005, "longtimer", roles=(), joined=_dt(2023, 5, 1)),
        FakeMember(guild, 1006, "helperbot", roles=(), joined=_dt(2024, 1, 1), bot=True),
    ]
    guild._members = {int(m.id): m for m in members}
    guild.members = members
    guild.member_count = len(members)
    return guild


def test_snapshot_unverified_counts_only_unverified_role_holders(wired):
    result = run(md.build_members_snapshot(_guild_with_neither_role_members()))
    assert result["status"] == "ok"
    # 6 total, 3 verified, and unverified is ONLY juniper (the one
    # member actually holding the Unverified role) — not 6 - 3 = 3.
    assert result["counts"] == {"total": 6, "verified": 3, "unverified": 1, "quarantined": 1, "online": None}

    unverified = run(
        md.build_members_snapshot(_guild_with_neither_role_members(), filter="unverified")
    )
    assert [row["name"] for row in unverified["members"]] == ["juniper"]


def test_snapshot_pagination(wired):
    guild = _guild()
    page1 = run(md.build_members_snapshot(guild, page=1, page_size=10))
    # page_size clamps to the 10 minimum; 4 members fit on one page
    assert page1["page_count"] == 1 and len(page1["members"]) == 4
    page2 = run(md.build_members_snapshot(guild, page=9, page_size=10))
    assert page2["page"] == 1  # out-of-range page clamps to the last page


def test_snapshot_xp_outage_degrades_only_xp(wired, monkeypatch):
    async def boom(guild_id, user_ids):
        raise LevelingUnavailable("down")

    monkeypatch.setattr(md, "xp_rows_for_users", boom)
    result = run(md.build_members_snapshot(_guild()))
    assert result["status"] == "ok"
    assert result["xp_available"] is False
    assert all(row["xp"] is None for row in result["members"])


def test_snapshot_quarantine_outage_is_reported(wired, monkeypatch):
    def boom(guild_id, limit=100):
        raise qstore.QuarantineUnavailable("down")

    monkeypatch.setattr(qstore, "list_quarantine_sync", boom)
    result = run(md.build_members_snapshot(_guild()))
    assert result["status"] == "ok"
    assert result["quarantine_available"] is False
    assert result["counts"]["quarantined"] == 0  # unknown, but flagged unavailable


def test_snapshot_warns_outage_marks_counts_null(wired, monkeypatch):
    monkeypatch.setattr(md, "_warn_counts_sync", lambda guild_id: None)
    result = run(md.build_members_snapshot(_guild()))
    assert result["warns_available"] is False
    assert all(row["warns"] is None for row in result["members"])


def test_snapshot_empty_cache_in_nonempty_guild(wired):
    guild = _guild()
    guild.members = []
    guild.member_count = 216
    result = run(md.build_members_snapshot(guild))
    assert result["status"] == "roster_unavailable"
    assert result["member_count"] == 216


def test_snapshot_chunks_an_unchunked_guild_before_reading_the_roster(wired):
    # Regression for the first live exercise of this slice: the cache
    # held only the bot (1 of 220 in The 420 Lobby). The snapshot must
    # chunk — the bot's own member-sync path — and serve the real
    # roster, flagged partial while Discord's count is still higher.
    full = _guild()
    bot_only = FakeMember(full, 900, "Dank Shield", bot=True)
    guild = UnchunkedGuild([bot_only], full.members)
    guild.member_count = 220
    result = run(md.build_members_snapshot(guild))
    assert guild.chunk_calls == 1
    assert result["status"] == "ok"
    assert result["roster_count"] == 4
    assert result["member_count"] == 220
    assert result["roster_partial"] is True
    assert result["counts"]["total"] == 4


def test_snapshot_complete_roster_is_not_partial(wired):
    result = run(md.build_members_snapshot(_guild()))
    assert result["roster_partial"] is False


def test_snapshot_config_unavailable(wired, monkeypatch):
    async def boom(guild_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(md, "get_guild_config", boom)
    result = run(md.build_members_snapshot(_guild()))
    assert result["status"] == "storage_unavailable"


def _wire_detail(monkeypatch):
    monkeypatch.setattr(
        md,
        "_member_id_result_sync",
        lambda gid, uid: {
            "found": True,
            "result": "approved",
            "passed": True,
            "provider": "didit",
            "decided_at": "2026-12-20T00:00:00+00:00",
        },
    )
    monkeypatch.setattr(
        md,
        "_member_last_decision_sync",
        lambda gid, uid: {"found": True, "decision": "APPROVED", "decided_at": "2026-12-20T01:00:00+00:00"},
    )
    monkeypatch.setattr(
        md,
        "_member_warns_sync",
        lambda gid, uid: [{"reason": "Spam — issued by Staff", "created_at": "2026-12-01T00:00:00+00:00"}],
    )
    monkeypatch.setattr(
        md,
        "_member_history_sync",
        lambda gid, uid: [
            {"event_type": "member_joined", "title": "Joined the server", "created_at": "2024-09-01T00:00:00+00:00"}
        ],
    )

    async def fake_get_member(guild_id, user_id):
        return {"xp": 1200, "opted_out": False}

    async def fake_rank(guild_id, user_id):
        return 2

    monkeypatch.setattr(md, "get_member", fake_get_member)
    monkeypatch.setattr(md, "rank_of", fake_rank)


def test_detail_full_picture(wired, monkeypatch):
    _wire_detail(monkeypatch)
    result = run(md.build_member_detail(_guild(), 1002))
    assert result["status"] == "ok"
    member = result["member"]
    assert member["name"] == "rowan" and member["in_guild"] is True
    assert member["roles"][0]["name"] == "Verified 21+"
    verification = result["verification"]
    assert verification["has_verified_role"] is True
    assert verification["id_result"]["provider"] == "didit"
    assert verification["id_result"]["passed"] is True
    assert verification["last_decision"]["decision"] == "APPROVED"
    leveling = result["leveling"]
    assert leveling["xp"] == 1200 and leveling["rank"] == 2
    assert leveling["level"] == md.level_progress(1200)[0]
    assert result["quarantine"]["held"] is False
    assert len(result["warns"]) == 1
    assert result["history"][0]["event_type"] == "member_joined"


def test_detail_quarantined_member(wired, monkeypatch):
    _wire_detail(monkeypatch)
    result = run(md.build_member_detail(_guild(), 1004))
    quarantine = result["quarantine"]
    assert quarantine["held"] is True
    assert quarantine["reason"] == "Anti-nuke containment"
    assert quarantine["saved_roles"][0]["name"] == "Verified 21+"


def test_detail_departed_member_falls_back_to_stored_row(wired, monkeypatch):
    _wire_detail(monkeypatch)
    monkeypatch.setattr(
        md,
        "_stored_member_sync",
        lambda gid, uid: {
            "user_id": str(uid),
            "username": "ghost",
            "display_name": "Ghost",
            "role_names": ["Verified 21+"],
            "joined_at": "2024-01-01T00:00:00+00:00",
            "in_guild": False,
        },
    )
    result = run(md.build_member_detail(_guild(), 1999))
    assert result["status"] == "ok"
    assert result["member"]["in_guild"] is False
    assert result["member"]["name"] == "Ghost"
    assert result["member"]["roles"][0]["name"] == "Verified 21+"


def test_detail_unknown_member(wired, monkeypatch):
    monkeypatch.setattr(md, "_stored_member_sync", lambda gid, uid: None)
    result = run(md.build_member_detail(_guild(), 1999))
    assert result["status"] == "member_not_found"


def test_detail_invalid_user(wired):
    result = run(md.build_member_detail(_guild(), 0))
    assert result["status"] == "invalid"


@pytest.fixture
def fake_bot(monkeypatch):
    guild = _guild()
    monkeypatch.setattr(worker, "bot", SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GID else None))
    return guild


def _cmd(action, payload):
    return {"action": action, "guild_id": str(GID), "payload": payload, "requested_by": "42"}


def test_dispatch_members_snapshot(fake_bot, wired):
    result = run(worker.execute_command(_cmd("members_snapshot", {"filter": "verified"})))
    assert result["status"] == "ok"
    assert result["total_filtered"] == 3


def test_dispatch_member_detail(fake_bot, wired, monkeypatch):
    _wire_detail(monkeypatch)
    result = run(worker.execute_command(_cmd("member_detail", {"user_id": "1002"})))
    assert result["status"] == "ok"
    assert result["member"]["name"] == "rowan"


# ---------------------------------------------------------------------------
# Presence / online roster (2027-01-01): Home's "Online now" tile and the
# Members page Online filter. Presence exists only when the bot connected
# with the privileged presences intent (portal toggle verified ON that
# day); without it the online count must be null — unavailable — never a
# fabricated 0, and the online filter must match nobody rather than
# pretending the whole server is offline-by-choice.
# ---------------------------------------------------------------------------


def _presence_guild() -> FakeGuild:
    guild = _guild()
    guild._state = SimpleNamespace(_intents=SimpleNamespace(presences=True))
    by_id = {int(m.id): m for m in guild.members}
    by_id[1001].status = "online"
    by_id[1002].status = "idle"
    by_id[1003].status = "offline"
    by_id[1004].status = "dnd"
    return guild


def test_snapshot_online_count_and_statuses_with_presence(wired):
    result = run(md.build_members_snapshot(_presence_guild()))
    assert result["status"] == "ok"
    assert result["presence_available"] is True
    # online + idle + dnd count as online; offline does not.
    assert result["counts"]["online"] == 3
    statuses = {row["name"]: row["status"] for row in result["members"]}
    assert statuses == {"sage": "online", "rowan": "idle", "juniper": "offline", "clover": "dnd"}


def test_snapshot_online_filter_lists_only_online_members(wired):
    result = run(md.build_members_snapshot(_presence_guild(), filter="online"))
    assert result["status"] == "ok"
    assert result["total_filtered"] == 3
    assert {row["name"] for row in result["members"]} == {"sage", "rowan", "clover"}


def test_snapshot_online_unavailable_without_presence_intent(wired):
    # The plain fake guild has no gateway state: statuses default to
    # offline, but the snapshot must report presence as unavailable and
    # the count as null instead of claiming 0 members are online.
    result = run(md.build_members_snapshot(_guild()))
    assert result["presence_available"] is False
    assert result["counts"]["online"] is None
    filtered = run(md.build_members_snapshot(_guild(), filter="online"))
    assert filtered["total_filtered"] == 0
