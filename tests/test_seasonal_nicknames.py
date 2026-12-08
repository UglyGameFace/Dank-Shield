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


# ---------------------------------------------------------------- member flows

class _FakeStore:
    """In-memory guild-config store honoring the CAS + re-read contract."""

    def __init__(self, payload=None, *, drop_first_write: bool = False):
        self.payload = payload
        self.drop_first_write = drop_first_write
        self.cas_calls = 0

    async def get(self, guild_id, refresh=False):
        import copy

        return {sn.STATE_KEY: copy.deepcopy(self.payload)} if self.payload else {}

    async def cas(self, guild_id, key, *, expected, value, source):
        import copy

        self.cas_calls += 1
        if self.drop_first_write and self.cas_calls == 1:
            return True, None  # claims success but does not persist
        if copy.deepcopy(self.payload) != expected:
            return False, None
        self.payload = copy.deepcopy(value)
        return True, None


def _wire_store(monkeypatch, store: _FakeStore):
    monkeypatch.setattr(sn, "get_guild_config", store.get)
    monkeypatch.setattr(sn, "compare_and_swap_guild_config_key", store.cas)


def _stored_state(store: _FakeStore):
    return sn.parse_state({sn.STATE_KEY: store.payload})


def test_make_own_reenables_opted_out_member_and_saves_layout(monkeypatch):
    monkeypatch.setattr(sn, "phase_for_date", lambda day: "full")
    payload = sn._state_payload(_state(
        {"1": {"nick": None, "base": "User1"}}, opted_out={1},
    ))
    store = _FakeStore(payload)
    _wire_store(monkeypatch, store)
    member = _FakeMember(1, nick="User1")  # currently showing the original
    guild = _FakeGuild({1: member})
    message = asyncio.run(
        sn.member_make_own(guild, member, placement="back", pieces=["🎁"])
    )
    assert member.nick == "User1 🎁"
    assert "User1 🎁" in message
    stored = _stored_state(store)
    assert stored["layouts"]["1"] == {"placement": "back", "pieces": ["🎁"]}
    assert 1 not in stored["opted_out"]  # choosing a layout turns it back on


def test_make_own_requires_at_least_one_piece(monkeypatch):
    monkeypatch.setattr(sn, "phase_for_date", lambda day: "full")
    payload = sn._state_payload(_state({"1": {"nick": None, "base": "User1"}}))
    store = _FakeStore(payload)
    _wire_store(monkeypatch, store)
    member = _FakeMember(1, nick="🎄 User1")
    guild = _FakeGuild({1: member})
    try:
        asyncio.run(sn.member_make_own(guild, member, placement="front", pieces=[]))
        raise AssertionError("expected SeasonalNamesError")
    except sn.SeasonalNamesError:
        pass
    assert member.nick == "🎄 User1"  # unchanged
    assert _stored_state(store)["layouts"] == {}


def test_put_back_respects_saved_layout(monkeypatch):
    monkeypatch.setattr(sn, "phase_for_date", lambda day: "tree")
    state = _state({"1": {"nick": None, "base": "Alice"}}, opted_out={1})
    state["layouts"] = {"1": {"placement": "back", "pieces": None}}
    store = _FakeStore(sn._state_payload(state))
    _wire_store(monkeypatch, store)
    member = _FakeMember(1, nick=None)  # original restored while opted out
    guild = _FakeGuild({1: member})
    asyncio.run(sn.member_opt_in(guild, member))
    assert member.nick == "Alice 🎄"  # their layout, not the phase default
    assert 1 not in _stored_state(store)["opted_out"]


def test_mutate_state_verifies_write_persisted(monkeypatch):
    # First CAS claims success but the write does not stick (the
    # 2026-12-08 incident). The mutation must retry, not report success.
    store = _FakeStore(sn._state_payload(_state({})), drop_first_write=True)
    _wire_store(monkeypatch, store)

    def add_layout(state):
        state["layouts"] = {"7": {"placement": "front", "pieces": None}}
        return state

    result = asyncio.run(sn._mutate_state(1514374173517152418, add_layout))
    assert store.cas_calls >= 2
    assert _stored_state(store)["layouts"]["7"]["placement"] == "front"
    assert result["layouts"]["7"]["placement"] == "front"


