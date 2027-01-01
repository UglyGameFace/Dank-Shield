from __future__ import annotations

"""Leveling snapshot + settings apply for the dashboard (revamp Slice 4).

The leveling settings live in the canonical guild config under
``leveling_settings_v1`` (the one source of truth — see
:mod:`stoney_verify.leveling_service`), and member XP rows live in the
bot's own Postgres (``dank_member_levels``). The dashboard can read
neither store directly, so — exactly like the analytics snapshot
(Slice 3) — it queues bot commands and this module does the work with
the guild in hand:

- ``build_leveling_snapshot`` returns the parsed settings (serialized
  through the service's own ``settings_payload``, so every clamp and
  default matches what the bot runs), the leaderboard with names
  resolved here, and the static choice lists the page renders
  (announcement packs, rank-card colours, the fixed message-XP rule).
- ``apply_leveling_settings`` merges a dashboard patch over the
  CURRENT settings, re-parses the merged payload through
  ``parse_settings`` (so the bot's own validation is the only
  validation), writes it through the one guild-config write path,
  then RE-READS the config and compares every patched field. The
  dashboard reports "saved" only when this returns ``status: ok`` —
  a write that didn't stick is a mismatch, never a success.

Fields the dashboard cannot edit (the double-XP shuffle-bag state,
per-level announce overrides are editable, the bag is not) are carried
through untouched by the merge: the base is the current full payload,
never a blank slate. Switching the announcement pack resets the
shuffle bag, per the leveling service's own rule.
"""

import time
from typing import Any, Mapping

from .guild_config import get_guild_config, upsert_guild_config
from .leveling_announce_packs import ANNOUNCE_PACKS
from .leveling_service import (
    COOLDOWN_SECONDS,
    RANK_CARD_COLORS,
    SETTINGS_KEY,
    XP_MAX,
    XP_MIN,
    LevelingSettings,
    LevelingUnavailable,
    announce_pack_label,
    announce_pack_size,
    leaderboard,
    level_progress,
    parse_settings,
    settings_from_config,
    settings_payload,
)

# Payload keys a dashboard patch may touch. Everything else in the
# payload (announce_pack_bag / announce_pack_last rotation state) is
# runtime state the merge preserves but a patch never sets directly.
EDITABLE_KEYS = frozenset({
    "enabled",
    "voice_xp_per_minute",
    "global_multiplier",
    "reward_mode",
    "remove_rewards_on_drop",
    "rewards",
    "statroles",
    "no_xp_channel_ids",
    "no_xp_role_ids",
    "channel_multipliers",
    "role_multipliers",
    "announce_mode",
    "announce_channel_id",
    "announce_message",
    "announce_pack",
    "rank_card_color",
    "level_announce_messages",
})

LEADERBOARD_LIMIT_MAX = 25  # leveling_service.leaderboard_sync's own cap


def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 10
    return max(1, min(LEADERBOARD_LIMIT_MAX, value))


async def _member_name(guild: Any, user_id: int) -> str | None:
    member = guild.get_member(int(user_id)) if hasattr(guild, "get_member") else None
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(int(user_id))
        except Exception:
            member = None
    if member is None:
        return None
    name = str(getattr(member, "display_name", "") or getattr(member, "name", "") or "").strip()
    return name or None


def _settings_block(settings: LevelingSettings, now_ts: float | None = None) -> dict[str, Any]:
    """settings_payload + the derived facts the page renders."""
    now = time.time() if now_ts is None else float(now_ts)
    block: dict[str, Any] = dict(settings_payload(settings))
    window = settings.double_xp
    if window is None:
        block["double_xp_status"] = None
    elif window.is_active(now):
        block["double_xp_status"] = {
            "state": "active",
            "multiplier": float(window.multiplier),
            "start_ts": float(window.start_ts),
            "end_ts": float(window.end_ts),
            "seconds_remaining": window.seconds_remaining(now),
        }
    elif window.end_ts <= now:
        block["double_xp_status"] = {
            "state": "ended",
            "multiplier": float(window.multiplier),
            "start_ts": float(window.start_ts),
            "end_ts": float(window.end_ts),
            "seconds_remaining": 0,
        }
    else:
        block["double_xp_status"] = {
            "state": "scheduled",
            "multiplier": float(window.multiplier),
            "start_ts": float(window.start_ts),
            "end_ts": float(window.end_ts),
            "seconds_remaining": 0,
            "seconds_until_start": max(0, int(window.start_ts - now)),
        }
    block["announce_pack_label"] = announce_pack_label(settings)
    block["announce_pack_size"] = announce_pack_size(settings)
    # Message XP is a fixed bot rule (leveling_service constants), not a
    # per-guild setting — the dashboard shows it as information, never
    # as an editor, so it travels with the snapshot labelled as fixed.
    block["message_xp"] = {"min": XP_MIN, "max": XP_MAX, "cooldown_seconds": COOLDOWN_SECONDS}
    return block


