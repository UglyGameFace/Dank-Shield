from __future__ import annotations

"""G4 remainder: message-history backup + member recovery.

Service-layer proof with synthetic guild data (the Dec 30 backup proof
pattern): history capture is capped and partial-stamped, the roster export
has a stable CSV shape, and a backup's captured history exports as a file.
"""

import asyncio
import csv
import io
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import discord

from stoney_verify import config_history
from stoney_verify.services import member_recovery_service as recovery
from stoney_verify.services import server_backup_service as backups

GUILD_ID = 1514374173517152418
VERIFIED_ROLE_ID = 1514374903938154526
GENERAL_ID = 1514374910000000002
SECRET_ID = 1514374910000000003
BROKEN_ID = 1514374910000000004
WHEN = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def _message(author_id, name, content, index):
    return SimpleNamespace(
        author=SimpleNamespace(id=author_id, display_name=name, name=name.lower()),
        content=content,
        created_at=datetime(2026, 12, 30, 10, index % 60, tzinfo=timezone.utc),
    )


class _Channel:
    def __init__(self, channel_id, name, messages=(), *, fail=False):
        self.id = channel_id
        self.name = name
        self.type = discord.ChannelType.text
        self._messages = list(messages)
        self._fail = fail
        self.limits: list[int] = []

    def history(self, *, limit=None, oldest_first=True):
        self.limits.append(limit)

        async def _gen():
            if self._fail:
                raise RuntimeError("cannot read history")
            rows = self._messages if oldest_first else list(reversed(self._messages))
            for row in rows[: limit or None]:
                yield row

        return _gen()


def _guild(channels, members=()):
    return SimpleNamespace(
        id=GUILD_ID,
        name="Recovery Test Guild",
        description=None,
        preferred_locale="en-US",
        icon=None,
        banner=None,
        features=[],
        verification_level=discord.VerificationLevel.low,
        explicit_content_filter=discord.ContentFilter.no_role,
        default_notifications=discord.NotificationLevel.all_messages,
        afk_timeout=60,
        afk_channel=None,
        system_channel=None,
        rules_channel=None,
        public_updates_channel=None,
        roles=[],
        categories=[],
        channels=list(channels),
        members=list(members),
        me=None,
    )


def _messages(count, prefix="msg"):
    return [_message(1000 + i, f"User{i}", f"{prefix} {i}", i) for i in range(count)]


# ---------------------------------------------------------------------------
# History capture: cap + partial stamping
# ---------------------------------------------------------------------------


def test_history_capture_respects_the_per_channel_cap():
    channel = _Channel(GENERAL_ID, "general", _messages(10))
    guild = _guild([channel])
    result = asyncio.run(
        recovery.capture_message_history(guild, [channel], per_channel=3)
    )
    assert result["per_channel_cap"] == 3
    assert channel.limits == [3]
    assert result["total_messages"] == 3
    [row] = result["channels"]
    # Stored oldest first, and only the newest 3 (history reads newest first).
    assert [m["content"] for m in row["messages"]] == ["msg 7", "msg 8", "msg 9"]
    assert row["messages"][0]["author_name"] == "User7"
    assert row["messages"][0]["author_id"] == "1007"
    assert row["messages"][0]["created_at"].startswith("2026-12-30T10:07")
    assert result["complete"] is True
    assert result["unreadable_channels"] == 0


def test_history_cap_is_clamped_to_the_hard_max():
    assert recovery.clamp_history_per_channel(10_000) == recovery.MAX_HISTORY_PER_CHANNEL
    assert recovery.clamp_history_per_channel(0) == 1
    assert recovery.clamp_history_per_channel("junk") == recovery.DEFAULT_HISTORY_PER_CHANNEL
    assert recovery.clamp_history_per_channel(50) == 50


def test_history_capture_stamps_partial_when_a_channel_is_unreadable():
    good = _Channel(GENERAL_ID, "general", _messages(2))
    broken = _Channel(BROKEN_ID, "broken", _messages(2), fail=True)
    guild = _guild([good, broken])
    result = asyncio.run(recovery.capture_message_history(guild, [good, broken]))
    assert result["complete"] is False
    assert result["unreadable_channels"] == 1
    assert [row["name"] for row in result["channels"]] == ["general"]


def test_history_capture_skips_and_counts_hidden_channels():
    hidden = _Channel(SECRET_ID, backups.HIDDEN_CHANNEL_NAME, _messages(2))
    guild = _guild([hidden])
    result = asyncio.run(recovery.capture_message_history(guild, [hidden]))
    assert result["complete"] is False
    assert result["unreadable_channels"] == 1
    assert result["channels"] == []
    assert result["total_messages"] == 0


def test_capture_snapshot_with_history_stamps_the_backup_partial(monkeypatch):
    good = _Channel(GENERAL_ID, "general", _messages(2))
    broken = _Channel(BROKEN_ID, "broken", _messages(2), fail=True)
    guild = _guild([good, broken])

    async def fake_versions(_guild_id, _limit):
        return []

    monkeypatch.setattr(config_history, "list_config_versions", fake_versions)
    snapshot = asyncio.run(
        backups.capture_snapshot(guild, actor_id=7, include_history=True)
    )
    history = snapshot["message_history"]
    assert history["total_messages"] == 2
    assert history["complete"] is False
    assert snapshot["completeness"]["complete"] is False
    assert snapshot["completeness"]["history_unreadable_channels"] == 1
    # The whole snapshot (history included) is plain JSON data.
    assert json.loads(json.dumps(snapshot)) == snapshot


