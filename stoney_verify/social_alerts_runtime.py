from __future__ import annotations

"""Social / stream alerts runtime: the background poller (G3).

Follows the codebase's existing background-worker pattern (see
``birthday_runtime``): one asyncio task, a short tick, per-item failure
isolation so one dead feed never blocks or spams the others. Each feed
is polled about every 10 minutes (``POLL_INTERVAL_SECONDS`` in the
service); failures back off per feed (60s doubling, capped at 1 hour).

Feeds are fetched with aiohttp (already a dependency). Twitch is only
polled when ``TWITCH_CLIENT_ID`` / ``TWITCH_CLIENT_SECRET`` are present
in the environment; without them Twitch follows are skipped quietly and
the panel explains what is missing — nothing is registered or invented.
"""

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any

import aiohttp
import discord

from .guild_config import get_guild_config
from .social_alerts_service import (
    FeedItem,
    SocialAlertsUnavailable,
    format_alert,
    format_stream_ended,
    parse_bluesky_feed,
    parse_feed,
    process_feed_items,
    process_twitch_items,
    record_feed_failure_sync,
    settings_from_config,
    twitch_configured,
)
from .social_alerts_service import _due_follows_sync, _record_poll_sync
from .social_alerts_service import POLL_INTERVAL_SECONDS
from datetime import timedelta

logger = logging.getLogger(__name__)

_TASK: asyncio.Task[None] | None = None
TICK_SECONDS = 60
_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=12, connect=4)
_USER_AGENT = "DankShield/1.0 (+social alerts feed reader)"
_twitch_token: dict[str, Any] = {"value": None, "expires_at": 0.0}


async def fetch_feed_items(feed_url: str) -> tuple[str, list[FeedItem]]:
    """Fetch + parse one RSS/Atom feed. Returns (feed title, items)."""
    async with aiohttp.ClientSession(timeout=_FETCH_TIMEOUT) as session:
        async with session.get(feed_url, headers={"User-Agent": _USER_AGENT}) as response:
            if response.status != 200:
                raise ValueError(f"feed returned HTTP {response.status}")
            body = await response.read()
    parsed = parse_feed(body[:2_000_000])
    return parsed.title, parsed.items


async def _twitch_app_token(session: aiohttp.ClientSession) -> str | None:
    import time

    if _twitch_token["value"] and _twitch_token["expires_at"] > time.monotonic() + 60:
        return str(_twitch_token["value"])
    client_id = os.getenv("TWITCH_CLIENT_ID", "").strip()
    client_secret = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        return None
    async with session.post(
        "https://id.twitch.tv/oauth2/token",
        data={"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"},
    ) as response:
        if response.status != 200:
            return None
        payload = await response.json()
    token = str(payload.get("access_token") or "")
    if not token:
        return None
    _twitch_token["value"] = token
    _twitch_token["expires_at"] = time.monotonic() + float(payload.get("expires_in") or 3600)
    return token


async def fetch_twitch_items(login: str) -> list[FeedItem]:
    """One item per live stream session; the stream id dedupes re-polls."""
    async with aiohttp.ClientSession(timeout=_FETCH_TIMEOUT) as session:
        token = await _twitch_app_token(session)
        if token is None:
            raise ValueError("Twitch sign-in failed with the configured credentials.")
        client_id = os.getenv("TWITCH_CLIENT_ID", "").strip()
        async with session.get(
            "https://api.twitch.tv/helix/streams",
            params={"user_login": login},
            headers={"Client-Id": client_id, "Authorization": f"Bearer {token}"},
        ) as response:
            if response.status != 200:
                raise ValueError(f"Twitch returned HTTP {response.status}")
            payload = await response.json()
    items: list[FeedItem] = []
    for stream in payload.get("data") or []:
        stream_id = str(stream.get("id") or "")
        if not stream_id:
            continue
        title = str(stream.get("title") or "").strip()
        game = str(stream.get("game_name") or "").strip()
        label = f"is live: {title}" if title else "is live"
        if game:
            label += f" ({game})"
        items.append(FeedItem(
            item_id=f"twitch-stream-{stream_id}",
            title=label,
            link=f"https://www.twitch.tv/{login}",
            game=game,
        ))
    return items


async def fetch_bluesky_items(feed_url: str) -> tuple[str, list[FeedItem]]:
    """Fetch + parse one Bluesky author feed (key-free public API)."""
    async with aiohttp.ClientSession(timeout=_FETCH_TIMEOUT) as session:
        async with session.get(feed_url, headers={"User-Agent": _USER_AGENT}) as response:
            if response.status != 200:
                raise ValueError(f"feed returned HTTP {response.status}")
            payload = await response.json(content_type=None)
    parsed = parse_bluesky_feed(payload)
    return parsed.title, parsed.items


