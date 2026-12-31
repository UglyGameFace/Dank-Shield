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
    source_type: str  # "rss" | "youtube" | "twitch" | "bluesky"
    source_key: str
    feed_url: str
    display_name: str


def youtube_feed_url(channel_id: str) -> str:
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def bluesky_feed_url(handle: str) -> str:
    """Public, key-free AT Protocol author feed (getAuthorFeed)."""
    return (
        "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
        f"?actor={handle}&filter=posts_no_replies&limit=20"
    )


def classify_input(raw: Any) -> FollowSpec:
    """Turn what a manager pastes into a follow, or raise ValueError
    with a plain-words reason the panel can show as-is."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Paste a feed link, a YouTube channel link or ID, a Twitch name like twitch:NAME, or a Bluesky handle like bluesky:NAME.")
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

    # --- Bluesky: "bluesky:HANDLE", bsky.app/profile/HANDLE ---------------
    bluesky_handle: Optional[str] = None
    if lowered.startswith("bluesky:") or lowered.startswith("bsky:"):
        bluesky_handle = lowered.split(":", 1)[1].strip().strip("/")
    else:
        bsky_parsed = urlparse(text if "://" in text else f"https://{text}")
        if (bsky_parsed.hostname or "").lower().removeprefix("www.") == "bsky.app":
            parts = [p for p in bsky_parsed.path.split("/") if p]
            if len(parts) >= 2 and parts[0] == "profile":
                bluesky_handle = parts[1].lower()
    if bluesky_handle is not None:
        if not re.fullmatch(r"[a-z0-9.-]+", bluesky_handle) or "." not in bluesky_handle:
            raise ValueError("That does not look like a Bluesky handle (like name.bsky.social).")
        return FollowSpec("bluesky", bluesky_handle, bluesky_feed_url(bluesky_handle), bluesky_handle)

    # --- Generic RSS/Atom feed ---------------------------------------------
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme in {"http", "https"} and "." in hostname
        and re.fullmatch(r"[a-z0-9.-]+", hostname)
    ):
        return FollowSpec("rss", text, text, hostname)
    raise ValueError("Paste a feed link (http...), a YouTube channel link or ID, a Twitch name like twitch:NAME, or a Bluesky handle like bluesky:NAME.")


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
    game: str = ""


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


def parse_bluesky_feed(payload: Any) -> ParsedFeed:
    """Parse a getAuthorFeed JSON payload. Reposts and replies are
    skipped (the feed request already filters replies; reposts carry a
    ``reason`` and are not the followed author's own new post)."""
    if not isinstance(payload, Mapping):
        raise ValueError("That link did not return a readable feed.")
    items: list[FeedItem] = []
    author_name = ""
    for entry in payload.get("feed") or []:
        if not isinstance(entry, Mapping) or entry.get("reason"):
            continue
        post = entry.get("post") or {}
        if not isinstance(post, Mapping):
            continue
        uri = str(post.get("uri") or "").strip()
        record = post.get("record") or {}
        text = str(record.get("text") or "").strip() if isinstance(record, Mapping) else ""
        author = post.get("author") or {}
        handle = str(author.get("handle") or "").strip() if isinstance(author, Mapping) else ""
        if isinstance(author, Mapping):
            author_name = author_name or str(author.get("displayName") or handle)
        if not uri:
            continue
        rkey = uri.rsplit("/", 1)[-1]
        link = f"https://bsky.app/profile/{handle}/post/{rkey}" if handle and rkey else ""
        title = text if len(text) <= 200 else text[:197] + "…"
        items.append(FeedItem(item_id=uri, title=title or link, link=link))
    return ParsedFeed(title=author_name, items=items)


# ---------------------------------------------------------------------------
# Per-follow alert customisation (Slice 2: template, ping role, keywords,
# Twitch end-of-stream mode — columns added by
# postgres/migrations/202612310001_social_alerts_depth.sql)
# ---------------------------------------------------------------------------

TEMPLATE_VARIABLES = ("{name}", "{title}", "{link}", "{game}")
TWITCH_END_MODES = ("summary", "delete", "keep")
MAX_TEMPLATE_LENGTH = 500
MAX_KEYWORDS = 10


def parse_keywords(raw: Any) -> list[str]:
    """Stored keywords: comma-separated in one column, matched loosely."""
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = str(raw or "").split(",")
    out: list[str] = []
    for part in parts:
        word = part.strip().lower()
        if word and word not in out:
            out.append(word)
    return out[:MAX_KEYWORDS]


def item_matches_keywords(item: FeedItem, keywords: list[str]) -> bool:
    """No keywords = everything matches. Otherwise any keyword appearing
    in the item's title or game/category matches."""
    if not keywords:
        return True
    haystack = f"{item.title}\n{item.game}".lower()
    return any(word in haystack for word in keywords)


def render_template(template: str, display_name: str, item: FeedItem) -> str:
    text = str(template or "")
    text = text.replace("{name}", str(display_name or "A followed creator").strip())
    text = text.replace("{title}", str(item.title or "").strip())
    text = text.replace("{link}", str(item.link or "").strip())
    text = text.replace("{game}", str(item.game or "").strip())
    return text.strip()[:2000]


def format_alert(
    display_name: str, item: FeedItem, *,
    template: str = "", ping_role_id: int = 0,
) -> str:
    """The alert text. With no per-follow template this is the original
    format: creator, item title, link. A ping role (never @everyone) is
    prepended as a real role mention when the follow has one set."""
    name = str(display_name or "A followed creator").strip()
    title = str(item.title or "").strip()
    if str(template or "").strip():
        body = render_template(template, name, item)
    elif item.link:
        body = f"📣 **{name}** posted something new:\n**{title}**\n{item.link}"
    else:
        body = f"📣 **{name}** posted something new:\n**{title}**"
    if int(ping_role_id or 0) > 0:
        return f"<@&{int(ping_role_id)}> {body}"
    return body


def format_stream_ended(display_name: str, item: FeedItem) -> str:
    """The edit-to-summary text for a Twitch alert whose stream ended."""
    name = str(display_name or "A followed creator").strip()
    title = str(item.title or "").strip()
    game = f" ({item.game})" if item.game else ""
    return f"⚫ **{name}**'s stream has ended.\n**{title}**{game}\n{item.link}".strip()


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
                "select source_type, source_key, feed_url, display_name, last_polled_at, "
                "alert_template, ping_role_id, keywords, twitch_end_mode, "
                "live_message_id, live_channel_id, live_stream_id, live_title "
                f"from {FOLLOWS_TABLE} where guild_id=%s order by created_at asc",
                (guild_id,),
            )
            return [
                {
                    "guild_id": guild_id, "source_type": r[0], "source_key": r[1],
                    "feed_url": r[2], "display_name": r[3], "last_polled_at": r[4],
                    "alert_template": r[5] or "", "ping_role_id": int(r[6] or 0),
                    "keywords": r[7] or "", "twitch_end_mode": r[8] or "summary",
                    "live_message_id": int(r[9] or 0), "live_channel_id": int(r[10] or 0),
                    "live_stream_id": r[11] or "", "live_title": r[12] or "",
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
                "last_polled_at, consecutive_failures, "
                "alert_template, ping_role_id, keywords, twitch_end_mode, "
                "live_message_id, live_channel_id, live_stream_id, live_title "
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
                    "alert_template": r[7] or "", "ping_role_id": int(r[8] or 0),
                    "keywords": r[9] or "", "twitch_end_mode": r[10] or "summary",
                    "live_message_id": int(r[11] or 0), "live_channel_id": int(r[12] or 0),
                    "live_stream_id": r[13] or "", "live_title": r[14] or "",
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
    # Keyword filter (Slice 2): a non-matching item is skipped WITHOUT
    # being claimed, so it never consumes the dedupe claim — it is
    # simply re-checked on the next poll and can never suppress a later
    # keyword-matching item from the same source.
    keywords = parse_keywords(follow.get("keywords"))
    if keywords:
        items = [item for item in items if item_matches_keywords(item, keywords)]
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


_FOLLOW_SETTING_COLUMNS = {
    "alert_template": "alert_template",
    "ping_role_id": "ping_role_id",
    "keywords": "keywords",
    "twitch_end_mode": "twitch_end_mode",
}


def _update_follow_settings_sync(
    guild_id: int, source_type: str, source_key: str, **fields: Any,
) -> bool:
    """Update only the Slice-2 per-follow settings columns named in
    ``fields`` (allow-listed). True when a follow row was updated."""
    updates = {k: v for k, v in fields.items() if k in _FOLLOW_SETTING_COLUMNS}
    if not updates:
        return False
    if "alert_template" in updates:
        updates["alert_template"] = str(updates["alert_template"] or "")[:MAX_TEMPLATE_LENGTH]
    if "ping_role_id" in updates:
        updates["ping_role_id"] = max(0, int(updates["ping_role_id"] or 0))
    if "keywords" in updates:
        updates["keywords"] = ", ".join(parse_keywords(updates["keywords"]))
    if "twitch_end_mode" in updates:
        mode = str(updates["twitch_end_mode"] or "summary").strip().lower()
        updates["twitch_end_mode"] = mode if mode in TWITCH_END_MODES else "summary"
    assignments = ", ".join(f"{col}=%s" for col in updates)
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {FOLLOWS_TABLE} set {assignments}, updated_at=now() "
                "where guild_id=%s and source_type=%s and source_key=%s returning guild_id",
                (*updates.values(), guild_id, source_type, source_key),
            )
            return cur.fetchone() is not None
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _set_live_state_sync(
    guild_id: int, source_type: str, source_key: str, *,
    message_id: int, channel_id: int, stream_id: str, title: str,
) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {FOLLOWS_TABLE} set live_message_id=%s, live_channel_id=%s, "
                "live_stream_id=%s, live_title=%s, updated_at=now() "
                "where guild_id=%s and source_type=%s and source_key=%s",
                (int(message_id), int(channel_id), str(stream_id), str(title)[:300],
                 guild_id, source_type, source_key),
            )
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