def test_apply_phase_rerenders_saved_layouts_at_rollover(monkeypatch):
    monkeypatch.setattr(sn, "EDIT_DELAY_SECONDS", 0)
    members = {1: _FakeMember(1, nick="❄️ 🎄 User1 🎁 ❄️")}
    state = _state({"1": {"nick": None, "base": "User1"}})
    state["layouts"] = {"1": {"placement": "back", "pieces": ["🎄", "🎁"]}}
    guild = _FakeGuild(members)
    result = asyncio.run(sn.apply_phase(guild, "snow_single", state=state))
    assert result["applied"] == 1
    # Placement persisted; the subset intersected to empty, so the new
    # week's full set (snowflake) renders at the back, from the base.
    assert members[1].nick == "User1 ❄️"


def test_replay_saved_202_snapshot_with_layouts_stays_in_limit():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    members = [
        SimpleNamespace(
            id=int(m["user_id"]), bot=bool(m["bot"]), nick=m["nick"],
            display_name=m["global_name"] or m["username"],
        )
        for m in data["members"]
    ]
    snapshot = sn.build_snapshot(members)
    placements = list(sn.PLACEMENTS)
    layouts = {
        user_id: {"placement": placements[index % len(placements)], "pieces": None}
        for index, user_id in enumerate(snapshot)
    }
    state = {
        "snapshot": snapshot, "opted_out": set(), "enabled": True,
        "phase": "", "layouts": layouts,
    }
    for user_id in snapshot:
        for phase in sn.PHASE_TEMPLATES:
            target = sn.target_nick(state, int(user_id), phase)
            assert target is not None and sn._display_len(target) <= 32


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
    assert [b.custom_id for b in buttons] == [
        sn.REMOVE_CUSTOM_ID, sn.BACK_CUSTOM_ID, sn.CUSTOM_CUSTOM_ID,
    ]
    assert [b.label for b in buttons] == [
        "Take my seasonal name off",
        "Put my seasonal name back",
        "Make my own",
    ]


def test_panel_embed_explains_both_buttons():
    embed = sn.panel_embed()
    text = f"{embed.title} {embed.description}"
    assert "Take my seasonal name off" in text
    assert "Put my seasonal name back" in text
    assert "Make my own" in text
    assert "January 2" in text


# ---------------------------------------------------------------- layouts

def test_layout_placements_per_phase():
    # tree week: one piece, four placements.
    assert sn.decorate_with_layout("Budz", "tree", {"placement": "front", "pieces": None}) == "🎄 Budz"
    assert sn.decorate_with_layout("Budz", "tree", {"placement": "back", "pieces": None}) == "Budz 🎄"
    assert sn.decorate_with_layout("Budz", "tree", {"placement": "both", "pieces": None}) == "🎄 Budz 🎄"
    assert sn.decorate_with_layout("Budz", "tree", {"placement": "default", "pieces": None}) == "🎄 Budz"
    # full week: default arrangement vs rearranged.
    assert sn.decorate_with_layout("Budz", "full", {"placement": "default", "pieces": None}) == "❄️ 🎄 Budz 🎁 ❄️"
    assert sn.decorate_with_layout("Budz", "full", {"placement": "front", "pieces": None}) == "❄️ 🎄 🎁 Budz"
    assert sn.decorate_with_layout("Budz", "full", {"placement": "back", "pieces": None}) == "Budz ❄️ 🎄 🎁"
    assert sn.decorate_with_layout("Budz", "full", {"placement": "both", "pieces": None}) == "❄️ 🎄 🎁 Budz ❄️ 🎄 🎁"
    # No layout at all is exactly the phase default, in every phase.
    for phase in sn.PHASE_TEMPLATES:
        assert sn.decorate_with_layout("Budz", phase, None) == sn.decorate("Budz", phase)


