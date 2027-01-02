from __future__ import annotations

"""Social alerts snapshot + apply for the dashboard's Engagement →
Alerts tab.

Storage (one source of truth, the same paths the Discord panel in
``commands_ext/public_social_alerts.py`` uses):

- Follows live in Postgres (``public.dank_social_follows``), reached
  only through :mod:`stoney_verify.social_alerts_service`
  (``list_follows`` / ``add_follow`` / ``remove_follow``).
- The on/off switch and the destination channel are per-GUILD
  settings in the canonical guild config under
  ``social_alerts_settings_v1`` — there is no per-follow channel and
  no per-follow enabled flag in storage, and this module does not
  invent one: the dashboard's toggle is the guild-wide one, exactly
  like the Discord panel's Turn On / Off button.

Sources, honestly (mirrors the service + runtime):
- ``rss`` — any RSS/Atom feed URL, key-free, polled ~every 10 min.
- ``youtube`` — key-free via the channel RSS feed; channel links/IDs
  only. An @handle cannot be resolved without a YouTube Data API key
  the bot does not have, and ``classify_input`` rejects it.
- ``bluesky`` — key-free via the public AT Protocol API.
- ``twitch`` — fully built (storage, poller, live alerts) but DORMANT
  unless ``TWITCH_CLIENT_ID`` / ``TWITCH_CLIENT_SECRET`` are in the
  bot's environment. Follows may be stored; they are skipped by the
  poller until the keys exist, and the snapshot says so.

Every mutation re-reads through the same service/config paths and
verifies before returning ``status: ok`` — the dashboard reports a
change only on a clean read-back, same contract as the economy and
server-settings slices.
"""

from typing import Any

from .guild_config import get_guild_config, upsert_guild_config
from .social_alerts_service import (
    MAX_FOLLOWS_PER_GUILD,
    SETTINGS_KEY,
    FollowCapReached,
    SocialAlertsSettings,
    SocialAlertsUnavailable,
    add_follow,
    classify_input,
    list_follows,
    parse_keywords,
    remove_follow,
    settings_from_config,
    settings_payload,
    twitch_configured,
)

SOURCE_TYPES = frozenset({"rss", "youtube", "twitch", "bluesky"})


def _sources_block() -> dict[str, Any]:
    twitch_ready = twitch_configured()
    return {
        "rss": {
            "available": True,
            "note": "Any RSS or Atom feed link. Key-free, polled about every 10 minutes.",
        },
        "youtube": {
            "available": True,
            "note": (
                "Key-free through the channel's own RSS feed — paste a channel link "
                "or channel ID. An @handle can't be resolved without a YouTube API "
                "key, which isn't set up."
            ),
        },
        "bluesky": {
            "available": True,
            "note": "Key-free through Bluesky's public API — a handle like name.bsky.social or a bsky.app profile link.",
        },
        "twitch": {
            "available": twitch_ready,
            "note": (
                "Live — polled through the official Twitch API."
                if twitch_ready
                else (
                    "Built but dormant: Twitch needs TWITCH_CLIENT_ID and "
                    "TWITCH_CLIENT_SECRET in the bot's environment, which only "
                    "the server owner can add. Follows can be saved now and "
                    "will start polling once the keys exist."
                )
            ),
        },
    }


def _channel_name(guild: Any, channel_id: int | None) -> str | None:
    if not channel_id:
        return None
    channel = guild.get_channel(int(channel_id)) if hasattr(guild, "get_channel") else None
    if channel is None:
        return None
    name = str(getattr(channel, "name", "") or "").strip()
    return name or None


def _follow_row(follow: dict[str, Any]) -> dict[str, Any]:
    polled = follow.get("last_polled_at")
    if polled is None:
        last_polled = None
    elif hasattr(polled, "isoformat"):
        last_polled = polled.isoformat()
    else:
        last_polled = str(polled)
    return {
        "source_type": str(follow.get("source_type") or ""),
        "source_key": str(follow.get("source_key") or ""),
        "feed_url": str(follow.get("feed_url") or ""),
        "display_name": str(follow.get("display_name") or ""),
        "last_polled_at": last_polled,
        "alert_template": str(follow.get("alert_template") or ""),
        "ping_role_id": int(follow.get("ping_role_id") or 0),
        "keywords": parse_keywords(follow.get("keywords")),
        "twitch_end_mode": str(follow.get("twitch_end_mode") or "summary"),
    }


async def build_alerts_snapshot(guild: Any) -> dict[str, Any]:
    """Dashboard snapshot for one guild's social alerts."""
    guild_id = int(guild.id)
    try:
        config = await get_guild_config(guild_id)
    except Exception:
        return {"status": "storage_unavailable"}
    settings = settings_from_config(config)

    follows_available = True
    rows: list[dict[str, Any]] = []
    try:
        stored = await list_follows(guild_id)
        rows = [_follow_row(follow) for follow in stored]
    except SocialAlertsUnavailable:
        follows_available = False

    return {
        "status": "ok",
        "settings": settings_payload(settings),
        "channel_name": _channel_name(guild, settings.channel_id),
        "follows_available": follows_available,
        "follows": rows,
        "max_follows": MAX_FOLLOWS_PER_GUILD,
        "sources": _sources_block(),
    }