def _clear_live_state_sync(guild_id: int, source_type: str, source_key: str) -> None:
    try:
        with _connect() as db, db.cursor() as cur:
            cur.execute(
                f"update {FOLLOWS_TABLE} set live_message_id=null, live_channel_id=null, "
                "live_stream_id=null, live_title='', updated_at=now() "
                "where guild_id=%s and source_type=%s and source_key=%s",
                (guild_id, source_type, source_key),
            )
    except Exception:
        raise SocialAlertsUnavailable("Social alert storage unavailable") from None


@dataclass(frozen=True)
class TwitchOutcome:
    posted: int = 0
    updated: int = 0
    ended: int = 0
    baselined: int = 0


async def process_twitch_items(
    follow: Mapping[str, Any], items: list[FeedItem], *,
    send: Callable[[FeedItem], Any],
    edit: Callable[[int, FeedItem, bool], Any],
    delete: Callable[[int], Any],
    now: Optional[datetime] = None, channel_id: int = 0,
) -> TwitchOutcome:
    """Twitch live handling (Slice 2), code-side only.

    ``send(item)`` posts the went-live alert and returns the new message
    id (int) or None. ``edit(message_id, item, ended)`` rewrites a
    tracked live alert: with the fresh title/game while the stream is
    still live (live update), or as the ended summary when it is over.
    ``delete(message_id)`` removes it (end mode "delete").

    A live stream is claimed through the same claim-before-post dedupe
    as every other source, exactly once per stream session. When a poll
    finds the tracked stream gone, the follow's end mode applies:
    "summary" (default) edits to the ended summary, "delete" removes
    the alert, "keep" leaves it. Live state is cleared either way.
    """
    guild_id = int(follow["guild_id"])
    source_type = str(follow["source_type"])
    source_key = str(follow["source_key"])
    keywords = parse_keywords(follow.get("keywords"))
    if keywords and items and not item_matches_keywords(items[0], keywords):
        return TwitchOutcome()  # filtered out: no post, no end handling
    live_message_id = int(follow.get("live_message_id") or 0)
    live_stream_id = str(follow.get("live_stream_id") or "")
    live_title = str(follow.get("live_title") or "")

    if items:
        item = items[0]
        stream_key = item.item_id
        if live_message_id and live_stream_id == stream_key:
            # Still live: refresh the alert only when title/game moved.
            if live_title != item.title:
                await edit(live_message_id, item, False)
                await asyncio.to_thread(
                    _set_live_state_sync, guild_id, source_type, source_key,
                    message_id=live_message_id,
                    channel_id=int(follow.get("live_channel_id") or 0),
                    stream_id=stream_key, title=item.title,
                )
                return TwitchOutcome(updated=1)
            return TwitchOutcome()
        captured: dict[str, Any] = {}

        async def _capturing_send(it: FeedItem) -> None:
            captured["message_id"] = await send(it)

        outcome = await process_feed_items(follow, items, _capturing_send, now=now)
        message_id = captured.get("message_id")
        if outcome.posted and isinstance(message_id, int) and message_id > 0:
            await asyncio.to_thread(
                _set_live_state_sync, guild_id, source_type, source_key,
                message_id=message_id,
                channel_id=int(channel_id or follow.get("live_channel_id") or 0),
                stream_id=stream_key, title=item.title,
            )
        return TwitchOutcome(posted=outcome.posted, baselined=outcome.baselined)

    if live_message_id and live_stream_id:
        # Stream ended. Rebuild the last-known item for the summary.
        last_item = FeedItem(
            item_id=live_stream_id, title=live_title or "Stream",
            link=f"https://www.twitch.tv/{source_key}",
        )
        mode = str(follow.get("twitch_end_mode") or "summary").strip().lower()
        if mode == "delete":
            await delete(live_message_id)
        elif mode != "keep":
            await edit(live_message_id, last_item, True)
        await asyncio.to_thread(_clear_live_state_sync, guild_id, source_type, source_key)
        return TwitchOutcome(ended=1)
    # Not live and nothing tracked: still record the poll normally.
    outcome = await process_feed_items(follow, items, send, now=now)
    return TwitchOutcome(posted=outcome.posted, baselined=outcome.baselined)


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


