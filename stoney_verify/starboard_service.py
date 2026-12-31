from __future__ import annotations

"""Starboard: settings, threshold math, guards, and post mapping (G6).

Per-guild settings live in the canonical guild config under the single
key ``starboard_settings_v1`` (enabled / channel / emoji / threshold) —
the one source of truth, exactly like leveling and social alerts.
Starboard defaults OFF.

The original-message -> starboard-post mapping cannot honestly live
in guild config: it is one row per starred message, written
concurrently by reaction events, and must survive restarts without
duplicates. It lives in one new PostgreSQL table,
``public.dank_starboard_posts`` (see
``postgres/migrations/202612300004_starboard.sql``), reached through
the shared ``verification_reminder_postgres._connect`` helper exactly
like the leveling / social-alerts / analytics ledgers. Sync cores are
wrapped in ``asyncio.to_thread``. A missing table raises
:class:`StarboardUnavailable`; callers post nothing in that case
(fail closed, never guess).

Dedupe ordering (no duplicates ever): a mapping row is *claimed* with
an atomic ``INSERT ... ON CONFLICT DO NOTHING`` (starboard_message_id
0) BEFORE posting. Only the claimer posts. On success the claim is
completed with the real starboard message id; on failure the claim is
released (row deleted) so a later reaction retries. The one accepted
trade-off, same as social alerts: a hard crash between claim and post
leaves an uncompleted claim and that message is not reposted.

Design choices:
* The author's own reaction never counts toward the threshold
  (common starboard convention; no self-starring).
* When the count grows after posting, the existing starboard post is
  EDITED with the new count — never reposted.
* If reactions later drop below the threshold, the starboard post is
  left in place (standard behaviour); its displayed count is updated
  to the current count on the next reaction event.
"""

import asyncio
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from .verification_reminder_postgres import _connect

SETTINGS_KEY = "starboard_settings_v1"
TABLE = "public.dank_starboard_posts"
DEFAULT_EMOJI = "⭐"
DEFAULT_THRESHOLD = 3
MIN_THRESHOLD = 1
MAX_THRESHOLD = 25
MAX_EMOJI_LENGTH = 64


class StarboardUnavailable(RuntimeError):
    """The starboard mapping table is missing/unreachable; post nothing."""


# ---------------------------------------------------------------------------
# Settings (pure parsing; storage is the canonical guild config key)
# ---------------------------------------------------------------------------