def test_layout_subset_pieces():
    # Only the gift, placed by the member at the front.
    assert sn.decorate_with_layout("Budz", "full", {"placement": "front", "pieces": ["🎁"]}) == "🎁 Budz"
    # Only the tree, in the phase's default arrangement (front).
    assert sn.decorate_with_layout("Budz", "full", {"placement": "default", "pieces": ["🎄"]}) == "🎄 Budz"
    # Snowflake + gift with default arrangement: snow front, gift back.
    assert sn.decorate_with_layout("Budz", "full", {"placement": "default", "pieces": ["❄️", "🎁"]}) == "❄️ Budz 🎁 ❄️"
    # Pieces that are not in this phase are ignored, never invented.
    assert sn.decorate_with_layout("Budz", "tree", {"placement": "front", "pieces": ["🎁"]}) == "🎄 Budz"


def test_layout_truncation_counts_utf16():
    base = "A" * 40
    for phase in sn.PHASE_TEMPLATES:
        for placement in sn.PLACEMENTS:
            result = sn.decorate_with_layout(base, phase, {"placement": placement, "pieces": None})
            assert sn._display_len(result) <= 32, (phase, placement, result)
    # Both-sides full week has the largest overhead: pieces twice + spaces.
    result = sn.decorate_with_layout(base, "full", {"placement": "both", "pieces": None})
    assert result == "❄️ 🎄 🎁 " + "A" * 14 + " ❄️ 🎄 🎁"
    assert sn._display_len(result) == 32


def test_layout_rollover_rule_placement_persists_subset_intersects():
    # Saved during the full week: placement back, subset {tree, gift}.
    layout = {"placement": "back", "pieces": ["🎄", "🎁"]}
    # Snow-single week only has the snowflake: the subset intersection is
    # empty, so the member gets the new week's full set, at the back.
    assert sn.decorate_with_layout("Budz", "snow_single", layout) == "Budz ❄️"
    # Gift week uses the gift: the subset keeps it, still at the back.
    assert sn.decorate_with_layout("Budz", "gift", layout) == "Budz 🎁"
    # Snow week: intersection empty again -> full set (snowflake), back.
    assert sn.decorate_with_layout("Budz", "snow", layout) == "Budz ❄️"
    # A subset that survives the intersection keeps only the shared piece.
    layout2 = {"placement": "front", "pieces": ["❄️", "🎁"]}
    assert sn.decorate_with_layout("Budz", "snow", layout2) == "❄️ Budz"
    assert sn.decorate_with_layout("Budz", "tree", layout2) == "🎄 Budz"  # empty -> full set


def test_state_round_trip_preserves_layouts():
    cfg = {
        sn.STATE_KEY: {
            "enabled": True,
            "phase": "tree",
            "snapshot": {"111": {"nick": None, "base": "Alice"}},
            "layouts": {
                "111": {"placement": "both", "pieces": ["🎄"]},
                "222": {"placement": "bogus", "pieces": None},
                "bad": {"placement": "front", "pieces": None},
            },
        }
    }
    state = sn.parse_state(cfg)
    assert state["layouts"]["111"] == {"placement": "both", "pieces": ["🎄"]}
    assert state["layouts"]["222"] == {"placement": "default", "pieces": None}
    assert "bad" not in state["layouts"]
    payload = sn._state_payload(state)
    again = sn.parse_state({sn.STATE_KEY: payload})
    assert again["layouts"] == state["layouts"]


def test_target_nick_honors_saved_layout():
    state = sn.parse_state({
        sn.STATE_KEY: {
            "enabled": True,
            "phase": "tree",
            "snapshot": {"111": {"nick": None, "base": "Alice"}},
            "layouts": {"111": {"placement": "back", "pieces": None}},
        }
    })
    assert sn.target_nick(state, 111, "tree") == "Alice 🎄"
    # The same layout re-renders on the next phase from the snapshot base.
    assert sn.target_nick(state, 111, "snow") == "Alice ❄️"
    assert sn.target_nick(state, 111, "full") == "Alice ❄️ 🎄 🎁"
