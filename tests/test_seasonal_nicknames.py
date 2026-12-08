"""Seasonal Server Names: phase math, decoration, state, and the 202 replay."""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from stoney_verify import seasonal_nicknames as sn

FIXTURE = Path(__file__).parent / "fixtures" / "seasonal_snapshot_20261208.json"


def _et(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, 12, 0, tzinfo=sn.EASTERN)


# ---------------------------------------------------------------- phases

def test_phase_boundaries():
    cases = [
        (date(2026, 12, 7), None),
        (date(2026, 12, 8), "tree"),
        (date(2026, 12, 14), "tree"),
        (date(2026, 12, 15), "snow"),
        (date(2026, 12, 21), "snow"),
        (date(2026, 12, 22), "gift"),
        (date(2026, 12, 23), "gift"),
        (date(2026, 12, 24), "full"),
        (date(2026, 12, 25), "full"),
        (date(2026, 12, 26), "snow_single"),
        (date(2026, 12, 31), "snow_single"),
        (date(2027, 1, 1), "snow_single"),
        (date(2027, 1, 2), "restore"),
        (date(2027, 1, 3), None),
        (date(2026, 7, 4), None),
    ]
    for day, expected in cases:
        assert sn.phase_for_date(day) == expected, day


def test_phase_uses_eastern_midnight():
    # 2026-12-08 02:00 UTC is still Dec 7 in New York -> no phase yet.
    assert sn.phase_for_date(datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)) is None
    # 2026-12-08 06:00 UTC is Dec 8 in New York -> tree phase.
    assert sn.phase_for_date(datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)) == "tree"
    assert sn.phase_for_date(_et(2026, 12, 24)) == "full"


# ---------------------------------------------------------------- decorate

def test_decorate_each_phase_exact():
    assert sn.decorate("Budz", "tree") == "🎄 Budz"
    assert sn.decorate("Budz", "snow") == "❄️ Budz ❄️"
    assert sn.decorate("Budz", "gift") == "Budz 🎁"
    assert sn.decorate("Budz", "full") == "❄️ 🎄 Budz 🎁 ❄️"
    assert sn.decorate("Budz", "snow_single") == "❄️ Budz"


def test_decorate_truncates_base_to_32_chars():
    base = "A" * 40
    for phase in sn.PHASE_TEMPLATES:
        result = sn.decorate(base, phase)
        # Discord counts UTF-16 code units, not Python characters.
        assert sn._display_len(result) <= 32, (phase, result)
        assert result != base
    # The full phase has the largest overhead (12 units) -> 20 base chars.
    assert sn.decorate(base, "full") == "❄️ 🎄 " + "A" * 20 + " 🎁 ❄️"


def test_decorate_exact_fit_is_not_trimmed():
    base = "B" * 29  # tree overhead is 3 units -> exactly 32
    assert sn.decorate(base, "tree") == "🎄 " + base
    assert sn._display_len(sn.decorate(base, "tree")) == 32


def test_decorate_unknown_phase_returns_plain_truncated_base():
    assert sn.decorate("C" * 40, "bogus") == "C" * 32
    assert sn.decorate("Budz", "") == "Budz"


# ---------------------------------------------------------------- state

def test_state_round_trip_preserves_null_nick_and_opt_outs():
    cfg = {
        sn.STATE_KEY: {
            "enabled": True,
            "phase": "tree",
            "snapshot": {
                "111": {"nick": None, "base": "Alice"},
                "222": {"nick": "Ally", "base": "Ally"},
            },
            "opted_out": ["222"],
            "panel": {"channel_id": "333", "message_id": "444"},
        }
    }
    state = sn.parse_state(cfg)
    assert state["enabled"] is True
    assert state["snapshot"]["111"] == {"nick": None, "base": "Alice"}
    assert state["opted_out"] == {222}
    payload = sn._state_payload(state)
    again = sn.parse_state({sn.STATE_KEY: payload})
    assert again["snapshot"] == state["snapshot"]
    assert again["opted_out"] == {222}
    assert again["panel"] == {"channel_id": 333, "message_id": 444}


def test_opt_out_restore_target_is_exact_original_including_null():
    state = sn.parse_state({
        sn.STATE_KEY: {
            "enabled": True,
            "snapshot": {
                "111": {"nick": None, "base": "Alice"},
                "222": {"nick": "Ally", "base": "Ally"},
            },
        }
    })
    # Null original means "clear the nickname", never invent a name.
    assert sn.original_nick(state, 111) is None
    assert sn.original_nick(state, 222) == "Ally"
    assert sn.original_nick(state, 999) is None


def test_no_stacking_target_always_from_snapshot_base():
    state = sn.parse_state({
        sn.STATE_KEY: {
            "enabled": True,
            "phase": "tree",
            "snapshot": {"111": {"nick": None, "base": "Alice"}},
        }
    })
    # Even though the member currently wears the tree decoration, the next
    # phase target is computed from the snapshot base only.
    assert sn.target_nick(state, 111, "tree") == "🎄 Alice"
    assert sn.target_nick(state, 111, "snow") == "❄️ Alice ❄️"
    assert sn.target_nick(state, 111, "full") == "❄️ 🎄 Alice 🎁 ❄️"
    for phase in sn.PHASE_TEMPLATES:
        target = sn.target_nick(state, 111, phase)
        assert target.count("🎄") <= (2 if phase == "full" else 1)
        assert "🎄 🎄" not in target and "❄️ ❄️" not in target.replace("❄️ Alice ❄️", "")


# ---------------------------------------------------------------- snapshot

