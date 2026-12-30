from __future__ import annotations

"""Social / stream alerts: follows, feed parsing, and dedupe (G3).

A guild follows creators and gets exactly one alert post per new item.

Sources, in priority order:
1. RSS/Atom feeds — fully key-free and generic (blogs, many YouTube
   channel RSS feeds, Reddit subreddit RSS, ...). Any http(s) URL that is
   not a recognised YouTube/Twitch link is treated as a feed URL.
2. YouTube — key-free via the channel RSS feed
   (``youtube.com/feeds/videos.xml?channel_id=...``). Accepts a channel
   URL (``/channel/UC...``), a raw channel ID, a legacy ``/user/NAME``
   URL, or the feed URL itself. Resolving an ``@handle`` to a channel ID
   genuinely needs the YouTube Data API key, which this bot does not
   have: handles are rejected with a plain explanation instead of a
   fragile scrape (owner-gated item, see the PR).
3. Twitch — the official API needs a client ID + secret. Everything is
   built (storage, panel, poller, alert format) behind an env check for
   ``TWITCH_CLIENT_ID`` / ``TWITCH_CLIENT_SECRET`` (read from the
   environment only, never hardcoded). Without them the Twitch source is
   dormant and the panel says exactly what is missing.

Storage is two new PostgreSQL tables (see
``postgres/migrations/202612300002_social_alerts.sql``), reached through
the shared ``verification_reminder_postgres._connect`` helper exactly
like the leveling and server-backup ledgers. Per-guild settings (on/off
+ alert channel) live in the canonical guild config under the single key
``social_alerts_settings_v1`` — one source of truth. Alerts default OFF.

Dedupe ordering (the hard requirement — no duplicates ever):
an item is *claimed* in ``dank_social_seen_items`` with an atomic
``INSERT ... ON CONFLICT DO NOTHING`` BEFORE it is posted. Only the
claimer posts. On a successful post the claim is confirmed
(``delivered = true``). If the post itself fails, the claim is released
(row deleted) so the next poll retries the item — a failed send never
marks an item seen. The one accepted trade-off: a hard process crash
between claim and post leaves an unconfirmed claim and that single item
is not reposted. Losing one alert in a crash is accepted; posting a
duplicate never is, because duplicates are the stated hard ban.

The first successful poll of a follow only sets the baseline (all
current items are marked seen, nothing is posted), so adding a follow
never blasts the channel with old posts.
"""

import asyncio
import hashlib
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional
from urllib.parse import parse_qs, urlparse

from .verification_reminder_postgres import _connect

SETTINGS_KEY = "social_alerts_settings_v1"
FOLLOWS_TABLE = "public.dank_social_follows"
SEEN_TABLE = "public.dank_social_seen_items"
MAX_FOLLOWS_PER_GUILD = 25
POLL_INTERVAL_SECONDS = 600  # each feed is polled about every 10 minutes
MAX_ALERTS_PER_POLL = 5
TWITCH_ENV_ID = "TWITCH_CLIENT_ID"
TWITCH_ENV_SECRET = "TWITCH_CLIENT_SECRET"

_ATOM = "{http://www.w3.org/2005/Atom}"
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_TWITCH_LOGIN_RE = re.compile(r"^[a-z0-9_]{3,25}$")


class SocialAlertsUnavailable(RuntimeError):
    """The social-alerts tables are missing/unreachable; poll nothing."""


class FollowCapReached(RuntimeError):
    """The guild already follows the maximum number of creators."""


# ---------------------------------------------------------------------------
# Settings (pure parsing; storage is the canonical guild config key)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SocialAlertsSettings:
    enabled: bool = False
    channel_id: int = 0


def parse_settings(raw: Any) -> SocialAlertsSettings:
    if not isinstance(raw, Mapping):
        return SocialAlertsSettings()
    try:
        channel_id = int(raw.get("channel_id") or 0)
    except (TypeError, ValueError):
        channel_id = 0
    return SocialAlertsSettings(
        enabled=raw.get("enabled") is True,
        channel_id=channel_id if channel_id > 0 else 0,
    )


def settings_payload(settings: SocialAlertsSettings) -> dict[str, Any]:
    return {"enabled": bool(settings.enabled), "channel_id": int(settings.channel_id)}


def settings_from_config(config: Mapping[str, Any] | None) -> SocialAlertsSettings:
    if not isinstance(config, Mapping):
        return SocialAlertsSettings()
    return parse_settings(config.get(SETTINGS_KEY))