async def build_leveling_snapshot(guild: Any, limit: Any = 10) -> dict[str, Any]:
    """Dashboard snapshot for one guild's leveling (bot-command path)."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    settings = settings_from_config(config)

    leaderboard_available = True
    entries: list[dict[str, Any]] = []
    try:
        rows = await leaderboard(guild_id, limit=_clamp_limit(limit))
    except LevelingUnavailable:
        leaderboard_available = False
        rows = []
    for row in rows:
        xp = int(row.get("xp") or 0)
        level, into, needed = level_progress(xp)
        entries.append(
            {
                "rank": int(row.get("rank") or 0),
                "user_id": str(row.get("user_id") or ""),
                "name": await _member_name(guild, int(row.get("user_id") or 0)),
                "xp": xp,
                "level": level,
                "into_level": into,
                "next_level_xp": needed,
                "progress_pct": int(round(100 * into / needed)) if needed else 100,
            }
        )

    return {
        "status": "ok",
        "settings": _settings_block(settings),
        "leaderboard_available": leaderboard_available,
        "leaderboard": entries,
        "packs": [
            {"key": key, "label": label, "size": len(messages)}
            for key, (label, messages) in ANNOUNCE_PACKS.items()
        ],
        "rank_card_colors": [
            {"key": key, "label": label, "hex": hex_value}
            for key, (label, hex_value) in RANK_CARD_COLORS.items()
        ],
    }


def _values_match(field: str, intended: Any, actual: Any) -> bool:
    if field == "double_xp":
        if intended is None or actual is None:
            return intended is None and actual is None
        try:
            return (
                abs(float(intended["start_ts"]) - float(actual["start_ts"])) <= 2
                and abs(float(intended["end_ts"]) - float(actual["end_ts"])) <= 2
                and abs(float(intended["multiplier"]) - float(actual["multiplier"])) <= 0.001
            )
        except (KeyError, TypeError, ValueError):
            return False
    return intended == actual


async def apply_leveling_settings(guild: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a dashboard patch into the guild's leveling settings.

    Returns the read-back settings block plus per-field verification:
    ``status`` is ``"ok"`` only when every patched field reads back
    exactly as intended after the write.
    """
    guild_id = int(guild.id)
    current = settings_from_config(await get_guild_config(guild_id))
    merged: dict[str, Any] = dict(settings_payload(current))
    applied: list[str] = []

    patch = dict(patch or {})
    dxp_action = str(patch.pop("double_xp_action", "") or "").strip().lower()
    for key, value in patch.items():
        if key not in EDITABLE_KEYS:
            continue
        if key == "announce_channel_id" and (value is None or value == "" or value == 0 or value == "0"):
            merged.pop("announce_channel_id", None)
        else:
            merged[key] = value
        applied.append(key)

    if dxp_action == "start":
        try:
            hours = float(patch.get("double_xp_hours") or 0)
        except (TypeError, ValueError):
            hours = 0.0
        hours = max(0.25, min(168.0, hours)) if hours > 0 else 1.0
        try:
            multiplier = float(patch.get("double_xp_multiplier") or 2.0)
        except (TypeError, ValueError):
            multiplier = 2.0
        now = time.time()
        merged["double_xp"] = {
            "start_ts": now,
            "end_ts": now + hours * 3600,
            "multiplier": multiplier,
        }
        applied.append("double_xp")
    elif dxp_action == "clear":
        merged.pop("double_xp", None)
        applied.append("double_xp")

    # Switching packs resets the shuffle bag (leveling service rule:
    # every message in the NEW pack must be drawable before repeats).
    parsed = parse_settings(merged)
    if parsed.announce_pack != current.announce_pack:
        merged["announce_pack_bag"] = []
        merged["announce_pack_last"] = -1
        parsed = parse_settings(merged)

    intended = settings_payload(parsed)
    await upsert_guild_config(guild_id, {SETTINGS_KEY: intended})
    saved = settings_from_config(await get_guild_config(guild_id))
    actual = settings_payload(saved)
    mismatches = [
        key for key in applied if not _values_match(key, intended.get(key), actual.get(key))
    ]
    return {
        "status": "ok" if not mismatches else "mismatch",
        "applied": applied,
        "mismatches": mismatches,
        "settings": _settings_block(saved),
    }


__all__ = [
    "EDITABLE_KEYS",
    "apply_leveling_settings",
    "build_leveling_snapshot",
]
