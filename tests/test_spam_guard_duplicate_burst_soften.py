"""Owner-approved SpamGuard softening (2026-12-29).

Incident: The 420 Lobby, 2026-12-29 03:21 EST — a member sent 3 messages in
ONE channel (2 duplicates inside 10s, no links, no invites) and SpamGuard
applied the configured 60-minute timeout, which also disconnected him from
voice. Owner verdict: too harsh for a link-free duplicate burst.

New behaviour pinned here:
  (i)   duplicate-only burst, first offence -> delete + warn, NO timeout.
  (ii)  same member, repeat duplicate burst inside 24h -> configured timeout.
  (iii) burst carrying an invite link, first offence -> timeout immediately.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stoney_verify import security_stats, spam_guard


class FakeRole:
    def __init__(self, role_id: int):
        self.id = role_id


class FakeMember:
    bot = False

    def __init__(self, role_ids=(), guild_id: int = 7001, user_id: int = 8001):
        self.id = user_id
        self.roles = [FakeRole(int(r)) for r in role_ids]
        self.guild = SimpleNamespace(id=int(guild_id))
        self.joined_at = datetime.now(timezone.utc) - timedelta(days=90)
        self.created_at = datetime.now(timezone.utc) - timedelta(days=900)
        self.mention = f"<@{user_id}>"

    def __str__(self) -> str:
        return f"fake-user-{self.id}"


class FakeTextChannel:
    id = 7002


class WarnStore:
    """In-memory stand-in for the durable `warns` table seam."""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def count_recent(self, guild_id: int, user_id: int, *, cutoff_iso: str) -> int:
        return sum(
            1
            for row in self.rows
            if row["guild_id"] == int(guild_id)
            and row["user_id"] == int(user_id)
            and row["created_at"] >= cutoff_iso
            and str(row["reason"]).startswith(
                spam_guard.DUPLICATE_BURST_WARN_REASON_PREFIX
            )
        )

    def insert(self, *, guild_id: int, user_id: int, username: str, reason: str) -> bool:
        self.rows.append(
            {
                "guild_id": int(guild_id),
                "user_id": int(user_id),
                "username": username,
                "reason": reason,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        return True


@pytest.fixture()
def harness(monkeypatch: pytest.MonkeyPatch):
    store = WarnStore()
    actions: list[dict] = []
    logged: list[dict] = []
    stats: list[dict] = []

    settings = spam_guard._default_settings(7001)
    settings.update(
        {
            "enabled": True,
            "mode": "timeout",
            "timeout_minutes": 60,
            "duplicate_threshold": 2,
            "window_seconds": 10,
            "message_threshold": 5,
            "cooldown_seconds": 0,
            "apply_to_verified_users": True,
        }
    )

    async def fake_get_settings(_guild_id):
        return settings

    async def fake_delete(*, guild, refs, reason):
        return len(refs)

    async def fake_action(*, guild, member, settings, reason):
        actions.append({"mode": settings["mode"], "reason": reason})
        if settings["mode"] == "timeout":
            return f"timeout:{int(settings['timeout_minutes'])}m", None
        return "delete-only", None

    async def fake_log(**kwargs):
        logged.append(kwargs)

    async def fake_risk(*args, **kwargs):
        return {}

    async def fake_stats(guild_id, *, deleted_messages, action_taken, quarantine_case):
        stats.append(
            {"deleted_messages": deleted_messages, "action_taken": action_taken}
        )

    monkeypatch.setattr(spam_guard.discord, "Member", FakeMember)
    monkeypatch.setattr(spam_guard.discord, "TextChannel", FakeTextChannel)
    monkeypatch.setattr(
        spam_guard, "_role_truth_configured_role_ids", lambda gid, keys: set()
    )
    monkeypatch.setattr(spam_guard, "_is_staffish", lambda _m: False)
    monkeypatch.setattr(spam_guard, "get_spam_settings", fake_get_settings)
    monkeypatch.setattr(spam_guard, "_delete_recent_messages", fake_delete)
    monkeypatch.setattr(spam_guard, "_apply_mode_action", fake_action)
    monkeypatch.setattr(spam_guard, "_log_trigger", fake_log)
    monkeypatch.setattr(
        spam_guard, "_record_security_behavior_for_incident", fake_risk
    )
    monkeypatch.setattr(security_stats, "record_spam_guard_action", fake_stats)
    # Durable warn seam (added by the fix; raising=False keeps the pre-fix
    # failure an assertion failure, not a collection error).
    monkeypatch.setattr(
        spam_guard,
        "_count_recent_spam_guard_warns_sync",
        store.count_recent,
        raising=False,
    )
    monkeypatch.setattr(
        spam_guard, "_insert_spam_guard_warn_sync", store.insert, raising=False
    )

    spam_guard._MESSAGE_WINDOWS.clear()
    spam_guard._LOCKS.clear()
    spam_guard._GUILD_INVITE_CACHE.clear()
    memory = getattr(spam_guard, "_DUPLICATE_BURST_WARN_MEMORY", None)
    if isinstance(memory, dict):
        memory.clear()

    def send(member: FakeMember, content: str, message_id: int) -> bool:
        message = SimpleNamespace(
            guild=SimpleNamespace(id=int(member.guild.id)),
            author=member,
            channel=FakeTextChannel(),
            content=content,
            id=message_id,
            mention_everyone=False,
        )
        return asyncio.run(spam_guard.handle_incoming_spam_message(message))

    return SimpleNamespace(
        store=store, actions=actions, logged=logged, stats=stats, send=send
    )


def test_duplicate_only_burst_first_offence_warns_not_timeout(harness) -> None:
    # The jason incident replayed: 3 messages, 2 duplicates, one channel,
    # no links, no invites.
    member = FakeMember([], guild_id=7001, user_id=8001)
    assert harness.send(member, "lets gooo", 1) is False
    assert harness.send(member, "anyone up for a run", 2) is False
    assert harness.send(member, "lets gooo", 3) is True

    # No punitive mode action was applied at all (no timeout call).
    assert harness.actions == []
    # The mod-log record truthfully reports the warn.
    assert harness.logged[-1]["action_taken"] == "warn"
    assert harness.logged[-1]["deleted_count"] >= 1
    assert harness.logged[-1]["duplicate_count"] == 2
    assert harness.logged[-1]["channel_count"] == 1
    # Stats recording still fired, carrying the warn (deletions still count).
    assert harness.stats[-1]["action_taken"] == "warn"
    assert harness.stats[-1]["deleted_messages"] >= 1
    # A durable warn landed in the member's record.
    assert len(harness.store.rows) == 1
    assert harness.store.rows[0]["user_id"] == 8001


def test_duplicate_only_burst_repeat_inside_window_times_out(harness) -> None:
    member = FakeMember([], guild_id=7001, user_id=8001)
    harness.send(member, "lets gooo", 1)
    harness.send(member, "anyone up for a run", 2)
    assert harness.send(member, "lets gooo", 3) is True
    assert harness.logged[-1]["action_taken"] == "warn"

    # The burst continues: the next duplicate message is a repeat offence
    # inside the 24h warn window, so the configured timeout applies.
    assert harness.send(member, "lets gooo", 4) is True
    assert harness.actions[-1]["mode"] == "timeout"
    assert harness.logged[-1]["action_taken"] == "timeout:60m"
    assert harness.stats[-1]["action_taken"] == "timeout:60m"
    # No second warn was recorded for the escalated incident.
    assert len(harness.store.rows) == 1


def test_invite_burst_first_offence_times_out_immediately(harness) -> None:
    member = FakeMember([], guild_id=7001, user_id=8002)
    content = "join my server discord.gg/xyzabc"
    harness.send(member, content, 11)
    assert harness.send(member, content, 12) is True

    assert harness.actions[-1]["mode"] == "timeout"
    assert harness.logged[-1]["action_taken"] == "timeout:60m"
    # Invite bursts never take the softened path and record no warn.
    assert harness.store.rows == []


def test_warn_memory_survives_database_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    # If the durable store is unreachable, a warn issued in this process
    # still counts toward escalation (memory fallback), and recording a
    # warn never raises.
    monkeypatch.setattr(
        spam_guard,
        "_count_recent_spam_guard_warns_sync",
        lambda *a, **k: 0,
        raising=False,
    )
    monkeypatch.setattr(
        spam_guard,
        "_insert_spam_guard_warn_sync",
        lambda **k: False,
        raising=False,
    )
    memory = getattr(spam_guard, "_DUPLICATE_BURST_WARN_MEMORY", None)
    if isinstance(memory, dict):
        memory.clear()

    guild = SimpleNamespace(id=7001)
    member = FakeMember([], guild_id=7001, user_id=8003)

    async def run() -> bool:
        await spam_guard._record_spam_guard_warn(
            guild=guild, member=member, reason="Spam guard: duplicate message burst"
        )
        return await spam_guard._recent_duplicate_burst_warn(7001, 8003)

    assert asyncio.run(run()) is True
