from __future__ import annotations

"""Seasonal server names for The 420 Lobby.

For the holiday season the bot decorates every human member's server
nickname with a festive style that changes across December, and puts
everyone's original name back on January 2. Members can take their own
seasonal name off (or put it back) at any time from a persistent panel,
and can arrange the current phase's decoration pieces themselves —
placement and piece choice only, never free text — from the same panel.

State lives in one CAS-backed guild config blob (``seasonal_nicknames_v1``),
the same store pattern as ``community_lfg_now`` — no new tables:

- ``enabled``: bool, the master switch for this guild.
- ``phase``: the phase key most recently applied ("" before the first run).
- ``snapshot``: ``{user_id: {"nick": original nick or None, "base": str}}``
  taken at enable time. ``base`` is the name decorations are computed from
  (the snapshot nick when set, otherwise the member's display name at
  snapshot time), so a decoration is NEVER computed from an already
  decorated name and can never stack across phases or re-applies.
- ``opted_out``: user ids who took their seasonal name off. Phase
  re-applies always skip them.
- ``layouts``: ``{user_id: {"placement": str, "pieces": list | None}}`` —
  per-member "Make my own" arrangements. ``placement`` is one of
  ``default`` / ``front`` / ``back`` / ``both``; ``pieces`` is the subset
  of the current phase's decoration pieces the member picked, or None
  for "all of this phase's pieces". Rollover rule (simple and
  predictable): the placement carries into every later phase verbatim;
  the piece subset is intersected with the new phase's pieces, and when
  that intersection is empty the member gets the new phase's full piece
  set. A member with a saved layout who puts their seasonal name back
  gets their layout, not the phase default.
- ``panel``: ``{"channel_id": int, "message_id": int}`` for the member panel.
- ``last_run``: counts/reasons recorded by the most recent apply or restore.
- ``last_applied``: nicknames the bot successfully set and still owns.
- ``ownership_tracked``: distinguishes migrated state from a legacy receipt.
- ``restore_due``: the season's Eastern restore date. A restore in progress
  keeps only retryable members in ``last_applied``.

The feature is enabled for The 420 Lobby only. Other guilds are refused by
``ALLOWED_GUILD_IDS`` no matter what their config says.

Phases (America/New_York local dates):
- Dec 8-14:   "🎄 {base}"
- Dec 15-21:  "❄️ {base} ❄️"
- Dec 22-23:  "{base} 🎁"
- Dec 24-25:  "❄️ 🎄 {base} 🎁 ❄️"
- Dec 26-Jan 1: "❄️ {base}"
- Jan 2: restore every original name exactly, then disable.

Humans only. Bots are never snapshotted or edited, the guild owner is
always skipped (Discord forbids changing the server owner's nickname),
and anyone Discord refuses is recorded in the run result with the reason.
"""

import asyncio
import time
from collections import defaultdict
from datetime import date, datetime
from functools import wraps
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import discord

from .guild_config import compare_and_swap_guild_config_key, get_guild_config
from .ui.picker import DankMultiPickerView, DankPickerView, make_choice

STATE_KEY = "seasonal_nicknames_v1"
ALLOWED_GUILD_IDS = frozenset({1514374173517152418})
PANEL_CHANNEL_ID = 1516797399002124359
EASTERN = ZoneInfo("America/New_York")
NICK_LIMIT = 32
MAX_SNAPSHOT_MEMBERS = 1000
EDIT_DELAY_SECONDS = 0.35
WORKER_TICK_SECONDS = 60
WORKER_SWEEP_SECONDS = 1800
_MAX_ATTEMPTS = 3
_TASK: asyncio.Task | None = None
_STARTED_BOTS: set[int] = set()
_GUILD_LOCKS: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
# The only season that could have been written before restore_due existed.
_LEGACY_RESTORE_DUE = date(2027, 1, 2)
_OWNERSHIP_CHECKPOINT_EDITS = 16

PHASE_TEMPLATES: dict[str, str] = {
    "tree": "🎄 {base}",
    "snow": "❄️ {base} ❄️",
    "gift": "{base} 🎁",
    "full": "❄️ 🎄 {base} 🎁 ❄️",
    "snow_single": "❄️ {base}",
}
RESTORE_PHASE = "restore"

# Each phase's decoration pieces, split the way the default style places
# them. "Make my own" layouts rearrange THESE pieces and no others — a
# member can never type or invent decoration text.
PHASE_PIECES: dict[str, dict[str, list[str]]] = {
    "tree": {"front": ["🎄"], "back": []},
    "snow": {"front": ["❄️"], "back": ["❄️"]},
    "gift": {"front": [], "back": ["🎁"]},
    "full": {"front": ["❄️", "🎄"], "back": ["🎁", "❄️"]},
    "snow_single": {"front": ["❄️"], "back": []},
}
PIECE_NAMES: dict[str, str] = {"🎄": "Tree", "❄️": "Snowflake", "🎁": "Gift"}
PLACEMENTS = ("default", "front", "back", "both")
PLACEMENT_LABELS: dict[str, str] = {
    "default": "This week's default",
    "front": "In front",
    "back": "At the back",
    "both": "Both sides",
}

REMOVE_CUSTOM_ID = "dank:seasonal-names:remove:v1"
BACK_CUSTOM_ID = "dank:seasonal-names:back:v1"
CUSTOM_CUSTOM_ID = "dank:seasonal-names:custom:v1"


class SeasonalNamesError(RuntimeError):
    pass


def _id(value: Any) -> int:
    try:
        raw = str(value or "").strip()
        return int(raw) if raw.isdecimal() and 0 < len(raw) <= 20 and int(raw) > 0 else 0
    except (TypeError, ValueError):
        return 0