def update_follow_settings_sync(
    guild_id: int, source_type: str, source_key: str, **fields: Any,
) -> bool:
    return _update_follow_settings_sync(_validate_guild(guild_id), source_type, source_key, **fields)


async def update_follow_settings(
    guild_id: int, source_type: str, source_key: str, **fields: Any,
) -> bool:
    return await asyncio.to_thread(
        update_follow_settings_sync, guild_id, source_type, source_key, **fields,
    )


async def social_alerts_ready() -> bool:
    return await asyncio.to_thread(social_alerts_ready_sync)


__all__ = [
    "FOLLOWS_TABLE", "MAX_ALERTS_PER_POLL", "MAX_FOLLOWS_PER_GUILD",
    "MAX_KEYWORDS", "MAX_TEMPLATE_LENGTH", "POLL_INTERVAL_SECONDS",
    "SEEN_TABLE", "SETTINGS_KEY", "TEMPLATE_VARIABLES", "TWITCH_END_MODES",
    "FollowCapReached", "FollowSpec", "FeedItem", "ParsedFeed", "PollOutcome",
    "SocialAlertsSettings", "SocialAlertsUnavailable", "TwitchOutcome",
    "add_follow", "backoff_seconds", "bluesky_feed_url", "classify_input",
    "format_alert", "format_stream_ended", "item_matches_keywords",
    "list_follows", "parse_bluesky_feed", "parse_feed", "parse_keywords",
    "parse_settings", "process_feed_items", "process_twitch_items",
    "record_feed_failure_sync", "remove_follow", "render_template",
    "settings_from_config", "settings_payload", "social_alerts_ready",
    "social_alerts_ready_sync", "twitch_configured", "update_follow_settings",
    "update_follow_settings_sync", "youtube_feed_url",
]