# ---------------------------------------------------------------------------
# Follow input classification (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FollowSpec:
    source_type: str  # "rss" | "youtube" | "twitch"
    source_key: str
    feed_url: str
    display_name: str


def youtube_feed_url(channel_id: str) -> str:
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def classify_input(raw: Any) -> FollowSpec:
    """Turn what a manager pastes into a follow, or raise ValueError
    with a plain-words reason the panel can show as-is."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Paste a feed link, a YouTube channel link or ID, or a Twitch name like twitch:NAME.")
    lowered = text.lower()

    # --- Twitch: "twitch:NAME", twitch.tv/NAME, or a twitch.tv URL -------
    twitch_login: Optional[str] = None
    if lowered.startswith("twitch:"):
        twitch_login = lowered.split(":", 1)[1].strip().strip("/")
    else:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        if (parsed.hostname or "").lower().removeprefix("www.") == "twitch.tv":
            twitch_login = parsed.path.strip("/").split("/")[0].lower()
    if twitch_login is not None:
        if not _TWITCH_LOGIN_RE.match(twitch_login):
            raise ValueError("That does not look like a Twitch username (letters, numbers and _ only).")
        return FollowSpec("twitch", twitch_login, "", twitch_login)

    # --- YouTube -----------------------------------------------------------
    if _CHANNEL_ID_RE.match(text):
        return FollowSpec("youtube", text, youtube_feed_url(text), text)
    parsed = urlparse(text if "://" in text else f"https://{text}")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host in {"youtube.com", "m.youtube.com", "youtu.be"} or "youtube" in lowered:
        if parsed.path.rstrip("/").endswith("/feeds/videos.xml") or "feeds/videos.xml" in parsed.path:
            channel_id = (parse_qs(parsed.query).get("channel_id") or [""])[0]
            if _CHANNEL_ID_RE.match(channel_id):
                return FollowSpec("youtube", channel_id, youtube_feed_url(channel_id), channel_id)
            raise ValueError("That YouTube feed link has no channel ID in it.")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "channel" and _CHANNEL_ID_RE.match(parts[1]):
            return FollowSpec("youtube", parts[1], youtube_feed_url(parts[1]), parts[1])
        if len(parts) >= 2 and parts[0] == "user" and parts[1]:
            name = parts[1]
            return FollowSpec(
                "youtube", f"user:{name.lower()}",
                f"https://www.youtube.com/feeds/videos.xml?user={name}", name,
            )
        if parts and parts[0].startswith("@"):
            raise ValueError(
                "A YouTube @handle cannot be turned into a feed without a YouTube API key, "
                "which is not set up. Paste the channel link instead (it contains /channel/UC...), "
                "or the channel ID itself."
            )
        raise ValueError(
            "That YouTube link is not a channel link. Paste the channel link "
            "(it contains /channel/UC...) or the channel ID itself."
        )

    # --- Generic RSS/Atom feed ---------------------------------------------
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme in {"http", "https"} and "." in hostname
        and re.fullmatch(r"[a-z0-9.-]+", hostname)
    ):
        return FollowSpec("rss", text, text, hostname)
    raise ValueError("Paste a feed link (http...), a YouTube channel link or ID, or a Twitch name like twitch:NAME.")


def twitch_configured(env: Mapping[str, str] | None = None) -> bool:
    """True only when both Twitch credentials are present in the env."""
    source = os.environ if env is None else env
    return bool(str(source.get(TWITCH_ENV_ID) or "").strip()) and bool(
        str(source.get(TWITCH_ENV_SECRET) or "").strip()
    )


# ---------------------------------------------------------------------------
# Feed parsing (pure; RSS 2.0 + Atom, stdlib only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FeedItem:
    item_id: str
    title: str
    link: str


@dataclass(frozen=True)
class ParsedFeed:
    title: str
    items: list[FeedItem] = field(default_factory=list)


def _text(element: Any, tag: str) -> str:
    child = element.find(tag)
    return str(child.text or "").strip() if child is not None else ""


def _fallback_id(title: str, link: str) -> str:
    return "sha1:" + hashlib.sha1(f"{link}\n{title}".encode("utf-8")).hexdigest()


def parse_feed(data: bytes | str) -> ParsedFeed:
    """Parse an RSS 2.0 or Atom document. Raises ValueError on bad input."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise ValueError("That link did not return a readable feed.") from None

    if root.tag == f"{_ATOM}feed":
        items: list[FeedItem] = []
        for entry in root.findall(f"{_ATOM}entry"):
            title = _text(entry, f"{_ATOM}title")
            link = ""
            for link_el in entry.findall(f"{_ATOM}link"):
                if link_el.get("rel") in (None, "alternate"):
                    link = str(link_el.get("href") or "").strip()
                    if link:
                        break
            item_id = _text(entry, f"{_ATOM}id") or link or _fallback_id(title, link)
            if title or link:
                items.append(FeedItem(item_id=item_id, title=title or link, link=link))
        return ParsedFeed(title=_text(root, f"{_ATOM}title"), items=items)

    if root.tag not in {"rss", "channel"}:
        raise ValueError("That link did not return a readable feed.")
    channel = root.find("channel") if root.tag == "rss" else root
    if channel is None:
        raise ValueError("That link did not return a readable feed.")
    items = []
    for item in channel.findall("item"):
        title = _text(item, "title")
        link = _text(item, "link")
        item_id = _text(item, "guid") or link or _fallback_id(title, link)
        if title or link:
            items.append(FeedItem(item_id=item_id, title=title or link, link=link))
    return ParsedFeed(title=_text(channel, "title"), items=items)