def _is_unavailable(cfg: Any) -> bool:
    return isinstance(cfg, Mapping) and str(cfg.get("source", "")).startswith("unavailable:")


def phase_for_date(day: Any) -> str | None:
    """Phase key for a date/datetime, or None outside the season window.

    Accepts a ``datetime.date`` or ``datetime``; datetimes are converted to
    America/New_York first so the phase flips at Eastern midnight.
    """
    if isinstance(day, datetime):
        day = day.astimezone(EASTERN).date() if day.tzinfo else day.date()
    month, dom = int(day.month), int(day.day)
    md = (month, dom)
    if (12, 8) <= md <= (12, 14):
        return "tree"
    if (12, 15) <= md <= (12, 21):
        return "snow"
    if (12, 22) <= md <= (12, 23):
        return "gift"
    if (12, 24) <= md <= (12, 25):
        return "full"
    if (12, 26) <= md <= (12, 31) or md == (1, 1):
        return "snow_single"
    if md == (1, 2):
        return RESTORE_PHASE
    return None


def _display_len(text: str) -> int:
    """Length the way Discord counts it: UTF-16 code units.

    A tree emoji is one Python character but two Discord characters, and
    the snowflake plus its variation selector is two of each — counting
    Python characters would let decorated names overflow the 32 limit.
    """
    return len(str(text).encode("utf-16-le")) // 2


def _truncate_to(text: str, room: int) -> str:
    out: list[str] = []
    used = 0
    for char in str(text):
        width = _display_len(char)
        if used + width > room:
            break
        out.append(char)
        used += width
    return "".join(out)


def phase_pieces(phase: str) -> list[str]:
    """A phase's distinct decoration pieces, in canonical order."""
    layout = PHASE_PIECES.get(str(phase or ""))
    if not layout:
        return []
    pieces: list[str] = []
    for piece in layout["front"] + layout["back"]:
        if piece not in pieces:
            pieces.append(piece)
    return pieces


def normalize_layout(layout: Any) -> dict[str, Any] | None:
    """Normalize a stored/chosen layout; None means "phase default"."""
    if not isinstance(layout, Mapping):
        return None
    placement = str(layout.get("placement") or "default")
    if placement not in PLACEMENTS:
        placement = "default"
    raw_pieces = layout.get("pieces")
    pieces: list[str] | None = None
    if isinstance(raw_pieces, (list, tuple)):
        pieces = [str(piece) for piece in raw_pieces if str(piece or "")]
    return {"placement": placement, "pieces": pieces}


def layout_parts(phase: str, layout: Any) -> tuple[list[str], list[str]]:
    """Resolve (front pieces, back pieces) for a phase + member layout.

    Rollover rule: placement persists verbatim across phases. The saved
    piece subset is intersected with the phase's own pieces; an empty
    intersection (or no saved subset) means the phase's full piece set.
    """
    spec = PHASE_PIECES.get(str(phase or ""))
    if not spec:
        return [], []
    available = phase_pieces(phase)
    normalized = normalize_layout(layout)
    if normalized is None:
        return list(spec["front"]), list(spec["back"])
    saved = normalized["pieces"]
    if saved is None:
        chosen = list(available)
    else:
        chosen = [piece for piece in available if piece in saved]
        if not chosen:
            chosen = list(available)
    placement = normalized["placement"]
    if placement == "front":
        return chosen, []
    if placement == "back":
        return [], chosen
    if placement == "both":
        return list(chosen), list(chosen)
    front = [piece for piece in spec["front"] if piece in chosen]
    back = [piece for piece in spec["back"] if piece in chosen]
    return front, back


def decorate_with_layout(base: str, phase: str, layout: Any) -> str:
    """Apply a phase's pieces (arranged by ``layout``) to an ORIGINAL base.

    The base is truncated so the finished nickname never exceeds Discord's
    32-character limit, counted in UTF-16 units. The base is always the
    snapshot original, never a current nickname, so nothing can stack.
    """
    text = str(base or "").strip()
    if str(phase or "") not in PHASE_PIECES or not text:
        return _truncate_to(text, NICK_LIMIT)
    front, back = layout_parts(phase, layout)
    front_text = " ".join(front)
    back_text = " ".join(back)
    overhead = _display_len(front_text) + _display_len(back_text)
    if front_text:
        overhead += 1
    if back_text:
        overhead += 1
    room = max(1, NICK_LIMIT - overhead)
    trimmed = _truncate_to(text, room).rstrip()
    parts = [part for part in (front_text, trimmed, back_text) if part]
    return " ".join(parts)


def decorate(base: str, phase: str) -> str:
    """Apply one phase's default decoration to an ORIGINAL base name."""
    return decorate_with_layout(base, phase, None)


def build_snapshot(members: Any) -> dict[str, dict[str, Any]]:
    """Snapshot {user_id: {"nick": ..., "base": ...}} for human members."""
    snapshot: dict[str, dict[str, Any]] = {}
    for member in members or []:
        if getattr(member, "bot", False):
            continue
        user_id = _id(getattr(member, "id", 0))
        if not user_id:
            continue
        nick = getattr(member, "nick", None)
        nick = str(nick) if nick else None
        base = nick or str(getattr(member, "display_name", "") or "")
        if not base:
            user = getattr(member, "user", None)
            base = str(getattr(user, "display_name", "") or getattr(member, "name", "") or "")
        snapshot[str(user_id)] = {"nick": nick, "base": base}
        if len(snapshot) >= MAX_SNAPSHOT_MEMBERS:
            break
    return snapshot