def test_build_snapshot_humans_only_and_prefers_nick():
    members = [
        SimpleNamespace(id=1, bot=False, nick="Nick", display_name="Display"),
        SimpleNamespace(id=2, bot=False, nick=None, display_name="Plain"),
        SimpleNamespace(id=3, bot=True, nick="Botty", display_name="Botty"),
    ]
    snapshot = sn.build_snapshot(members)
    assert snapshot == {
        "1": {"nick": "Nick", "base": "Nick"},
        "2": {"nick": None, "base": "Plain"},
    }


# ---------------------------------------------------------------- replay

def test_replay_saved_202_snapshot_through_computation():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    members = [
        SimpleNamespace(
            id=int(m["user_id"]), bot=bool(m["bot"]), nick=m["nick"],
            display_name=m["global_name"] or m["username"],
        )
        for m in data["members"]
    ]
    assert len(members) == 202
    snapshot = sn.build_snapshot(members)
    humans = [m for m in data["members"] if not m["bot"]]
    assert len(humans) == 176
    assert len(snapshot) == 176
    assert sum(1 for m in humans if m["nick"]) == 14
    # Every human gets a valid, decorated, in-limit name in every phase,
    # computed from their own snapshot base.
    state = {"snapshot": snapshot, "opted_out": set(), "enabled": True, "phase": ""}
    for user_id, entry in snapshot.items():
        for phase in sn.PHASE_TEMPLATES:
            target = sn.target_nick(state, int(user_id), phase)
            assert target is not None and len(target) <= 32
            assert entry["base"][:10] in target or len(entry["base"]) > 21
        # Restore target is always the exact saved original.
        original = sn.original_nick(state, int(user_id))
        assert original == entry["nick"]


# ---------------------------------------------------------------- apply

class _FakeMember:
    def __init__(self, user_id: int, nick=None, *, bot: bool = False, fail: bool = False):
        self.id = user_id
        self.nick = nick
        self.bot = bot
        self.fail = fail
        self.edits: list = []

    async def edit(self, *, nick=None, reason=None):
        if self.fail:
            import discord

            error = discord.Forbidden.__new__(discord.Forbidden)
            Exception.__init__(error, "Missing Permissions")
            error.status = 403
            raise error
        self.edits.append(nick)
        self.nick = nick


class _FakeGuild:
    def __init__(self, members: dict, owner_id: int = 999):
        self.id = 1514374173517152418
        self._members = members
        self.owner_id = owner_id

    def get_member(self, user_id: int):
        return self._members.get(user_id)


def _state(snapshot: dict, opted_out=()):
    return {
        "enabled": True, "phase": "tree", "snapshot": snapshot,
        "opted_out": set(opted_out), "panel": {"channel_id": 0, "message_id": 0},
        "last_run": {},
    }


def test_apply_phase_skips_and_reasons(monkeypatch):
    monkeypatch.setattr(sn, "EDIT_DELAY_SECONDS", 0)
    members = {
        1: _FakeMember(1),
        2: _FakeMember(2),                    # opted out below
        3: _FakeMember(3, bot=True),          # bot in snapshot (defensive)
        999: _FakeMember(999),                # guild owner
        4: _FakeMember(4, fail=True),         # Discord refuses
    }
    snapshot = {
        str(uid): {"nick": None, "base": f"User{uid}"} for uid in members
    }
    snapshot["5"] = {"nick": None, "base": "User5"}  # left the guild
    guild = _FakeGuild(members)
    result = asyncio.run(sn.apply_phase(guild, "tree", state=_state(snapshot, opted_out={2})))
    assert result["applied"] == 1
    assert result["opted_out"] == 1
    reasons = {entry["user_id"]: entry["reason"] for entry in result["skipped"]}
    assert reasons == {"3": "bot", "999": "guild_owner", "4": "forbidden", "5": "not_in_guild"}
    assert members[1].nick == "🎄 User1"
    assert members[2].nick is None  # opted out: untouched


def test_restore_all_restores_exact_originals(monkeypatch):
    monkeypatch.setattr(sn, "EDIT_DELAY_SECONDS", 0)
    members = {
        1: _FakeMember(1, nick="🎄 Alice"),
        2: _FakeMember(2, nick="🎄 Ally"),
    }
    snapshot = {
        "1": {"nick": None, "base": "Alice"},
        "2": {"nick": "Ally", "base": "Ally"},
    }
    guild = _FakeGuild(members)
    result = asyncio.run(sn.restore_all(guild, state=_state(snapshot)))
    assert result["restored"] == 2
    assert members[1].nick is None  # cleared, not replaced
    assert members[2].nick == "Ally"


def test_apply_phase_is_idempotent(monkeypatch):
    monkeypatch.setattr(sn, "EDIT_DELAY_SECONDS", 0)
    members = {1: _FakeMember(1, nick="🎄 Alice")}
    snapshot = {"1": {"nick": None, "base": "Alice"}}
    guild = _FakeGuild(members)
    result = asyncio.run(sn.apply_phase(guild, "tree", state=_state(snapshot)))
    assert result["applied"] == 0 and result["already"] == 1
    assert members[1].edits == []


# ---------------------------------------------------------------- panel

def test_panel_view_shape():
    view = sn.SeasonalNamesPanelView()
    assert view.timeout is None
    buttons = [child for child in view.children if getattr(child, "custom_id", None)]
    assert [b.custom_id for b in buttons] == [sn.REMOVE_CUSTOM_ID, sn.BACK_CUSTOM_ID]
    assert [b.label for b in buttons] == [
        "Take my seasonal name off",
        "Put my seasonal name back",
    ]


def test_panel_embed_explains_both_buttons():
    embed = sn.panel_embed()
    text = f"{embed.title} {embed.description}"
    assert "Take my seasonal name off" in text
    assert "Put my seasonal name back" in text
    assert "January 2" in text