def format_alert(display_name: str, item: FeedItem) -> str:
    """The one alert format: creator, item title, link. No @everyone."""
    name = str(display_name or "A followed creator").strip()
    title = str(item.title or "").strip()
    if item.link:
        return f"📣 **{name}** posted something new:\n**{title}**\n{item.link}"
    return f"📣 **{name}** posted something new:\n**{title}**"


# ---------------------------------------------------------------------------
# Backoff (pure)
# ---------------------------------------------------------------------------

def backoff_seconds(consecutive_failures: int) -> int:
    """Per-feed failure backoff: 60s, 120s, 240s ... capped at 1 hour."""
    failures = max(1, int(consecutive_failures))
    return min(3600, 60 * (2 ** (failures - 1)))


# ---------------------------------------------------------------------------
# Postgres storage (sync cores + async wrappers; seams are module-level
# functions so tests can substitute an in-memory store like leveling's)
# ---------------------------------------------------------------------------

def _validate_guild(guild_id: Any) -> int:
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Valid guild id required")
    return guild_id


def social_alerts_ready_sync() -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            for table in (FOLLOWS_TABLE, SEEN_TABLE):
                cur.execute(
                    "select has_table_privilege(current_user, %s, 'SELECT') "
                    "and has_table_privilege(current_user, %s, 'INSERT') "
                    "and has_table_privilege(current_user, %s, 'UPDATE') "
                    "and has_table_privilege(current_user, %s, 'DELETE')",
                    (table, table, table, table),
                )
                row = cur.fetchone()
                if not (row and row[0] is True):
                    return False
            return True
    except Exception:
        return False