async def _save_settings(guild_id: int, intended: SocialAlertsSettings) -> dict[str, Any]:
    """Write the guild settings through the Discord panel's own path
    (upsert the single config key), re-read, and compare — the same
    save the panel's ``_save_settings`` performs."""
    await upsert_guild_config(guild_id, {SETTINGS_KEY: settings_payload(intended)})
    actual = settings_from_config(await get_guild_config(guild_id))
    return {
        "status": "ok" if actual == intended else "mismatch",
        "settings": settings_payload(actual),
    }


async def add_alert_feed(guild: Any, raw_input: Any, created_by: int) -> dict[str, Any]:
    """Classify a pasted input exactly like the Discord Follow flow,
    store it through the service, then verify it reads back."""
    guild_id = int(guild.id)
    try:
        spec = classify_input(raw_input)
    except ValueError as exc:
        return {"status": "invalid", "error": str(exc)}
    try:
        added = await add_follow(guild_id, spec, int(created_by or 0))
    except FollowCapReached as exc:
        return {"status": "cap_reached", "error": str(exc)}
    except SocialAlertsUnavailable:
        return {"status": "storage_unavailable"}
    try:
        stored = await list_follows(guild_id)
    except SocialAlertsUnavailable:
        return {"status": "storage_unavailable"}
    match = next(
        (f for f in stored if f["source_type"] == spec.source_type and f["source_key"] == spec.source_key),
        None,
    )
    if match is None:
        return {"status": "mismatch", "error": "The follow was written but does not read back."}
    return {
        "status": "ok" if added else "exists",
        "feed": _follow_row(match),
        "snapshot": await build_alerts_snapshot(guild),
    }


async def remove_alert_feed(guild: Any, source_type: Any, source_key: Any) -> dict[str, Any]:
    """Remove one follow through the service, then verify it is gone."""
    guild_id = int(guild.id)
    kind = str(source_type or "").strip().lower()
    key = str(source_key or "").strip()
    if kind not in SOURCE_TYPES or not key:
        return {"status": "invalid", "error": "A valid source type and follow key are required."}
    try:
        removed = await remove_follow(guild_id, kind, key)
    except SocialAlertsUnavailable:
        return {"status": "storage_unavailable"}
    if not removed:
        return {"status": "not_found", "error": "That follow is not in this server's list."}
    try:
        stored = await list_follows(guild_id)
    except SocialAlertsUnavailable:
        return {"status": "storage_unavailable"}
    still_there = any(
        f["source_type"] == kind and f["source_key"] == key for f in stored
    )
    if still_there:
        return {"status": "mismatch", "error": "The follow was removed but still reads back."}
    return {"status": "ok", "snapshot": await build_alerts_snapshot(guild)}


async def set_alerts_enabled(guild: Any, enabled: Any) -> dict[str, Any]:
    """Flip the guild-wide alerts switch (the Discord panel's Turn
    On / Off), preserving the alert channel."""
    guild_id = int(guild.id)
    current = settings_from_config(await get_guild_config(guild_id))
    intended = SocialAlertsSettings(enabled=enabled is True, channel_id=current.channel_id)
    result = await _save_settings(guild_id, intended)
    result["snapshot"] = await build_alerts_snapshot(guild)
    return result


async def set_alerts_channel(guild: Any, channel_id: Any) -> dict[str, Any]:
    """Set the guild-wide alert channel (the Discord panel's
    ``/dank alerts channel``), preserving the on/off switch. The
    channel must exist in the guild and be able to receive messages."""
    guild_id = int(guild.id)
    try:
        target = int(channel_id)
    except (TypeError, ValueError):
        return {"status": "invalid", "error": "A valid channel is required."}
    if target <= 0:
        return {"status": "invalid", "error": "A valid channel is required."}
    channel = guild.get_channel(target) if hasattr(guild, "get_channel") else None
    if channel is None:
        return {"status": "invalid", "error": f"Channel {target} is not a channel in this server."}
    if not hasattr(channel, "send"):
        return {"status": "invalid", "error": f"Channel {target} cannot receive alert posts."}
    current = settings_from_config(await get_guild_config(guild_id))
    intended = SocialAlertsSettings(enabled=current.enabled, channel_id=target)
    result = await _save_settings(guild_id, intended)
    result["snapshot"] = await build_alerts_snapshot(guild)
    return result


__all__ = [
    "SOURCE_TYPES",
    "add_alert_feed",
    "build_alerts_snapshot",
    "remove_alert_feed",
    "set_alerts_channel",
    "set_alerts_enabled",
]