def clamp_threshold(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD
    return max(MIN_THRESHOLD, min(MAX_THRESHOLD, number))


def clean_emoji(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return DEFAULT_EMOJI
    return text[:MAX_EMOJI_LENGTH]


@dataclass(frozen=True)
class StarboardSettings:
    enabled: bool = False
    channel_id: int = 0
    emoji: str = DEFAULT_EMOJI
    threshold: int = DEFAULT_THRESHOLD


def parse_settings(raw: Any) -> StarboardSettings:
    if not isinstance(raw, Mapping):
        return StarboardSettings()
    try:
        channel_id = int(raw.get("channel_id") or 0)
    except (TypeError, ValueError):
        channel_id = 0
    return StarboardSettings(
        enabled=raw.get("enabled") is True,
        channel_id=channel_id if channel_id > 0 else 0,
        emoji=clean_emoji(raw.get("emoji")),
        threshold=clamp_threshold(raw.get("threshold")),
    )


def settings_payload(settings: StarboardSettings) -> dict[str, Any]:
    return {
        "enabled": bool(settings.enabled),
        "channel_id": int(settings.channel_id),
        "emoji": clean_emoji(settings.emoji),
        "threshold": clamp_threshold(settings.threshold),
    }


def settings_from_config(config: Mapping[str, Any] | None) -> StarboardSettings:
    if not isinstance(config, Mapping):
        return StarboardSettings()
    return parse_settings(config.get(SETTINGS_KEY))


# ---------------------------------------------------------------------------
# Threshold math + guards (pure)
# ---------------------------------------------------------------------------

def effective_count(total_count: int, *, author_reacted: bool) -> int:
    """Reaction count with the author's own star removed."""
    count = max(0, int(total_count or 0))
    if author_reacted:
        count = max(0, count - 1)
    return count


def meets_threshold(count: int, threshold: int) -> bool:
    return int(count) >= clamp_threshold(threshold)


@dataclass(frozen=True)
class StarboardDecision:
    action: str  # "post" | "edit" | "skip"
    reason: str = ""
    count: int = 0


def decide(
    settings: StarboardSettings,
    *,
    count: int,
    has_existing_post: bool,
    author_is_bot: bool = False,
    in_guild: bool = True,
    is_starboard_channel: bool = False,
    source_nsfw: bool = False,
    starboard_nsfw: bool = False,
) -> StarboardDecision:
    """Pure guard chain + threshold decision for one reaction event."""
    count = max(0, int(count or 0))
    if not settings.enabled:
        return StarboardDecision("skip", "disabled", count)
    if not settings.channel_id:
        return StarboardDecision("skip", "no_channel", count)
    if not in_guild:
        return StarboardDecision("skip", "dm", count)
    if author_is_bot:
        return StarboardDecision("skip", "bot_author", count)
    if is_starboard_channel:
        return StarboardDecision("skip", "starboard_channel", count)
    if source_nsfw and not starboard_nsfw:
        return StarboardDecision("skip", "nsfw_leak", count)
    if has_existing_post:
        # Already posted: edit the count (even if it has since dropped
        # below the threshold — the post itself is left in place).
        return StarboardDecision("edit", "already_posted", count)
    if not meets_threshold(count, settings.threshold):
        return StarboardDecision("skip", "below_threshold", count)
    return StarboardDecision("post", "threshold_reached", count)


def emoji_matches(reaction_emoji: Any, configured: str) -> bool:
    """True when a reaction emoji is the configured starboard emoji.

    Handles unicode emoji (``⭐``) and custom emoji given as
    ``name:id`` / ``<:name:id>`` / bare name or id in settings.
    """
    wanted = clean_emoji(configured)
    text = str(reaction_emoji or "").strip()
    if not text:
        return False
    if text == wanted:
        return True
    # Custom emoji objects stringify as <:name:id>; settings may hold
    # the name, the id, or name:id.
    name = text
    ident = ""
    if text.startswith("<") and text.endswith(">"):
        inner = text[1:-1].lstrip("a:")
        parts = inner.rsplit(":", 1)
        if len(parts) == 2:
            name, ident = parts
    if wanted in {name, ident, f"{name}:{ident}"}:
        return True
    return False


def first_image_url(attachments: Any) -> Optional[str]:
    """First attachment that looks like an image, else None (pure)."""
    for attachment in attachments or []:
        url = str(getattr(attachment, "url", "") or "")
        content_type = str(getattr(attachment, "content_type", "") or "")
        filename = str(getattr(attachment, "filename", "") or "").lower()
        if content_type.startswith("image/") or filename.endswith(
            (".png", ".jpg", ".jpeg", ".gif", ".webp")
        ):
            if url:
                return url
    return None


# ---------------------------------------------------------------------------
# Postgres mapping storage (sync cores + async wrappers; module-level
# seams so tests can substitute an in-memory store)
# ---------------------------------------------------------------------------

def _validate_guild(guild_id: Any) -> int:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    return guild_id


def starboard_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select has_table_privilege(current_user, %s, 'SELECT') "
                "and has_table_privilege(current_user, %s, 'INSERT') "
                "and has_table_privilege(current_user, %s, 'UPDATE') "
                "and has_table_privilege(current_user, %s, 'DELETE')",
                (TABLE, TABLE, TABLE, TABLE),
            )
            row = cur.fetchone()
            return bool(row and row[0] is True)
    except Exception:
        return False


def _get_post_sync(guild_id: int, original_message_id: int) -> Optional[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"select original_channel_id, starboard_message_id, star_count from {TABLE} "
                "where guild_id=%s and original_message_id=%s",
                (int(guild_id), int(original_message_id)),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "original_channel_id": int(row[0] or 0),
                "starboard_message_id": int(row[1] or 0),
                "star_count": int(row[2] or 0),
            }
    except Exception as exc:
        raise StarboardUnavailable("starboard storage not ready") from exc


def _claim_post_sync(guild_id: int, original_message_id: int, original_channel_id: int, count: int) -> bool:
    """Atomically claim a message; True only for the claiming caller."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {TABLE} (guild_id, original_message_id, original_channel_id, starboard_message_id, star_count) "
                "values (%s, %s, %s, 0, %s) on conflict (guild_id, original_message_id) do nothing",
                (int(guild_id), int(original_message_id), int(original_channel_id), int(count)),
            )
            return int(cur.rowcount or 0) > 0
    except Exception as exc:
        raise StarboardUnavailable("starboard storage not ready") from exc


def _complete_post_sync(guild_id: int, original_message_id: int, starboard_message_id: int, count: int) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {TABLE} set starboard_message_id=%s, star_count=%s, updated_at=now() "
                "where guild_id=%s and original_message_id=%s",
                (int(starboard_message_id), int(count), int(guild_id), int(original_message_id)),
            )
    except Exception as exc:
        raise StarboardUnavailable("starboard storage not ready") from exc


def _update_count_sync(guild_id: int, original_message_id: int, count: int) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {TABLE} set star_count=%s, updated_at=now() "
                "where guild_id=%s and original_message_id=%s",
                (int(count), int(guild_id), int(original_message_id)),
            )
    except Exception as exc:
        raise StarboardUnavailable("starboard storage not ready") from exc


def _release_post_sync(guild_id: int, original_message_id: int) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"delete from {TABLE} where guild_id=%s and original_message_id=%s and starboard_message_id=0",
                (int(guild_id), int(original_message_id)),
            )
    except Exception:
        return  # best effort: a stuck uncompleted claim is the accepted trade-off


async def get_post(guild_id: int, original_message_id: int) -> Optional[dict[str, Any]]:
    return await asyncio.to_thread(_get_post_sync, _validate_guild(guild_id), int(original_message_id))


async def claim_post(guild_id: int, original_message_id: int, original_channel_id: int, count: int) -> bool:
    return await asyncio.to_thread(
        _claim_post_sync, _validate_guild(guild_id), int(original_message_id), int(original_channel_id), int(count)
    )


async def complete_post(guild_id: int, original_message_id: int, starboard_message_id: int, count: int) -> None:
    await asyncio.to_thread(
        _complete_post_sync, _validate_guild(guild_id), int(original_message_id), int(starboard_message_id), int(count)
    )


async def update_count(guild_id: int, original_message_id: int, count: int) -> None:
    await asyncio.to_thread(_update_count_sync, _validate_guild(guild_id), int(original_message_id), int(count))


async def release_post(guild_id: int, original_message_id: int) -> None:
    await asyncio.to_thread(_release_post_sync, _validate_guild(guild_id), int(original_message_id))


__all__ = [
    "DEFAULT_EMOJI", "DEFAULT_THRESHOLD", "MAX_THRESHOLD", "MIN_THRESHOLD",
    "SETTINGS_KEY", "TABLE", "StarboardDecision", "StarboardSettings",
    "StarboardUnavailable", "claim_post", "clamp_threshold", "clean_emoji",
    "complete_post", "decide", "effective_count", "emoji_matches",
    "first_image_url", "get_post", "meets_threshold", "parse_settings",
    "release_post", "settings_from_config", "settings_payload",
    "starboard_ready_sync", "update_count",
]