def _list_follows_sync(guild_id: int) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select source_type, source_key, feed_url, display_name, last_polled_at "
                f"from {FOLLOWS_TABLE} where guild_id=%s order by created_at asc",
                (guild_id,),
            )
            return [
                {
                    "guild_id": guild_id, "source_type": r[0], "source_key": r[1],
                    "feed_url": r[2], "display_name": r[3], "last_polled_at": r[4],
                }
                for r in cur.fetchall()
            ]
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _count_follows_sync(guild_id: int) -> int:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(f"select count(*) from {FOLLOWS_TABLE} where guild_id=%s", (guild_id,))
            row = cur.fetchone()
            return int(row[0]) if row else 0
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _insert_follow_sync(guild_id: int, spec: FollowSpec, created_by: int) -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {FOLLOWS_TABLE} "
                "(guild_id, source_type, source_key, feed_url, display_name, created_by) "
                "values (%s, %s, %s, %s, %s, %s) on conflict do nothing returning guild_id",
                (guild_id, spec.source_type, spec.source_key, spec.feed_url, spec.display_name, int(created_by)),
            )
            return cur.fetchone() is not None
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _delete_follow_sync(guild_id: int, source_type: str, source_key: str) -> bool:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"delete from {SEEN_TABLE} where guild_id=%s and source_type=%s and source_key=%s",
                (guild_id, source_type, source_key),
            )
            cur.execute(
                f"delete from {FOLLOWS_TABLE} where guild_id=%s and source_type=%s and source_key=%s returning guild_id",
                (guild_id, source_type, source_key),
            )
            return cur.fetchone() is not None
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _due_follows_sync(now: datetime, *, limit: int = 50) -> list[dict[str, Any]]:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                "select guild_id, source_type, source_key, feed_url, display_name, "
                "last_polled_at, consecutive_failures "
                f"from {FOLLOWS_TABLE} "
                "where next_poll_after is null or next_poll_after <= %s "
                "order by next_poll_after asc nulls first limit %s",
                (now, max(1, min(200, int(limit)))),
            )
            return [
                {
                    "guild_id": int(r[0]), "source_type": r[1], "source_key": r[2],
                    "feed_url": r[3], "display_name": r[4], "last_polled_at": r[5],
                    "consecutive_failures": int(r[6] or 0),
                }
                for r in cur.fetchall()
            ]
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _claim_item_sync(guild_id: int, source_type: str, source_key: str, item_id: str) -> bool:
    """Atomically claim one item. True only for the single claimer."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"insert into {SEEN_TABLE} (guild_id, source_type, source_key, item_id, delivered) "
                "values (%s, %s, %s, %s, false) on conflict do nothing returning item_id",
                (guild_id, source_type, source_key, item_id),
            )
            return cur.fetchone() is not None
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _confirm_item_sync(guild_id: int, source_type: str, source_key: str, item_id: str) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {SEEN_TABLE} set delivered=true "
                "where guild_id=%s and source_type=%s and source_key=%s and item_id=%s",
                (guild_id, source_type, source_key, item_id),
            )
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _release_item_sync(guild_id: int, source_type: str, source_key: str, item_id: str) -> None:
    """Undo an unconfirmed claim so a failed send is retried next poll."""
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"delete from {SEEN_TABLE} "
                "where guild_id=%s and source_type=%s and source_key=%s and item_id=%s "
                "and delivered=false",
                (guild_id, source_type, source_key, item_id),
            )
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _record_poll_sync(
    guild_id: int, source_type: str, source_key: str, *,
    now: datetime, next_poll_after: datetime, failures: int, error: str,
    last_seen_item_id: Optional[str] = None, feed_title: Optional[str] = None,
) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {FOLLOWS_TABLE} set last_polled_at=%s, next_poll_after=%s, "
                "consecutive_failures=%s, last_error=%s, "
                "last_seen_item_id=coalesce(%s, last_seen_item_id), "
                "display_name=case when %s is not null and source_type <> 'twitch' "
                "then %s else display_name end, updated_at=now() "
                "where guild_id=%s and source_type=%s and source_key=%s",
                (
                    now, next_poll_after, int(failures), str(error or "")[:500],
                    last_seen_item_id, feed_title, feed_title,
                    guild_id, source_type, source_key,
                ),
            )
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


# ---------------------------------------------------------------------------
# Poll core (async; the claim/confirm bookkeeping is sync Postgres run in
# threads, the send is the runtime's real async Discord send so a failed
# send can release its claim before anything is marked seen).
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PollOutcome:
    posted: int = 0
    baselined: int = 0
    skipped_cap: int = 0
    send_failed: bool = False


async def process_feed_items(
    follow: Mapping[str, Any], items: list[FeedItem],
    send: Callable[[FeedItem], Any], *,
    now: Optional[datetime] = None, feed_title: Optional[str] = None,
) -> PollOutcome:
    """Post each genuinely new item exactly once, oldest first.

    Baseline rule: a follow that has never been polled marks everything
    currently in the feed as seen and posts nothing.
    """
    moment = now or datetime.now(timezone.utc)
    guild_id = int(follow["guild_id"])
    source_type = str(follow["source_type"])
    source_key = str(follow["source_key"])
    newest_id = items[0].item_id if items else None

    async def _record(**kwargs: Any) -> None:
        await asyncio.to_thread(
            _record_poll_sync, guild_id, source_type, source_key,
            now=moment,
            next_poll_after=moment + timedelta(seconds=POLL_INTERVAL_SECONDS),
            failures=0, error="", feed_title=feed_title, **kwargs,
        )

    if follow.get("last_polled_at") is None:
        baselined = 0
        for item in items:
            if await asyncio.to_thread(_claim_item_sync, guild_id, source_type, source_key, item.item_id):
                await asyncio.to_thread(_confirm_item_sync, guild_id, source_type, source_key, item.item_id)
                baselined += 1
        await _record(last_seen_item_id=newest_id)
        return PollOutcome(baselined=baselined)

    # Claim first (newest-first as feeds list them); only claimed items
    # are candidates, and a second poll — in this process or after a
    # restart — claims nothing that is already recorded.
    claimed: list[FeedItem] = []
    for item in items:
        if await asyncio.to_thread(_claim_item_sync, guild_id, source_type, source_key, item.item_id):
            claimed.append(item)
    to_post = claimed[:MAX_ALERTS_PER_POLL]
    overflow = claimed[MAX_ALERTS_PER_POLL:]
    for item in overflow:  # too many new items at once: mark seen, don't flood
        await asyncio.to_thread(_confirm_item_sync, guild_id, source_type, source_key, item.item_id)

    posted = 0
    send_failed = False
    for item in reversed(to_post):  # post oldest first
        try:
            await send(item)
        except Exception:
            # Failed send must not mark the item seen: release the claim
            # so the next poll retries it, and stop this feed for now.
            await asyncio.to_thread(_release_item_sync, guild_id, source_type, source_key, item.item_id)
            send_failed = True
            break
        await asyncio.to_thread(_confirm_item_sync, guild_id, source_type, source_key, item.item_id)
        posted += 1
    # Items after a failed send keep their claims unconfirmed; they are
    # not reposted (no duplicates) — see the module docstring trade-off.
    await _record(last_seen_item_id=newest_id)
    return PollOutcome(posted=posted, skipped_cap=len(overflow), send_failed=send_failed)


def record_feed_failure_sync(follow: Mapping[str, Any], error: str, *, now: Optional[datetime] = None) -> int:
    """Record one feed failure and schedule its backed-off retry."""
    moment = now or datetime.now(timezone.utc)
    failures = int(follow.get("consecutive_failures") or 0) + 1
    _record_poll_sync(
        int(follow["guild_id"]), str(follow["source_type"]), str(follow["source_key"]),
        now=moment, next_poll_after=moment + timedelta(seconds=backoff_seconds(failures)),
        failures=failures, error=error,
    )
    return failures


# ---------------------------------------------------------------------------
# Public CRUD (sync cores + async wrappers)
# ---------------------------------------------------------------------------

def add_follow_sync(guild_id: int, spec: FollowSpec, created_by: int) -> bool:
    guild_id = _validate_guild(guild_id)
    if _count_follows_sync(guild_id) >= MAX_FOLLOWS_PER_GUILD:
        raise FollowCapReached(
            f"This server already follows {MAX_FOLLOWS_PER_GUILD} creators. "
            "Remove one before adding another."
        )
    return _insert_follow_sync(guild_id, spec, created_by)


def remove_follow_sync(guild_id: int, source_type: str, source_key: str) -> bool:
    guild_id = _validate_guild(guild_id)
    return _delete_follow_sync(guild_id, source_type, source_key)


def list_follows_sync(guild_id: int) -> list[dict[str, Any]]:
    return _list_follows_sync(_validate_guild(guild_id))


async def add_follow(guild_id: int, spec: FollowSpec, created_by: int) -> bool:
    return await asyncio.to_thread(add_follow_sync, guild_id, spec, created_by)


async def remove_follow(guild_id: int, source_type: str, source_key: str) -> bool:
    return await asyncio.to_thread(remove_follow_sync, guild_id, source_type, source_key)


async def list_follows(guild_id: int) -> list[dict[str, Any]]:
    return await asyncio.to_thread(list_follows_sync, guild_id)


async def social_alerts_ready() -> bool:
    return await asyncio.to_thread(social_alerts_ready_sync)


__all__ = [
    "FOLLOWS_TABLE", "MAX_ALERTS_PER_POLL", "MAX_FOLLOWS_PER_GUILD",
    "POLL_INTERVAL_SECONDS", "SEEN_TABLE", "SETTINGS_KEY",
    "FollowCapReached", "FollowSpec", "FeedItem", "ParsedFeed", "PollOutcome",
    "SocialAlertsSettings", "SocialAlertsUnavailable", "add_follow",
    "backoff_seconds", "classify_input", "format_alert", "list_follows",
    "parse_feed", "parse_settings", "process_feed_items",
    "record_feed_failure_sync", "remove_follow", "settings_from_config",
    "settings_payload", "social_alerts_ready", "social_alerts_ready_sync",
    "twitch_configured", "youtube_feed_url",
]