def parse_state(cfg: Any) -> dict[str, Any]:
    """Normalize the stored blob; bad rows degrade to a disabled state."""
    row = cfg.get(STATE_KEY) if isinstance(cfg, Mapping) else None
    state: dict[str, Any] = {
        "enabled": False,
        "phase": "",
        "snapshot": {},
        "opted_out": set(),
        "layouts": {},
        "panel": {"channel_id": 0, "message_id": 0},
        "last_run": {},
        "last_applied": {},
        "ownership_tracked": False,
        "restore_due": "",
    }
    if not isinstance(row, Mapping):
        return state
    enabled = row.get("enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
    state["enabled"] = bool(enabled)
    state["phase"] = str(row.get("phase") or "")
    raw_snapshot = row.get("snapshot")
    if isinstance(raw_snapshot, Mapping):
        for user_key, entry in raw_snapshot.items():
            user_id = _id(user_key)
            if not user_id or not isinstance(entry, Mapping):
                continue
            nick = entry.get("nick")
            state["snapshot"][str(user_id)] = {
                "nick": str(nick) if nick else None,
                "base": str(entry.get("base") or ""),
            }
    raw_opted = row.get("opted_out")
    if isinstance(raw_opted, (list, tuple, set)):
        state["opted_out"] = {_id(item) for item in raw_opted if _id(item)}
    raw_layouts = row.get("layouts")
    if isinstance(raw_layouts, Mapping):
        for user_key, entry in raw_layouts.items():
            user_id = _id(user_key)
            normalized = normalize_layout(entry)
            if user_id and normalized is not None:
                state["layouts"][str(user_id)] = normalized
    raw_panel = row.get("panel")
    if isinstance(raw_panel, Mapping):
        state["panel"] = {
            "channel_id": _id(raw_panel.get("channel_id")),
            "message_id": _id(raw_panel.get("message_id")),
        }
    if isinstance(row.get("last_run"), Mapping):
        state["last_run"] = dict(row["last_run"])
    state["ownership_tracked"] = row.get("ownership_tracked") is True
    raw_applied = row.get("last_applied")
    if state["ownership_tracked"] and isinstance(raw_applied, Mapping):
        state["last_applied"] = {
            key: nick for key, nick in raw_applied.items()
            if key in state["snapshot"] and isinstance(nick, str) and 0 < _display_len(nick) <= NICK_LIMIT
        }
    try:
        state["restore_due"] = date.fromisoformat(str(row.get("restore_due", ""))).isoformat()
    except ValueError:
        pass
    return state


def _state_payload(state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "enabled": bool(state.get("enabled")),
        "phase": str(state.get("phase") or ""),
        "snapshot": {
            str(user_id): {
                "nick": entry.get("nick"),
                "base": str(entry.get("base") or ""),
            }
            for user_id, entry in sorted((state.get("snapshot") or {}).items())
        },
        "opted_out": [str(user_id) for user_id in sorted(state.get("opted_out") or set())],
        "layouts": {
            str(user_id): {
                "placement": str(entry.get("placement") or "default"),
                "pieces": (
                    [str(piece) for piece in entry["pieces"]]
                    if isinstance(entry.get("pieces"), (list, tuple))
                    else None
                ),
            }
            for user_id, entry in sorted((state.get("layouts") or {}).items())
            if isinstance(entry, Mapping)
        },
        "panel": {
            "channel_id": str((state.get("panel") or {}).get("channel_id") or ""),
            "message_id": str((state.get("panel") or {}).get("message_id") or ""),
        },
        "last_run": dict(state.get("last_run") or {}),
        "last_applied": dict(state.get("last_applied") or {}),
        "ownership_tracked": state.get("ownership_tracked") is True,
        "restore_due": str(state.get("restore_due") or ""),
    }


async def _mutate_state(guild_id: int, mutate) -> dict[str, Any]:
    """CAS loop: read state, apply ``mutate`` (may raise), write it back.

    Persistence safeguard (from the 2026-12-08 first-apply incident, where
    a CAS write reported success but did not stick): after a winning CAS
    the stored key is re-read and compared against what was written. A
    mismatch retries the whole mutation; success is only reported once
    the re-read matches, so no caller can be told a choice was saved
    when it was not.
    """
    for _ in range(_MAX_ATTEMPTS):
        cfg = await get_guild_config(guild_id, refresh=True)
        if _is_unavailable(cfg):
            raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
        current = cfg.get(STATE_KEY) if isinstance(cfg, Mapping) else None
        state = parse_state(cfg)
        # Snapshot BEFORE mutating: every mutator in this module edits the
        # state dict in place and returns it, so comparing the mutated
        # dict against itself would always look like "no change" and the
        # write would silently never happen (the real mechanism behind
        # the 2026-12-08 first-apply state loss).
        before = _state_payload(state)
        updated = mutate(state)
        if updated is None or _state_payload(updated) == before:
            return state
        won, _ = await compare_and_swap_guild_config_key(
            guild_id, STATE_KEY, expected=current,
            value=_state_payload(updated),
            source="seasonal_nicknames",
        )
        if not won:
            continue
        check = await get_guild_config(guild_id, refresh=True)
        if _is_unavailable(check):
            # CAS alone does not verify that the settings persisted.
            continue
        if _state_payload(parse_state(check)) == _state_payload(updated):
            return updated
        # The write did not stick (or was overwritten). Loop and retry
        # the mutation against the freshest stored state.
    raise SeasonalNamesError("Seasonal name settings changed repeatedly. Try again shortly.")


def target_nick(state: Mapping[str, Any], user_id: int, phase: str) -> str | None:
    """The nickname a member should carry in ``phase`` (None = no change set).

    A member's saved "Make my own" layout is honored when one exists;
    everyone else gets the phase default.
    """
    entry = (state.get("snapshot") or {}).get(str(int(user_id)))
    if not isinstance(entry, Mapping):
        return None
    layout = (state.get("layouts") or {}).get(str(int(user_id)))
    return decorate_with_layout(str(entry.get("base") or ""), phase, layout)


def original_nick(state: Mapping[str, Any], user_id: int) -> Any:
    """The exact nickname to restore: the snapshot nick, None clears it."""
    entry = (state.get("snapshot") or {}).get(str(int(user_id)))
    if not isinstance(entry, Mapping):
        return None
    return entry.get("nick")


def _skip_reason(guild: Any, member: Any) -> str | None:
    if member is None:
        return "not_in_guild"
    if getattr(member, "bot", False):
        return "bot"
    if _id(getattr(guild, "owner_id", 0)) and _id(getattr(member, "id", 0)) == _id(guild.owner_id):
        return "guild_owner"
    return None


def _serialized(func):
    @wraps(func)
    async def run(guild, *args, **kwargs):
        async with _GUILD_LOCKS[int(guild.id)]:
            return await func(guild, *args, **kwargs)
    return run


async def _load_state(guild: Any) -> dict[str, Any]:
    cfg = await get_guild_config(int(guild.id), refresh=True)
    if _is_unavailable(cfg):
        raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
    return parse_state(cfg)


def _due_date(state: Mapping[str, Any]) -> date:
    return date.fromisoformat(state["restore_due"]) if state.get("restore_due") else _LEGACY_RESTORE_DUE


def _legacy_ownership(state: Mapping[str, Any]) -> dict[str, str]:
    """Infer only unambiguous candidates from the previous full apply receipt.

    A matching festive string on its own is not sufficient evidence. Trust a
    same-phase receipt only when every snapshot member is accounted for by an
    acknowledged edit or named skip; no unknown "already" or opt-out bucket.
    Layouts can have changed after the receipt, so don't infer those entries.
    """
    phase = state.get("phase")
    receipt = state.get("last_run") or {}
    snapshot = state.get("snapshot") or {}
    if (
        phase not in PHASE_TEMPLATES or receipt.get("action") != "apply"
        or receipt.get("phase") != phase or receipt.get("already") != 0
        or receipt.get("opted_out") != 0 or type(receipt.get("applied")) is not int
    ):
        return {}
    skips = receipt.get("skipped")
    if not isinstance(skips, list) or not all(isinstance(x, Mapping) for x in skips):
        return {}
    excluded = {str(row.get("user_id")) for row in skips}
    if not excluded <= snapshot.keys() or len(excluded) != len(skips):
        return {}
    if receipt["applied"] != len(snapshot) - len(excluded):
        return {}
    layouts = state.get("layouts") or {}
    opted_out = state.get("opted_out") or set()
    return {
        key: decorate(str(entry.get("base") or ""), phase)
        for key, entry in snapshot.items()
        if key not in excluded and key not in layouts and _id(key) not in opted_out
    }


def _ensure_ownership(state: dict[str, Any]) -> dict[str, Any]:
    if not state.get("ownership_tracked"):
        state["last_applied"] = _legacy_ownership(state)
        state["ownership_tracked"] = True
    if not state.get("restore_due"):
        state["restore_due"] = _LEGACY_RESTORE_DUE.isoformat()
    return state


def _discord_failure(exc: Exception) -> str:
    if isinstance(exc, discord.NotFound):
        return "not_in_guild"
    if isinstance(exc, discord.Forbidden):
        return "forbidden"
    if isinstance(exc, discord.HTTPException):
        return f"http_{exc.status}"
    return type(exc).__name__


def _retryable(reason: str) -> bool:
    if reason in {"not_in_guild", "bot", "guild_owner", "forbidden"}:
        return False
    if reason.startswith("http_") and reason[5:].isdigit():
        status = int(reason[5:])
        return status >= 500 or status in {408, 409, 425, 429}
    return True


async def _current_member(guild: Any, user_id: int) -> tuple[Any, str | None]:
    # Discord's cache can trail a manual nickname change. Read the member
    # immediately before comparing, and never edit if that read isn't safe.
    try:
        if hasattr(guild, "fetch_member"):
            member = await guild.fetch_member(user_id)
        else:
            member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
    except Exception as exc:
        return None, _discord_failure(exc)
    return member, _skip_reason(guild, member)


async def _edit_nick(member: Any, nick: str | None) -> str | None:
    """Edit one nickname; return None on success or a short skip reason."""
    try:
        await member.edit(nick=nick, reason="Seasonal server names")
        return None
    except Exception as exc:  # never let one member abort the sweep
        return _discord_failure(exc)


async def apply_phase(
    guild: Any, phase: str, *, state: Mapping[str, Any] | None = None,
    initial: bool = False, checkpoint=None,
) -> dict[str, Any]:
    """Initial enrollment uses the snapshot; rollover edits bot-owned names only."""
    if phase not in PHASE_TEMPLATES:
        raise SeasonalNamesError(f"Unknown seasonal phase: {phase!r}")
    if state is None:
        state = await _load_state(guild)
    owned = dict(state.get("last_applied") or {})
    result: dict[str, Any] = {
        "action": "apply", "phase": phase, "applied": 0, "already": 0,
        "opted_out": 0, "preserved": 0, "skipped": [],
    }
    opted_out = state.get("opted_out") or set()
    dirty = 0
    for user_key, entry in sorted((state.get("snapshot") or {}).items()):
        user_id = _id(user_key)
        if user_id in opted_out:
            result["opted_out"] += 1
            continue
        if not initial and user_key not in owned:
            result["preserved"] += 1
            continue
        member, reason = await _current_member(guild, user_id)
        if reason:
            result["skipped"].append({"user_id": user_key, "reason": reason})
            continue
        wanted = target_nick(state, user_id, phase)
        if wanted is None:
            continue
        current = getattr(member, "nick", None)
        expected = entry.get("nick") if initial and user_key not in owned else owned.get(user_key)
        if current != expected:
            # A manual edit (including clearing a nickname) beats the bot.
            if user_key in owned:
                del owned[user_key]
                dirty += 1
            result["preserved"] += 1
        elif current == wanted:
            result["already"] += 1
        else:
            reason = await _edit_nick(member, wanted)
            if reason:
                result["skipped"].append({"user_id": user_key, "reason": reason})
            else:
                owned[user_key] = wanted
                dirty += 1
                result["applied"] += 1
            await asyncio.sleep(EDIT_DELAY_SECONDS)
        if checkpoint is not None and dirty >= _OWNERSHIP_CHECKPOINT_EDITS:
            await checkpoint(owned)
            dirty = 0
    if checkpoint is not None and dirty:
        await checkpoint(owned)
    return result


async def restore_all(
    guild: Any, *, state: Mapping[str, Any] | None = None, pending: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Restore only proven bot edits; retain temporary failures for another sweep."""
    if state is None:
        state = await _load_state(guild)
    owned = state.get("last_applied") or {}
    result: dict[str, Any] = {
        "action": "restore", "restored": 0, "already": 0, "preserved": 0,
        "retry_pending": 0, "skipped": [],
    }
    opted_out = state.get("opted_out") or set()
    for key, expected in sorted(owned.items()):
        entry = (state.get("snapshot") or {}).get(key)
        if not isinstance(entry, Mapping) or _id(key) in opted_out:
            result["preserved"] += 1
            continue
        member, reason = await _current_member(guild, _id(key))
        if not reason:
            current = getattr(member, "nick", None)
            original = entry.get("nick")
            if current == original:
                result["already"] += 1
                continue
            if current != expected:
                result["preserved"] += 1
                continue
            reason = await _edit_nick(member, original)
            await asyncio.sleep(EDIT_DELAY_SECONDS)
        if not reason:
            result["restored"] += 1
        elif _retryable(reason):
            if pending is not None:
                pending[key] = expected
            result["retry_pending"] += 1
        else:
            result["skipped"].append({"user_id": key, "reason": reason})
    return result


async def _apply_and_record(guild: Any, phase: str, state: Mapping[str, Any], *, initial=False):
    async def checkpoint(owned):
        def record(latest):
            latest["last_applied"] = dict(owned)
            return latest
        await _mutate_state(int(guild.id), record)

    result = await apply_phase(guild, phase, state=state, initial=initial, checkpoint=checkpoint)

    def finish(latest):
        latest["phase"] = phase
        latest["last_run"] = result
        return latest

    await _mutate_state(int(guild.id), finish)
    return result


@_serialized
async def enable_and_apply(guild: Any) -> dict[str, Any]:
    """Staff action: enroll once without replacing an active season's snapshot."""
    if int(guild.id) not in ALLOWED_GUILD_IDS:
        raise SeasonalNamesError("Seasonal server names are only enabled for The 420 Lobby.")
    today = datetime.now(EASTERN).date()
    phase = phase_for_date(today)
    if phase not in PHASE_TEMPLATES:
        raise SeasonalNamesError("Today is outside the seasonal name window (Dec 8 - Jan 1).")
    due = date(today.year + (today.month == 12), 1, 2)
    existing = await _load_state(guild)
    if existing.get("enabled") or (existing.get("snapshot") and _due_date(existing) == due):
        raise SeasonalNamesError("This season already has a snapshot. Apply now will not replace it.")
    members = list(getattr(guild, "members", []) or [])
    if not members and hasattr(guild, "fetch_members"):
        members = [member async for member in guild.fetch_members(limit=None)]
    snapshot = build_snapshot(members)
    if not snapshot:
        raise SeasonalNamesError("No human members were found to snapshot.")

    def enroll(state):
        if state.get("enabled") or (state.get("snapshot") and _due_date(state) == due):
            raise SeasonalNamesError("This season already has a snapshot. Apply now will not replace it.")
        state.update({
            "enabled": True, "phase": "", "snapshot": snapshot, "opted_out": set(),
            "layouts": {}, "last_applied": {}, "ownership_tracked": True,
            "restore_due": due.isoformat(), "last_run": {},
        })
        return state

    state = await _mutate_state(int(guild.id), enroll)
    return await _apply_and_record(guild, phase, state, initial=True)


async def _restore_and_record(guild: Any) -> dict[str, Any]:
    def start(state):
        if not state.get("snapshot"):
            raise SeasonalNamesError("There is no seasonal name snapshot to restore from.")
        _ensure_ownership(state)
        state["phase"] = RESTORE_PHASE  # persist manual restore intent across a restart
        state["enabled"] = True
        return state

    state = await _mutate_state(int(guild.id), start)
    pending: dict[str, str] = {}
    result = await restore_all(guild, state=state, pending=pending)
    previous = state.get("last_run") or {}
    if previous.get("action") == "restore":
        for key in ("restored", "already", "preserved"):
            count = previous.get(key)
            if type(count) is int and count >= 0:
                result[key] += count
        skips = previous.get("skipped")
        if isinstance(skips, list):
            result["skipped"] = [row for row in skips if isinstance(row, Mapping)] + result["skipped"]

    def finish(latest):
        latest["enabled"] = bool(pending)
        latest["phase"] = RESTORE_PHASE if pending else ""
        latest["last_applied"] = pending
        latest["last_run"] = result
        return latest

    await _mutate_state(int(guild.id), finish)
    return result


@_serialized
async def restore_everyone_now(guild: Any) -> dict[str, Any]:
    """Staff action: restore bot-owned names and keep temporary failures queued."""
    if int(guild.id) not in ALLOWED_GUILD_IDS:
        raise SeasonalNamesError("Seasonal server names are only enabled for The 420 Lobby.")
    return await _restore_and_record(guild)


@_serialized
async def member_opt_out(guild: Any, member: Any) -> str:
    """Panel action: restore this member's original name and remember it."""
    user_id = int(member.id)
    state = _ensure_ownership(await _load_state(guild))
    if not state.get("enabled") or state.get("phase") == RESTORE_PHASE:
        raise SeasonalNamesError("Seasonal names are not turned on right now.")
    entry = (state.get("snapshot") or {}).get(str(user_id))
    if not isinstance(entry, Mapping):
        raise SeasonalNamesError("You do not have a seasonal name to take off.")
    member, reason = await _current_member(guild, user_id)
    if reason == "guild_owner":
        raise SeasonalNamesError("Discord does not let the bot change the server owner's name.")
    if reason:
        raise SeasonalNamesError("Your name could not be changed right now. Try again shortly.")
    expected = state["last_applied"].get(str(user_id))
    changed = expected is not None and getattr(member, "nick", None) == expected
    if changed:
        failure = await _edit_nick(member, entry.get("nick"))
        if failure:
            raise SeasonalNamesError("Discord would not change your name right now. Try again shortly.")

    def apply(state):
        _ensure_ownership(state)
        state["opted_out"].add(user_id)
        state["last_applied"].pop(str(user_id), None)
        return state

    await _mutate_state(int(guild.id), apply)
    if changed:
        return "Your original name is back, and seasonal names are off for you."
    return "Seasonal names are off for you. Your current name was left as it is."


@_serialized
async def member_opt_in(guild: Any, member: Any) -> str:
    """Panel action: re-apply the current phase style for this member."""
    user_id = int(member.id)
    state = _ensure_ownership(await _load_state(guild))
    if not state.get("enabled") or state.get("phase") == RESTORE_PHASE:
        raise SeasonalNamesError("Seasonal names are not turned on right now.")
    phase = phase_for_date(datetime.now(EASTERN))
    if phase is None or phase == RESTORE_PHASE or phase not in PHASE_TEMPLATES:
        raise SeasonalNamesError("There is no seasonal style to put back today.")
    entry = (state.get("snapshot") or {}).get(str(user_id))
    if not isinstance(entry, Mapping):
        raise SeasonalNamesError("You do not have a seasonal name to put back.")
    member, reason = await _current_member(guild, user_id)
    if reason == "guild_owner":
        raise SeasonalNamesError("Discord does not let the bot change the server owner's name.")
    if reason:
        raise SeasonalNamesError("Your name could not be changed right now. Try again shortly.")

    wanted = target_nick(state, user_id, phase)
    failure = await _edit_nick(member, wanted)
    if failure:
        raise SeasonalNamesError("Discord would not change your name right now. Try again shortly.")

    def apply(state):
        _ensure_ownership(state)
        state["opted_out"].discard(user_id)
        state["last_applied"][str(user_id)] = wanted
        return state

    await _mutate_state(int(guild.id), apply)
    return "Your seasonal name is back on. Welcome back to the festivities!"


@_serialized
async def member_make_own(guild: Any, member: Any, *, placement: str, pieces: Any) -> str:
    """Panel action: save this member's own layout and put it on.

    The member only ever chooses placement and which of the CURRENT
    phase's pieces to use — never name text. The base is always the
    snapshot original. Choosing a layout turns the seasonal name back
    on for a member who had taken it off.
    """
    user_id = int(member.id)
    state = _ensure_ownership(await _load_state(guild))
    if not state.get("enabled") or state.get("phase") == RESTORE_PHASE:
        raise SeasonalNamesError("Seasonal names are not turned on right now.")
    phase = phase_for_date(datetime.now(EASTERN))
    if phase is None or phase == RESTORE_PHASE or phase not in PHASE_TEMPLATES:
        raise SeasonalNamesError("There is no seasonal style to arrange today.")
    entry = (state.get("snapshot") or {}).get(str(user_id))
    if not isinstance(entry, Mapping):
        raise SeasonalNamesError("You do not have a seasonal name to arrange.")
    member, reason = await _current_member(guild, user_id)
    if reason == "guild_owner":
        raise SeasonalNamesError("Discord does not let the bot change the server owner's name.")
    if reason:
        raise SeasonalNamesError("Your name could not be changed right now. Try again shortly.")
    placement = str(placement or "default")
    if placement not in PLACEMENTS:
        raise SeasonalNamesError("That arrangement is not one of the choices.")
    available = phase_pieces(phase)
    if pieces is None:
        chosen: list[str] | None = None
    else:
        chosen = [piece for piece in available if piece in {str(p) for p in pieces}]
        if not chosen:
            raise SeasonalNamesError("Pick at least one of this week's pieces.")
    layout = {"placement": placement, "pieces": chosen}
    wanted = decorate_with_layout(str(entry.get("base") or ""), phase, layout)
    failure = await _edit_nick(member, wanted)
    if failure:
        raise SeasonalNamesError("Discord would not change your name right now. Try again shortly.")

    def apply(state):
        _ensure_ownership(state)
        state["layouts"][str(user_id)] = layout
        state["opted_out"].discard(user_id)
        state["last_applied"][str(user_id)] = wanted
        return state

    await _mutate_state(int(guild.id), apply)
    return (
        f"Your seasonal name is now **{wanted}**. Your arrangement is saved "
        "and carries into each new week's style — the placement stays, and "
        "your pieces carry over when the new week uses them too."
    )


def panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎄 Seasonal Server Names",
        description=(
            "For the holiday season, everyone in the server got a festive "
            "version of their server name. The style changes a few times "
            "through December. Starting January 2, the bot restores the names "
            "it still controls. A name you changed yourself is left alone.\n\n"
            "**Do not love it?** Tap **Take my seasonal name off** and your "
            "name goes back if it still has the bot's decoration. Your "
            "opt-out lasts for the rest of the season.\n\n"
            "**Changed your mind?** Tap **Put my seasonal name back** any "
            "time and the current festive style goes right back on.\n\n"
            "**Want it your way?** Tap **Make my own** to arrange this "
            "week's style yourself — choose whether the decorations go in "
            "front, at the back, or on both sides, and (in weeks with more "
            "than one decoration) which pieces to use. You never type a "
            "name; your original name stays the base, and your arrangement "
            "is saved and follows each new week's style."
        ),
        color=discord.Color.green(),
    )
    embed.set_footer(text="Your choice is saved either way — no questions, no hard feelings.")
    return embed


class SeasonalNamesPanelView(discord.ui.View):
    """Persistent member panel: exactly three self-service buttons."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Take my seasonal name off",
        style=discord.ButtonStyle.secondary,
        custom_id=REMOVE_CUSTOM_ID,
        emoji="↩️",
    )
    async def remove_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await _panel_dispatch(interaction, action="remove")

    @discord.ui.button(
        label="Put my seasonal name back",
        style=discord.ButtonStyle.success,
        custom_id=BACK_CUSTOM_ID,
        emoji="🎄",
    )
    async def back_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await _panel_dispatch(interaction, action="back")

    @discord.ui.button(
        label="Make my own",
        style=discord.ButtonStyle.primary,
        custom_id=CUSTOM_CUSTOM_ID,
        emoji="✨",
    )
    async def custom_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await _panel_dispatch(interaction, action="custom")


async def _panel_dispatch(interaction: discord.Interaction, *, action: str) -> None:
    guild = interaction.guild
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if guild is None or member is None:
        await interaction.response.send_message(
            "Use these buttons inside the server, on your own account.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True)
    try:
        if int(guild.id) not in ALLOWED_GUILD_IDS:
            raise SeasonalNamesError("Seasonal names are not turned on in this server.")
        cfg = await get_guild_config(int(guild.id), refresh=True)
        if _is_unavailable(cfg):
            raise SeasonalNamesError("Server settings are unavailable. Try again shortly.")
        state = parse_state(cfg)
        if not state.get("enabled"):
            raise SeasonalNamesError("Seasonal names are not turned on right now.")
        if action == "remove":
            message = await member_opt_out(guild, member)
            await interaction.followup.send(message, ephemeral=True)
        elif action == "back":
            message = await member_opt_in(guild, member)
            await interaction.followup.send(message, ephemeral=True)
        else:
            await _open_make_own(interaction, guild, member, state)
    except SeasonalNamesError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
    except Exception:
        await interaction.followup.send(
            "Something went wrong changing your name. Try again shortly.", ephemeral=True
        )


def _make_own_intro(phase: str) -> discord.Embed:
    pieces = " ".join(phase_pieces(phase))
    return discord.Embed(
        title="✨ Make my own seasonal name",
        description=(
            f"This week's decorations are: {pieces}\n\n"
            "Pick where they go — in front, at the back, or on both sides — "
            "and, in a week with more than one piece, which pieces to use. "
            "Your original name is always the base; you never type a name."
        ),
        color=discord.Color.green(),
    )


async def _open_make_own(
    interaction: discord.Interaction, guild: Any, member: Any, state: Mapping[str, Any]
) -> None:
    """Open the ephemeral Make-my-own flow for the current phase.

    Weeks with more than one piece start with a house multi-picker for
    the pieces, then a house picker for placement. Single-piece weeks go
    straight to placement. Pickers are ephemeral and owner-locked to the
    pressing member by the house picker framework.
    """
    phase = phase_for_date(datetime.now(EASTERN))
    if phase is None or phase == RESTORE_PHASE or phase not in PHASE_TEMPLATES:
        raise SeasonalNamesError("There is no seasonal style to arrange today.")
    entry = (state.get("snapshot") or {}).get(str(int(member.id)))
    if not isinstance(entry, Mapping):
        raise SeasonalNamesError("You do not have a seasonal name to arrange.")
    pieces = phase_pieces(phase)
    current = (state.get("layouts") or {}).get(str(int(member.id)))
    if len(pieces) > 1:
        saved = (current or {}).get("pieces")
        effective = saved if isinstance(saved, list) and saved else pieces
        choices = [
            make_choice(
                label=f"{piece} {PIECE_NAMES.get(piece, 'Decoration')}",
                value=piece,
                description="Tap to include this piece in your name.",
                emoji=piece,
                default=piece in effective,
            )
            for piece in pieces
        ]

        async def on_pieces(pick: discord.Interaction, values: list[str]) -> None:
            chosen = [piece for piece in pieces if piece in set(values)]
            if not chosen:
                await pick.response.send_message(
                    "Pick at least one of this week's pieces.", ephemeral=True
                )
                return
            await _send_placement_picker(
                pick, member=member, phase=phase, pieces=chosen, current=current
            )

        view = DankMultiPickerView(
            author_id=int(member.id),
            choices=choices,
            on_pick=on_pieces,
            custom_id="dank:seasonal-names:pieces",
            placeholder="Which of this week's pieces do you want?",
            title="Make my own — pick your pieces",
            min_values=1,
            max_values=len(pieces),
        )
        await interaction.followup.send(embed=_make_own_intro(phase), view=view, ephemeral=True)
        return
    await _send_placement_picker(
        interaction, member=member, phase=phase, pieces=None, current=current, followup=True
    )


async def _send_placement_picker(
    interaction: discord.Interaction,
    *,
    member: Any,
    phase: str,
    pieces: list[str] | None,
    current: Mapping[str, Any] | None,
    followup: bool = False,
) -> None:
    """Second (or only) Make-my-own step: placement, with live examples."""
    cfg = await get_guild_config(int(interaction.guild.id), refresh=True)
    state = parse_state(cfg)
    entry = (state.get("snapshot") or {}).get(str(int(member.id)))
    base = str((entry or {}).get("base") or "")
    current_placement = str((current or {}).get("placement") or "default")
    choices = []
    for placement in PLACEMENTS:
        example = decorate_with_layout(base, phase, {"placement": placement, "pieces": pieces})
        choices.append(
            make_choice(
                label=PLACEMENT_LABELS[placement],
                value=placement,
                description=example,
                default=placement == current_placement,
            )
        )

    async def on_place(pick: discord.Interaction, value: str) -> None:
        pick_member = pick.user if isinstance(pick.user, discord.Member) else member
        try:
            text = await member_make_own(
                pick.guild, pick_member, placement=value, pieces=pieces
            )
        except SeasonalNamesError as exc:
            text = str(exc)
        except Exception:
            text = "Something went wrong changing your name. Try again shortly."
        if not pick.response.is_done():
            await pick.response.edit_message(content=text, embed=None, view=None)
        else:
            await pick.edit_original_response(content=text, embed=None, view=None)

    view = DankPickerView(
        author_id=int(member.id),
        choices=choices,
        on_pick=on_place,
        custom_id="dank:seasonal-names:placement",
        placeholder="Where should the decorations go?",
        title="Make my own — choose placement",
    )
    if followup:
        await interaction.followup.send(embed=_make_own_intro(phase), view=view, ephemeral=True)
    elif not interaction.response.is_done():
        await interaction.response.send_message(
            embed=_make_own_intro(phase), view=view, ephemeral=True
        )
    else:
        await interaction.followup.send(embed=_make_own_intro(phase), view=view, ephemeral=True)


async def post_panel(guild: Any) -> dict[str, Any]:
    """Staff action: post (or repost) the member panel in the panel channel."""
    channel = guild.get_channel(PANEL_CHANNEL_ID) if hasattr(guild, "get_channel") else None
    if channel is None and hasattr(guild, "fetch_channel"):
        channel = await guild.fetch_channel(PANEL_CHANNEL_ID)
    if channel is None:
        raise SeasonalNamesError("The profile role selector channel could not be found.")
    message = await channel.send(embed=panel_embed(), view=SeasonalNamesPanelView())

    def record(state):
        state["panel"] = {"channel_id": int(channel.id), "message_id": int(message.id)}
        return state

    await _mutate_state(int(guild.id), record)
    return {"channel_id": int(channel.id), "message_id": int(message.id)}


@_serialized
async def _advance_guild(guild: Any) -> None:
    state = await _load_state(guild)
    if not state.get("enabled") or not state.get("snapshot"):
        return
    now = datetime.now(EASTERN)
    guild_id = int(guild.id)
    if state.get("phase") == RESTORE_PHASE or now.date() >= _due_date(state):
        result = await _restore_and_record(guild)
        print(
            f"🎄 seasonal_names guild={guild_id} restored={result['restored']}"
            f" pending={result['retry_pending']}"
        )
        return
    phase = phase_for_date(now)
    if phase not in PHASE_TEMPLATES or phase == state.get("phase"):
        return
    state = await _mutate_state(guild_id, _ensure_ownership)
    result = await _apply_and_record(guild, phase, state)
    print(f"🎄 seasonal_names guild={guild_id} phase={phase} applied={result['applied']}")


async def _daily_check(bot: Any) -> None:
    """Roll over or resume overdue restoration without a same-day dependency."""
    for guild_id in sorted(ALLOWED_GUILD_IDS):
        guild = bot.get_guild(guild_id)
        if guild is not None:
            try:
                await _advance_guild(guild)
            except Exception as exc:
                print(f"⚠️ seasonal_names guild={guild_id} err={type(exc).__name__}")


async def _worker(bot: Any) -> None:
    await bot.wait_until_ready()
    print("🎄 Seasonal names daily worker started (phase rollover + Jan 2 restore)")
    last_sweep = 0.0
    while not bot.is_closed():
        try:
            now = time.monotonic()
            if now - last_sweep >= WORKER_SWEEP_SECONDS:
                last_sweep = now
                await _daily_check(bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"⚠️ seasonal_names sweep err={type(exc).__name__}")
        await asyncio.sleep(WORKER_TICK_SECONDS)


def register_seasonal_nicknames_runtime(bot: Any) -> None:
    """Register the persistent panel view and the daily worker.

    The view is constructed and added inside a one-shot-ready listener —
    never here at registration time. A view built before the event loop is
    running is silently discarded by discord.py and every press times out
    (the 2026-11-23 share-hub panel failure). The bot-attribute flag keeps
    registration idempotent across reconnects, and a failed add_view is
    retried on the next ready.
    """
    ident = id(bot)
    if ident in _STARTED_BOTS:
        return
    _STARTED_BOTS.add(ident)

    async def on_ready() -> None:
        global _TASK
        if not bool(getattr(bot, "_seasonal_names_view_registered", False)):
            bot.add_view(SeasonalNamesPanelView())
            bot._seasonal_names_view_registered = True
            print("🎄 Seasonal names panel view registered")
        if _TASK is None or _TASK.done():
            _TASK = asyncio.create_task(_worker(bot), name="seasonal_nicknames_daily")

    bot.add_listener(on_ready, "on_ready")