async def _poll_one(bot: Any, follow: dict[str, Any]) -> None:
    guild_id = int(follow["guild_id"])
    guild = bot.get_guild(guild_id)
    if not isinstance(guild, discord.Guild):
        return
    config = await get_guild_config(guild_id)
    settings = settings_from_config(config)
    if not settings.enabled:
        return  # disabled guild: no polling, no fetching
    channel = guild.get_channel(int(settings.channel_id or 0))
    if not isinstance(channel, discord.TextChannel):
        return

    source_type = str(follow["source_type"])
    try:
        feed_title: str | None = None
        if source_type == "twitch":
            if not twitch_configured():
                # Dormant: credentials are an owner gate. Reschedule
                # quietly instead of recording an error every cycle.
                now = datetime.now(timezone.utc)
                await asyncio.to_thread(
                    _record_poll_sync, guild_id, source_type, str(follow["source_key"]),
                    now=now, next_poll_after=now + timedelta(seconds=POLL_INTERVAL_SECONDS),
                    failures=0, error="",
                )
                return
            items = await fetch_twitch_items(str(follow["source_key"]))
        elif source_type == "bluesky":
            feed_title, items = await fetch_bluesky_items(str(follow["feed_url"]))
        else:
            feed_title, items = await fetch_feed_items(str(follow["feed_url"]))
    except Exception as exc:
        failures = await asyncio.to_thread(
            record_feed_failure_sync, follow, f"{type(exc).__name__}: {exc}"[:200],
        )
        logger.warning(
            "social alert feed failed guild=%s source=%s failures=%s: %s",
            guild_id, follow["source_key"], failures, type(exc).__name__,
        )
        return

    display = str(follow.get("display_name") or feed_title or follow["source_key"])
    template = str(follow.get("alert_template") or "")
    ping_role_id = int(follow.get("ping_role_id") or 0)
    # Only the follow's own ping role may ever be mentioned — never
    # @everyone/@here, and no other roles.
    mentions = discord.AllowedMentions(
        everyone=False, roles=[discord.Object(id=ping_role_id)] if ping_role_id else False,
    )

    async def _send(item: FeedItem) -> None:
        # The real Discord send: if it raises, the claim core releases
        # the item's claim so it is retried next poll, never marked seen.
        await channel.send(
            format_alert(display, item, template=template, ping_role_id=ping_role_id),
            allowed_mentions=mentions,
        )

    if source_type == "twitch":
        async def _send_twitch(item: FeedItem) -> int | None:
            message = await channel.send(
                format_alert(display, item, template=template, ping_role_id=ping_role_id),
                allowed_mentions=mentions,
            )
            return int(message.id)

        async def _edit_twitch(message_id: int, item: FeedItem, ended: bool) -> None:
            try:
                message = await channel.fetch_message(int(message_id))
            except Exception:
                return  # alert message is gone; nothing to update
            text = (
                format_stream_ended(display, item) if ended else
                format_alert(display, item, template=template, ping_role_id=ping_role_id)
            )
            await message.edit(content=text, allowed_mentions=discord.AllowedMentions.none())

        async def _delete_twitch(message_id: int) -> None:
            try:
                message = await channel.fetch_message(int(message_id))
                await message.delete()
            except Exception:
                return  # already gone

        await process_twitch_items(
            follow, items, send=_send_twitch, edit=_edit_twitch,
            delete=_delete_twitch, channel_id=int(channel.id),
        )
        return

    outcome = await process_feed_items(follow, items, _send, feed_title=feed_title)
    if outcome.send_failed:
        logger.warning(
            "social alert send failed guild=%s channel=%s; item will be retried next poll",
            guild_id, channel.id,
        )


async def _loop(bot: Any) -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            due = await asyncio.to_thread(_due_follows_sync, datetime.now(timezone.utc), limit=50)
            for follow in due:
                try:
                    await _poll_one(bot, follow)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # one feed/guild never blocks others
                    logger.warning(
                        "social alert poll failed safely guild=%s source=%s: %s",
                        follow.get("guild_id"), follow.get("source_key"), type(exc).__name__,
                    )
        except asyncio.CancelledError:
            raise
        except SocialAlertsUnavailable:
            logger.warning("social alert storage unavailable; retrying in 5 minutes")
            await asyncio.sleep(300)
            continue
        except Exception as exc:
            logger.warning("social alert worker failed safely: %s", type(exc).__name__)
        await asyncio.sleep(TICK_SECONDS)


def start_social_alerts_worker(bot: Any) -> asyncio.Task[None]:
    global _TASK
    if _TASK is None or _TASK.done():
        _TASK = asyncio.create_task(_loop(bot), name="dank-social-alerts")
    return _TASK


__all__ = [
    "fetch_bluesky_items", "fetch_feed_items", "fetch_twitch_items",
    "start_social_alerts_worker",
]
