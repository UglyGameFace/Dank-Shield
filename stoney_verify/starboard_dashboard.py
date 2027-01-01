from __future__ import annotations

"""Starboard snapshot + settings apply for the dashboard (revamp Slice 5).

Starboard settings live in the canonical guild config under
``starboard_settings_v1`` (the one source of truth — see
:mod:`stoney_verify.starboard_service`), and the post mapping / stats
live in the bot's own Postgres (``dank_starboard_posts``). The
dashboard can read neither store directly, so — exactly like the
leveling snapshot (Slice 4) — it queues bot commands and this module
does the work with the guild in hand:

- ``build_starboard_snapshot`` returns the parsed settings (serialized
  through the service's own ``settings_payload``, so every clamp and
  default matches what the bot runs), the all-time top starred posts
  and per-member star totals with names resolved here, and a jump
  link per post. The bot stores no message text, so posts are
  identified by author + channel + count + link — never invented
  titles.
- ``apply_starboard_settings`` merges a dashboard patch over the
  CURRENT settings, re-parses the merged payload through
  ``parse_settings`` (so the bot's own validation is the only
  validation), writes it through the one guild-config write path,
  then RE-READS the config and compares every patched field. The
  dashboard reports "saved" only when this returns ``status: ok``.

Two starboard behaviours are bot rules, not settings, and are
therefore never editors here: the author's own reaction never counts
toward the threshold (``effective_count``), and there is no
ignored-roles list (only ignored channels exist in the service).
"""

from typing import Any, Mapping

from .guild_config import get_guild_config, upsert_guild_config
from .starboard_service import (
    SETTINGS_KEY,
    StarboardSettings,
    StarboardUnavailable,
    member_stats,
    parse_settings,
    settings_from_config,
    settings_payload,
    top_posts,
)

# Payload keys a dashboard patch may touch — the full settings payload,
# since every field of StarboardSettings is a real per-guild setting.
EDITABLE_KEYS = frozenset({
    "enabled",
    "channel_id",
    "emoji",
    "threshold",
    "ignored_channel_ids",
    "delete_below_threshold",
})

TOP_LIMIT_MAX = 25


def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 10
    return max(1, min(TOP_LIMIT_MAX, value))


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


def _channel_name(guild: Any, channel_id: int) -> str | None:
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    if channel is None:
        return None
    name = str(getattr(channel, "name", "") or "").strip()
    return name or None


def _jump_url(guild_id: int, channel_id: int, message_id: int) -> str | None:
    if channel_id <= 0 or message_id <= 0:
        return None
    return f"https://discord.com/channels/{int(guild_id)}/{int(channel_id)}/{int(message_id)}"


def _settings_block(settings: StarboardSettings) -> dict[str, Any]:
    return dict(settings_payload(settings))


async def build_starboard_snapshot(guild: Any, limit: Any = 10) -> dict[str, Any]:
    """Dashboard snapshot for one guild's starboard (bot-command path)."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    settings = settings_from_config(config)
    cap = _clamp_limit(limit)

    stats_available = True
    posts: list[dict[str, Any]] = []
    members: list[dict[str, Any]] = []
    try:
        post_rows = await top_posts(guild_id, limit=cap)
        member_rows = await member_stats(guild_id, limit=cap)
    except StarboardUnavailable:
        stats_available = False
        post_rows = []
        member_rows = []
    for row in post_rows:
        author_id = int(row.get("author_id") or 0)
        channel_id = int(row.get("original_channel_id") or 0)
        posts.append(
            {
                "original_message_id": str(row.get("original_message_id") or ""),
                "original_channel_id": str(channel_id or ""),
                "channel_name": _channel_name(guild, channel_id) if channel_id else None,
                "starboard_message_id": str(row.get("starboard_message_id") or ""),
                "star_count": int(row.get("star_count") or 0),
                "author_id": str(author_id or ""),
                "author_name": await _member_name(guild, author_id) if author_id else None,
                "jump_url": _jump_url(guild_id, channel_id, int(row.get("original_message_id") or 0)),
                "board_url": _jump_url(guild_id, settings.channel_id, int(row.get("starboard_message_id") or 0)),
            }
        )
    for row in member_rows:
        author_id = int(row.get("author_id") or 0)
        members.append(
            {
                "author_id": str(author_id or ""),
                "name": await _member_name(guild, author_id) if author_id else None,
                "posts": int(row.get("posts") or 0),
                "stars": int(row.get("stars") or 0),
            }
        )

    return {
        "status": "ok",
        "settings": _settings_block(settings),
        "stats_available": stats_available,
        "top_posts": posts,
        "top_members": members,
    }


async def apply_starboard_settings(guild: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a dashboard patch into the guild's starboard settings.

    Returns the read-back settings block plus per-field verification:
    ``status`` is ``"ok"`` only when every patched field reads back
    exactly as intended after the write (bot clamps included — the
    intended values are the parsed ones, so a clamped write is a
    match, never a mismatch).
    """
    guild_id = int(guild.id)
    current = settings_from_config(await get_guild_config(guild_id))
    merged: dict[str, Any] = dict(settings_payload(current))
    applied: list[str] = []

    for key, value in dict(patch or {}).items():
        if key not in EDITABLE_KEYS:
            continue
        if key == "channel_id" and (value is None or value == "" or value == 0 or value == "0"):
            merged["channel_id"] = 0
        else:
            merged[key] = value
        applied.append(key)

    parsed = parse_settings(merged)
    intended = settings_payload(parsed)
    await upsert_guild_config(guild_id, {SETTINGS_KEY: intended})
    saved = settings_from_config(await get_guild_config(guild_id))
    actual = settings_payload(saved)
    mismatches = [key for key in applied if intended.get(key) != actual.get(key)]
    return {
        "status": "ok" if not mismatches else "mismatch",
        "applied": applied,
        "mismatches": mismatches,
        "settings": _settings_block(saved),
    }


__all__ = [
    "EDITABLE_KEYS",
    "apply_starboard_settings",
    "build_starboard_snapshot",
]