def test_capture_snapshot_without_history_keeps_the_old_shape(monkeypatch):
    channel = _Channel(GENERAL_ID, "general", _messages(2))
    guild = _guild([channel])

    async def fake_versions(_guild_id, _limit):
        return []

    monkeypatch.setattr(config_history, "list_config_versions", fake_versions)
    snapshot = asyncio.run(backups.capture_snapshot(guild, actor_id=7))
    assert "message_history" not in snapshot


# ---------------------------------------------------------------------------
# Roster export shape
# ---------------------------------------------------------------------------


def _role(role_id, name):
    return SimpleNamespace(id=role_id, name=name)


def _member(member_id, name, roles, *, joined=True):
    return SimpleNamespace(
        id=member_id,
        name=name,
        display_name=f"{name} D",
        roles=[_role(GUILD_ID, "@everyone"), *roles],
        joined_at=WHEN if joined else None,
    )


def test_roster_marks_verified_members_and_lists_roles():
    verified = _role(VERIFIED_ROLE_ID, "Verified")
    fun = _role(VERIFIED_ROLE_ID + 9, "Game Night")
    guild = _guild(
        [],
        members=[
            _member(222, "bob", [fun]),
            _member(111, "alice", [verified, fun]),
        ],
    )
    roster = recovery.build_roster(guild, verified_role_id=VERIFIED_ROLE_ID)
    assert [row["name"] for row in roster] == ["alice", "bob"]  # sorted by name
    alice, bob = roster
    assert alice["user_id"] == "111"
    assert alice["verified"] is True
    assert alice["roles"] == ["Verified", "Game Night"]  # @everyone excluded
    assert alice["joined_at"] == WHEN.isoformat()
    assert bob["verified"] is False
    assert bob["roles"] == ["Game Night"]


def test_roster_csv_shape():
    guild = _guild(
        [],
        members=[_member(111, "alice", [_role(VERIFIED_ROLE_ID, "Verified")])],
    )
    roster = recovery.build_roster(guild, verified_role_id=VERIFIED_ROLE_ID)
    text = recovery.roster_to_csv(roster)
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == list(recovery.ROSTER_COLUMNS)
    assert rows[1] == [
        "111",
        "alice",
        "alice D",
        "Verified",
        "yes",
        "",  # no stored verification date exists; never invented
        WHEN.isoformat(),
    ]


# ---------------------------------------------------------------------------
# History export file generation
# ---------------------------------------------------------------------------


def test_history_export_bytes_round_trip():
    snapshot = {
        "message_history": {
            "kind": recovery.HISTORY_KIND,
            "total_messages": 1,
            "channels": [
                {
                    "name": "general",
                    "messages": [
                        {
                            "author_id": "1000",
                            "author_name": "User0",
                            "content": "hello",
                            "created_at": WHEN.isoformat(),
                        }
                    ],
                }
            ],
        }
    }
    data = recovery.history_export_bytes(snapshot)
    assert data is not None
    payload = json.loads(data.decode("utf-8"))
    assert payload["kind"] == recovery.HISTORY_KIND
    assert "cannot be re-posted" in payload["note"]
    assert payload["history"]["channels"][0]["messages"][0]["content"] == "hello"


def test_history_export_bytes_is_none_without_history():
    assert recovery.history_export_bytes({"roles": []}) is None
    assert recovery.history_export_bytes(None) is None


# ---------------------------------------------------------------------------
# Panel surface (static shape only; full panel behaviour lives in
# tests/test_server_backup_ui.py)
# ---------------------------------------------------------------------------


def test_recovery_panel_copy_is_honest():
    from stoney_verify import server_backup_ui as ui

    embed = ui._recovery_embed(
        [{"verified": True}, {"verified": False}, {"verified": False}]
    )
    text = f"{embed.description}\n" + "\n".join(
        f"{field.name}\n{field.value}" for field in embed.fields
    )
    assert "cannot pull members into a server" in text
    assert "see anyone's IP" in text
    assert "who to invite and what they had" in text
    # Slice 7: role re-apply now exists and defaults OFF — the copy
    # must say so (the pre-Slice-7 "cannot re-apply" claim is gone).
    assert "Role re-apply is OFF" in text
    assert "cannot re-apply" not in text
    assert "**3** member(s)" in text
    assert "**1** of them verified" in text

    labels = {
        str(getattr(child, "label", "") or "")
        for child in ui.ServerBackupsView([]).children
    }
    assert {"Backup + Messages", "Member Recovery"} <= labels
    recovery_labels = {
        str(getattr(child, "label", "") or "")
        for child in ui.MemberRecoveryView([], selected_backup_id=5).children
    }
    assert "Download Roster (CSV)" in recovery_labels
    assert "Export Backup History" in recovery_labels
